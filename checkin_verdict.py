#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
签到响应裁定层（checkin_verdict.py）

借鉴思路（参考 TheFloodDragon / oner8/newapi-checkin 与 millylee/anyrouter-check-in
的"状态预检 + 单步裁定 + fail-closed"设计，见 THIRD-PARTY-NOTICES）：

原 checkin.py 的 checkin() 把"已签到/认证失效/人机盾/WAF/额度"所有语义混在
`resp.status_code` 的 if-else 里，且判定靠 **body 子串**（如 `'already' in msg`），
导致三类翻车：

  1. 站方改措辞 → 已签到被误判失败（LinkAPI 10-17 已踩：200+success:false 的
     "Already checked in today" 原代码只在非 200 分支判已签到）。
  2. 403 不分"认证失效"和"策略拒绝"（舒芙蕾 12-27：站方禁用普通用户 token
     返 403，原代码一律判失败；其实应判 expired 让上层走续期/换 token）。
  3. HTML/WAF 响应被当成普通错误打印，且子串匹配会把 "not already" 读成已签到。

本模块只做**纯函数裁定**：输入 (http_status, body) → 输出 verdict kind。
不发请求、不改状态，checkin.py 只负责调用与重试。

裁定 kind：
  done      签到成功（含明确成功措辞 / success:true / 正数额度 / checked_in:true）
  already   今日已签到（视为成功，不重复提交）
  expired   认证失效（401，或 403 且结构化消息表明 token/session 死）→ 走续期/换 token
  waf       命中人机盾或返回 HTML 页面 → 走 CF 绕过通道
  ambiguous 结果不明确 → fail-closed，不重复提交，交人工
  fail      明确失败

设计约束（对齐上游 Rust 实现 is_auth_dead_403 / is_explicit_already_msg）：
  - 只认**结构化 message 字段**，绝不做 body 子串匹配（HTML/WAF 里散落的
    "expired"/"unauth" 一律不算数）。
  - 已签到判定带**否定守卫**："尚未/未签/not already" 永远不读成已签到。
  - 403 只有在消息明确说"未登录/登录失效/重新登录/unauthenticated/
    not logged in/login required/invalid token/token expired/session expired/
    unauthorized(且不含 client)"时才判 expired，其余 403 判 fail（策略拒绝）。
