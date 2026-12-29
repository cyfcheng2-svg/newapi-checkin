#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""checkin_verdict 的最小自检（纯函数，不碰网络）。覆盖三类历史翻车场景。"""
import json
from checkin_verdict import (
    parse_checkin_response, is_explicit_already, is_auth_dead_403,
    looks_like_waf_html, extract_structured_message,
)


def run(name, got, want):
    ok = got == want
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        print("   got :", json.dumps(got, ensure_ascii=False))
        print("   want:", json.dumps(want, ensure_ascii=False))
    return ok


def main():
    all_ok = True

    # --- 历史翻车 1：LinkAPI 200+success:false 的"已签到"（原代码只在非 200 分支判）---
    r = parse_checkin_response(200, json.dumps({"success": False, "message": "Already checked in today"}))
    all_ok &= run("LinkAPI 200 已签到 → already", r["kind"], "already")

    # --- 历史翻车 2：聚梦 200+success:true 带 quota_awarded ---
    r = parse_checkin_response(200, json.dumps({
        "success": True, "message": "Check-in successful",
        "data": {"checkin_date": "2026-11-22", "quota_awarded": 40573}}))
    all_ok &= run("聚梦签到成功 → done", r["kind"], "done")
    all_ok &= run("聚梦额度提取", r["quota"], 40573)

    # --- 否定守卫：尚未签到绝不读成已签到 ---
    all_ok &= run("否定守卫 尚未签到", is_explicit_already("尚未签到"), False)
    all_ok &= run("否定守卫 not already", is_explicit_already("not already checked in"), False)
    all_ok &= run("否定守卫 未领取", is_explicit_already("今日未领取"), False)

    # --- 历史翻车 3：舒芙蕾 403 站方禁用普通用户 token → expired（非 fail）---
    r = parse_checkin_response(403, json.dumps({
        "message": "本站已停用普通用户的访问令牌，请登录网页操作；API key 不受影响"}))
    all_ok &= run("舒芙蕾 403 禁用 token → expired", r["kind"], "expired")

    # --- 403 但消息不含认证失效措辞 → fail（策略拒绝，不是 session 死）---
    # 注意："签到功能未启用" 已归 not_open（站点没开门），这里用账号维度限制为例
    all_ok &= run("403 无认证措辞 → fail",
                  parse_checkin_response(403, json.dumps({"message": "今日签到次数已达上限"}))["kind"], "fail")
    all_ok &= run("403 unauthorized_client → fail",
                  parse_checkin_response(403, json.dumps({"message": "unauthorized_client: scope denied"}))["kind"], "fail")

    # --- 401 → expired ---
    all_ok &= run("401 → expired",
                  parse_checkin_response(401, json.dumps({"message": "Session 可能已过期"}))["kind"], "expired")

    # --- WAF HTML → waf（不看正文子串）---
    all_ok &= run("CF Just a moment → waf",
                  parse_checkin_response(503, "<!DOCTYPE html><html><body>Just a moment</body></html>")["kind"], "waf")
    all_ok &= run("HTML 但正文含 expired 不误判 expired",
                  is_auth_dead_403(403, "<html>token expired 失效</html>"), False)

    # --- 结构化 message 提取：error 是对象 ---
    all_ok &= run("error 对象提 message",
                  extract_structured_message(json.dumps({"error": {"message": "invalid token"}})), "invalid token")

    # --- checked_in:false 明确字段 → unconfirmed（fail-closed，不提交）---
    r = parse_checkin_response(200, json.dumps({"success": True, "data": {"checked_in": False, "amount": 100}}))
    all_ok &= run("checked_in:false → unconfirmed", r["kind"], "unconfirmed")

    # --- checked_in:true → already ---
    r = parse_checkin_response(200, json.dumps({"success": True, "data": {"checked_in": True}}))
    all_ok &= run("checked_in:true → already", r["kind"], "already")

    # --- 橘子汽水式：200 + invalid access token（token 失效，非已签到）---
    r = parse_checkin_response(200, json.dumps({"message": "Unauthorized, invalid access token", "success": False}))
    all_ok &= run("invalid access token → fail", r["kind"], "fail")

    # --- 签到功能未启用 → not_open（对齐 TheFloodDragon NOT_OPEN_PATTERNS）---
    r = parse_checkin_response(200, json.dumps({"message": "签到功能未启用", "success": False}))
    all_ok &= run("签到功能未启用 → not_open", r["kind"], "not_open")
    r = parse_checkin_response(403, json.dumps({"message": "活动未开放"}))
    all_ok &= run("活动未开放 → not_open", r["kind"], "not_open")
    r = parse_checkin_response(500, json.dumps({"message": "checkin is disabled"}))
    all_ok &= run("checkin is disabled → not_open", r["kind"], "not_open")
    # 账号维度限制（资格不足）仍为 fail，不得被 not_open 吞掉
    r = parse_checkin_response(200, json.dumps({"message": "等级不足，无法签到", "success": False}))
    all_ok &= run("等级不足（账号维度）→ fail", r["kind"], "fail")

    # --- checked_in_today_from：对齐 anyrouter 的 data.stats.checked_in_today 口径 ---
    from checkin_verdict import checked_in_today_from
    all_ok &= run("checked_in_today=true", checked_in_today_from(
        json.dumps({"data": {"stats": {"checked_in_today": True}}})), True)
    all_ok &= run("checked_in_today=false", checked_in_today_from(
        json.dumps({"data": {"stats": {"checked_in_today": False}}})), False)
    all_ok &= run("字段在顶层", checked_in_today_from(
        json.dumps({"checked_in_today": True})), True)
    all_ok &= run("data 为 null", checked_in_today_from(
        json.dumps({"data": None, "checked_in": True})), True)
    all_ok &= run("非 JSON → None(fail-closed)", checked_in_today_from("<html>"), None)
    all_ok &= run("空 body → None", checked_in_today_from(""), None)
    all_ok &= run("冲突证据 → None(fail-closed)", checked_in_today_from(
        json.dumps({"checked_in_today": True, "data": {"checked_in_today": False}})), None)

    # --- 对账兜底 _reconcile_checkin（对齐 anyrouter「状态预检 + 对账」）---
    from unittest import mock
    from checkin import NewAPICheckin

    c = NewAPICheckin('https://x.test', 'tok', '1', auth_type='bearer')

    # 已成功 → 不触发对账
    r = {'success': True, 'message': '签到成功', 'quota_awarded': 100}
    all_ok &= run("对账: 已成功不触发", c._reconcile_checkin(r)['success'], True)

    # unconfirmed 且 GET 复查为 true → 升级成功
    def _unconf():
        return {'success': False, 'message': '签到未确认 (HTTP 200): 无结构化证据'}
    fake = mock.Mock(); fake.status_code = 200
    fake.text = json.dumps({"data": {"stats": {"checked_in_today": True}}})
    with mock.patch.object(c.session, 'get', return_value=fake):
        out = c._reconcile_checkin(_unconf())
    all_ok &= run("对账: 复查已签 → 升级成功", out['success'], True)
    all_ok &= run("对账: 复查已签 → 消息含确认", '已确认' in out['message'], True)

    # unconfirmed 且 GET 复查为 false → 保持失败并追加说明
    fake2 = mock.Mock(); fake2.status_code = 200
    fake2.text = json.dumps({"data": {"stats": {"checked_in_today": False}}})
    with mock.patch.object(c.session, 'get', return_value=fake2):
        out2 = c._reconcile_checkin(_unconf())
    all_ok &= run("对账: 复查未签 → 保持失败", out2['success'], False)
    all_ok &= run("对账: 复查未签 → 追加说明", '尚未签到' in out2['message'], True)

    # GET 网络异常 → fail-closed 保持原判
    import requests as _rq
    with mock.patch.object(c.session, 'get', side_effect=_rq.exceptions.RequestException):
        out3 = c._reconcile_checkin(_unconf())
    all_ok &= run("对账: GET 异常 → fail-closed 保持原判", out3['success'], False)

    print()
    print("全部通过" if all_ok else "存在失败用例")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())