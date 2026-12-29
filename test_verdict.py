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
    print(("✅ " if ok else "❌ ") + name)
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
    all_ok &= run("403 无认证措辞 → fail",
                  parse_checkin_response(403, json.dumps({"message": "签到功能未启用"}))["kind"], "fail")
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

    print()
    print("全部通过" if all_ok else "存在失败用例")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())