"""

import json
import re

# 已签到的明确措辞（中文 + 英文）。否定守卫在 is_explicit_already 里单独处理。
_ALREADY_ZH = ("已签", "已经签到", "已领", "重复签到", "明天再来", "明日再来")
_ALREADY_EN = (
    "already checked", "already signed", "already_check", "already check",
    "already claimed", "already_claimed", "claimed today",
)
# 否定短语：命中即**绝不**判已签到
_NOT_ALREADY = (
    "not already", "not checked", "not claimed", "not signed", "unclaimed",
    "haven't", "has not", "have not", "not yet",
    "尚未", "未签", "未领取", "未领", "还没有", "没签到", "未打卡",
)
# 认证失效的结构化措辞（403 判 expired 的唯一依据）
_AUTH_DEAD_403 = (
    "未登录", "登录失效", "重新登录", "已停用普通用户的访问令牌",
    "unauthenticated", "not logged in", "login required",
    "invalid token", "token expired", "session expired",
)
_AUTH_DEAD_403_LOW = tuple(s.lower() for s in _AUTH_DEAD_403)
# 明确成功措辞
_DONE_MSG = ("签到成功", "领取成功", "check-in success", "checked in successfully")
# 「签到功能/活动整体不可用」的唯一词表（对齐 TheFloodDragon/newapi-checkin 的
# NOT_OPEN_PATTERNS，newapi 与 sub2api 共用，且优先于 already_done/登录判定）。
# 只收「功能整体不可用」的说法；「资格不足」「等级不够」这类账号维度限制仍为失败。
# 判为 not_open 后不计入失败数，也不触发重试/浏览器兜底（重试与求解都不会改变结果）。
_NOT_OPEN_PATTERNS = (
    "签到功能未启用", "签到功能已关闭", "签到功能暂未开放", "签到未开放",
    "签到已关闭", "未开启签到", "活动未开始", "活动已结束", "活动未开放",
    "checkin disabled", "check-in disabled", "checkin is disabled",
    "checkin not enabled", "not available yet",
)
# WAF/人机盾特征（只看开头与关键标签，不看全文）
_WAF_PREFIX = ("<!doctype", "<html", "<!doctypehtml")
_WAF_MARKERS = (
    "just a moment", "cf-browser-verification", "challenges.cloudflare",
    "人机验证", "安全验证", "captcha",
)


def extract_structured_message(body):
    """从 JSON envelope 取 message/msg/detail/error 字段；非 JSON 或无字段返回 ''。

    error 可能是字符串或对象（{"message": ...}），都兼容。
    """
    if not body:
        return ""
    text = body.strip()
    try:
        val = json.loads(text)
    except (ValueError, TypeError):
        return ""
    if not isinstance(val, dict):
        return ""
    for key in ("message", "msg", "detail"):
        v = val.get(key)
        if isinstance(v, str):
            return v
    err = val.get("error")
    if isinstance(err, str):
        return err
    if isinstance(err, dict):
        v = err.get("message")
        if isinstance(v, str):
            return v
    return ""


def looks_like_waf_html(body):
    """WAF/人机盾 HTML 判定：只看开头与关键标签，不看正文子串。"""
    if not body:
        return False
    t = body.strip().lower()
    if t.startswith(_WAF_PREFIX):
        return True
    return any(m in t for m in _WAF_MARKERS)


def is_auth_dead_403(status, body):
    """403 是否表示认证失效（token/session 死）。

    只认结构化 message；body 里散落的 "expired/unauth" 一律不算。
    "unauthorized_client" 是客户端拒收，不是 session 死 → 不判 expired。
    """
    if status != 403:
        return False
    msg = extract_structured_message(body)
    low = msg.lower()
    if not msg:
        return False
    if any(s in msg for s in ("未登录", "登录失效", "重新登录", "已停用普通用户的访问令牌")):
        return True
    if "unauthorized" in low and "client" not in low:
        return True
    return any(s in low for s in _AUTH_DEAD_403_LOW)


def is_explicit_already(msg):
    """今日已签到的明确措辞判定，带否定守卫。

    "尚未签到"/"not already checked" 永远不读成已签到。
    """
    if not msg:
        return False
    if any(s in msg for s in _NOT_ALREADY):
        return False
    if any(s in msg for s in _ALREADY_ZH):
        return True
    low = msg.lower()
    return any(s in low for s in _ALREADY_EN)


def _pick_f64(obj, keys):
    for k in keys:
        v = obj.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def extract_quota(body):
    """从签到响应里提取额度（tokens）。优先 quota_awarded，其次 amount/reward/bonus。"""
    if not body:
        return None
    try:
        val = json.loads(body.strip())
    except (ValueError, TypeError):
        return None
    if not isinstance(val, dict):
        return None
    data = val.get("data")
    obj = data if isinstance(data, dict) else val
    q = _pick_f64(obj, ("quota_awarded",))
    if q is not None:
        return q
    return _pick_f64(obj, ("amount", "reward", "bonus", "granted", "added",
                           "claimed_amount", "credit", "reward_points"))


def parse_checkin_response(status, body):
    """签到响应裁定：返回 kind 与附带信息。

    Returns dict: {kind, status, message, quota}
    """
    status = int(status or 0)
    msg = extract_structured_message(body)

    # WAF / 人机盾 / HTML 页面 —— 结果不明确，走 CF 绕过通道，不重复提交
    if looks_like_waf_html(body):
        return {"kind": "waf", "status": status,
                "message": msg or "命中人机盾或返回网页", "quota": None}

    # 「签到功能/活动整体不可用」—— 站点没开门，不是本工具或账号的故障。
    # 优先于 already/expired/fail 判定，避免被「无效/过期」等宽泛登录词误伤；
    # 且不计入失败数、不触发重试与浏览器兜底（重试与求解都不会改变结果）。
    if msg and any(p in msg for p in _NOT_OPEN_PATTERNS):
        return {"kind": "not_open", "status": status,
                "message": msg or "签到功能未开放", "quota": None}

    if status == 401:
        return {"kind": "expired", "status": status,
                "message": msg or "登录已失效", "quota": None}

    if status == 403:
        if is_auth_dead_403(status, body):
            return {"kind": "expired", "status": status,
                    "message": msg or "HTTP 403", "quota": None}
        return {"kind": "fail", "status": status,
                "message": msg or "HTTP 403", "quota": None}

    # 2xx 分支：靠结构化证据判定，不做 body 子串的宽匹配
    if 200 <= status < 300:
        quota = extract_quota(body)
        try:
            val = json.loads(body.strip())
        except (ValueError, TypeError):
            val = None
        if isinstance(val, dict):
            data = val.get("data")
            obj = data if isinstance(data, dict) else val
            # 明确的"今日未签"字段 → 不算成功（fail-closed）
            not_checked = any(
                obj.get(k) is False for k in
                ("checked_in", "claimed_today", "checked_in_today",
                 "signed_today", "today_signed", "has_checked_in", "claimed")
            )
            if not_checked:
                return {"kind": "unconfirmed", "status": status,
                        "message": msg or "今日未签", "quota": quota}
            checked_true = any(
                obj.get(k) is True for k in
                ("checked_in", "claimed_today", "checked_in_today",
                 "signed_today", "today_signed", "has_checked_in", "claimed")
            )
            success_bool = val.get("success")
            # 已签到（视为成功，不重复提交）
            if is_explicit_already(msg) or checked_true:
                return {"kind": "already", "status": status,
                        "message": msg or "今日已签到", "quota": quota}
            # 明确成功信号
            if success_bool is True or any(s in msg for s in _DONE_MSG) \
                    or (quota is not None and quota > 0) or checked_true:
                return {"kind": "done", "status": status,
                        "message": msg or "签到成功", "quota": quota}
            # success:false 且无任何正面信号 → 失败（但已签到措辞已在上一分支捕获）
            if success_bool is False:
                return {"kind": "fail", "status": status,
                        "message": msg or "签到失败", "quota": quota}
        # 非 JSON 的 2xx：无证据，fail-closed
        return {"kind": "unconfirmed", "status": status,
                "message": msg or "2xx 但无结构化证据", "quota": quota}

    # 其它状态码
    if is_explicit_already(msg):
        return {"kind": "already", "status": status,
                "message": msg, "quota": extract_quota(body)}
    return {"kind": "fail", "status": status,
            "message": msg or f"HTTP {status}", "quota": extract_quota(body)}


# 今日签到状态字段（对齐 millylee/anyrouter-check-in 的 data.stats.checked_in_today 口径）。
# 读取时容错：data 可为 null/非对象，字段可位于顶层或 stats 子对象。
_CHECKED_TODAY_KEYS = ("checked_in_today", "checked_in", "claimed_today",
                       "signed_today", "today_signed", "has_checked_in", "claimed")


def checked_in_today_from(body):
    """从 GET /api/user/checkin 响应里取今日是否已签到。

    Returns:
        True  —— 明确已签到
        False —— 明确未签到
        None  —— 无该字段或 JSON 解析失败（fail-closed，不据此改判）
    """
    if not body:
        return None
    try:
        val = json.loads(body.strip())
    except (ValueError, TypeError):
        return None
    if not isinstance(val, dict):
        return None
    objs = [val]
    data = val.get("data")
    if isinstance(data, dict):
        objs.append(data)
        for sub in ("stats", "checkin"):
            s = data.get(sub)
            if isinstance(s, dict):
                objs.append(s)
    for sub in ("stats", "checkin"):
        s = val.get(sub)
        if isinstance(s, dict):
            objs.append(s)
    t = f = None
    for o in objs:
        for k in _CHECKED_TODAY_KEYS:
            v = o.get(k)
            if isinstance(v, bool):
                if v:
                    t = True
                else:
                    f = True
    if t and f:        # 同一响应里冲突的证据：fail-closed
        return None
    if t:
        return True
    if f:
        return False
    return None