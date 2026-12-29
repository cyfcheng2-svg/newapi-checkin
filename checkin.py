#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NewAPI 自动签到脚本
支持多账号签到，通过 GitHub Actions 定时执行
"""

import os
import sys
import json
import base64
import requests
from datetime import datetime
from typing import Optional

try:
    from cf_bypass import detect_cloudflare_block, CloudflareBypasser
    CF_BYPASS_AVAILABLE = True
except ImportError:
    CF_BYPASS_AVAILABLE = False
    detect_cloudflare_block = None
    CloudflareBypasser = None

try:
    from feishu_notifier import send_checkin_notification
except ImportError:
    send_checkin_notification = None

try:
    import turnstile_solver
except ImportError:
    turnstile_solver = None

try:
    from checkin_verdict import (parse_checkin_response, is_auth_dead_403, looks_like_waf_html,
                                checked_in_today_from)
    VERDICT_AVAILABLE = True
except ImportError:
    VERDICT_AVAILABLE = False
    def parse_checkin_response(status, body):
        return {"kind": "fail", "status": status, "message": "verdict 模块缺失", "quota": None}
    def is_auth_dead_403(status, body):
        return False
    def looks_like_waf_html(body):
        return False


class NewAPICheckin:
    """NewAPI 签到类"""

    @staticmethod
    def _mask_url(url: str) -> str:
        """
        脱敏 URL，隐藏域名细节
        例如: https://api.example.com -> https://api.***.**
        """
        try:
            from urllib.parse import urlparse
            parsed = urlparse(url)
            domain_parts = parsed.netloc.split('.')
            if len(domain_parts) >= 2:
                # 保留第一部分和最后一部分，中间用 *** 代替
                masked_domain = f"{domain_parts[0]}.***." + '.'.join(domain_parts[-1:])
            else:
                masked_domain = '***'
            return f"{parsed.scheme}://{masked_domain}"
        except Exception:
            return 'https://***'

    @staticmethod
    def _mask_user_id(user_id: str) -> str:
        """
        脱敏用户ID
        例如: 1429 -> ****
        """
        return '****'

    def __init__(self, base_url: str, session_cookie: str, user_id: str = None, cf_clearance: str = None, auth_type: str = 'session', checkin_path: str = '/api/user/checkin', login_username: str = None, login_password: str = None):
        self.base_url = base_url.rstrip('/')
        self.session_cookie = session_cookie
        self.original_cf_clearance = cf_clearance
        self.cf_bypassed = False
        self.auth_type = auth_type  # 'session'/'auth_token' (cookie) 或 'bearer' (Authorization 头)
        self.checkin_path = checkin_path or '/api/user/checkin'
        self.cookie_name = 'session' if auth_type in ('session', 'session_bearer') else 'auth_token' if auth_type == 'auth_token' else None
        self.session = requests.Session()
        self.login_username = login_username
        self.login_password = login_password

        if user_id:
            self.user_id = user_id
        elif self.auth_type != 'bearer' and self.auth_type != 'auth_token':
            self.user_id = self._extract_user_id_from_session(session_cookie)

        self._setup_session()

    def _setup_session(self):
        """按 auth_type 应用 cookie / Bearer 认证与请求头。session 续期后需重新调用。"""
        if self.auth_type == 'bearer':
            self.session.headers.update({'Authorization': 'Bearer ' + self.session_cookie})
        elif self.auth_type == 'session_bearer':
            # 组合认证：同值同时用作 session cookie 与 Authorization: Bearer（如 taicu-link 类自定义 new-api 站的三要素认证）
            self.session.cookies.set('session', self.session_cookie)
            self.session.headers.update({'Authorization': 'Bearer ' + self.session_cookie})
        elif self.cookie_name:
            self.session.cookies.set(self.cookie_name, self.session_cookie)

        if self.original_cf_clearance:
            self.session.cookies.set('cf_clearance', self.original_cf_clearance)

        self.session.headers.update({
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
            'Cache-Control': 'no-store',
            'Pragma': 'no-cache',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        })

        if self.user_id:
            self.session.headers.update({
                'new-api-user': str(self.user_id),
                'Api-User': str(self.user_id),  # 某些站点用 Api-User 头
            })

    def _try_login(self, verbose: bool = False) -> bool:
        """
        Session 过期时用账号密码重新登录，刷新会话并续期。

        成功后更新 self.session_cookie（bearer/session_bearer）与 requests.Session 的 cookie/头。
        """
        if not self.login_username or not self.login_password:
            return False

        headers = {
            'Content-Type': 'application/json',
            'User-Agent': self.session.headers.get('User-Agent', ''),
        }
        try:
            resp = self.session.post(
                f'{self.base_url}/api/user/login',
                json={'username': self.login_username, 'password': self.login_password},
                headers=headers,
                timeout=30,
            )
        except requests.exceptions.RequestException as e:
            if verbose:
                print(f'[登录] 登录请求失败: {e}')
            return False

        if resp.status_code != 200:
            if verbose:
                print(f'[登录] 登录失败 (HTTP {resp.status_code})')
                print(f'  [调试] 响应: {resp.text[:200]}')
            return False

        try:
            data = resp.json()
        except json.JSONDecodeError:
            if verbose:
                print('[登录] 登录响应非 JSON，视作失败')
            return False

        # 登录成功：session 型由 Set-Cookie 自动写入；bearer/session_bearer 尝试从响应取 access_token
        new_token = (data.get('data') or {}).get('access_token') or data.get('access_token')
        if new_token:
            self.session_cookie = new_token
        if self.session_cookie and self.auth_type in ('bearer', 'session_bearer'):
            self._setup_session()

        # 续期后刷新 user_id（部分站点登录返回当前用户）
        login_user = (data.get('data') or {}).get('id') or (data.get('data') or {}).get('user_id')
        if login_user and not self.user_id:
            self.user_id = str(login_user)

        if verbose:
            print(f'[登录] Session 已自动续期 ({self._mask_url(self.base_url)})')
        return True

    def _extract_user_id_from_session(self, session_cookie: str) -> Optional[str]:
        """
        从 Session Cookie 中提取用户ID

        Session Cookie 格式通常是 Base64 编码的数据
        """
        try:
            # 尝试解码 Session Cookie
            # Session 格式类似：MTc2NzQxMzYzM3xE...
            # 解码后可能包含用户信息
            decoded = base64.b64decode(session_cookie + '==')  # 添加 padding
            decoded_str = decoded.decode('utf-8', errors='ignore')

            # 查找可能的用户ID模式
            # 例如：linuxdo_988 中的 988
            import re
            # 查找 "linuxdo_数字" 或 "id"=数字 等模式
            patterns = [
                r'linuxdo[_-](\d+)',  # linuxdo_988
                r'"id"[:\s]+(\d+)',    # "id": 988
                r'user[_-](\d+)',      # user_988
                r'userid[:\s]+(\d+)',  # userid: 988
            ]

            for pattern in patterns:
                match = re.search(pattern, decoded_str, re.IGNORECASE)
                if match:
                    return match.group(1)

        except Exception:
            pass

        return None

    def get_user_info(self, verbose: bool = False) -> Optional[dict]:
        """
        获取用户信息

        自动设置 new-api-user 请求头

        Args:
            verbose: 是否显示详细调试信息
        """
        try:
            resp = self.session.get(f'{self.base_url}/api/user/self', timeout=30)

            if verbose:
                print(f'  [调试] HTTP 状态码: {resp.status_code}')
                print(f'  [调试] 响应内容预览: {resp.text[:200]}...')

            # 检查认证失败
            if resp.status_code == 401:
                if self._try_login(verbose):
                    print(f'[登录] 已自动续期，重试获取用户信息...')
                    resp = self.session.get(f'{self.base_url}/api/user/self', timeout=30)
                else:
                    print(f'[错误] 认证失败 (401): Session 可能已过期')
                    if verbose:
                        print(f'  [调试] 完整响应: {resp.text[:500]}')
                    return None
            if resp.status_code == 401:
                if verbose:
                    print(f'  [调试] 续期后仍 401: {resp.text[:200]}')
                return None

            # 尝试解析 JSON
            try:
                data = resp.json()
            except json.JSONDecodeError as e:
                # 检测是否是 Cloudflare 拦截
                if detect_cloudflare_block:
                    is_blocked, reason = detect_cloudflare_block(resp.status_code, resp.text)
                    if is_blocked:
                        print(f'[CF] 获取用户信息时检测到 Cloudflare 拦截: {reason}')
                        print(f'[CF] 该站点需要 CF 绕过才能访问')
                        return None
                print(f'[错误] 响应格式错误 (HTTP {resp.status_code}): 无法解析 JSON')
                if verbose:
                    print(f'  [调试] 原始响应: {resp.text[:500]}')
                return None

            if verbose:
                print(f'  [调试] success 字段: {data.get("success")}')
                print(f'  [调试] message 字段: {data.get("message")}')

            if resp.status_code == 200:
                if data.get('success'):
                    user_data = data.get('data')
                    # 保存用户ID并设置到请求头
                    if user_data and 'id' in user_data:
                        self.user_id = user_data['id']
                        self.session.headers.update({
                            'new-api-user': str(self.user_id)
                        })
                    return user_data
                else:
                    if verbose:
                        print(f'  [调试] API 返回失败: {data.get("message", "未知错误")}')
            else:
                print(f'[错误] HTTP {resp.status_code}: {data.get("message", "未知错误")}')

            return None

        except requests.exceptions.Timeout:
            print(f'[错误] 请求超时')
            return None
        except requests.exceptions.RequestException as e:
            print(f'[错误] 网络请求失败: {e}')
            return None
        except Exception as e:
            print(f'[错误] 未知错误: {e}')
            if verbose:
                import traceback
                traceback.print_exc()
            return None

    def checkin(self) -> dict:
        """
        执行签到

        流程（借鉴 Chrome 扩展 background.js:115-248）：
        1. requests 直连签到（快速模式）
        2. CF 拦截检测 → Playwright 获取 cookie 后重新签到
        3. 仍然失败 → Playwright 浏览器内直接签到（终极回退）

        Returns:
            签到结果字典
        """
        result = {
            'success': False,
            'message': '',
            'checkin_date': None,
            'quota_awarded': None
        }

        try:
            resp = self.session.post(f'{self.base_url}{self.checkin_path}', timeout=30)
            body = resp.text or ''
            status = resp.status_code

            # WAF / 人机盾 HTML 响应：结果不明确，走 CF 绕过通道（不重复提交）
            if VERDICT_AVAILABLE and looks_like_waf_html(body):
                if detect_cloudflare_block:
                    is_blocked, reason = detect_cloudflare_block(status, body)
                    if is_blocked:
                        print(f'[CF] 检测到 Cloudflare 拦截: {reason}')
                        return self._cf_bypass_checkin()
                result['message'] = '命中人机盾或返回网页，结果不明确'
                return result

            # 认证失效（401，或 403 且结构化消息表明 token/session 死）→ 先试自动续期
            verdict = parse_checkin_response(status, body) if VERDICT_AVAILABLE else \
                {"kind": "fail", "status": status, "message": body[:200], "quota": None}
            if verdict['kind'] == 'expired':
                if self._try_login(verbose=True):
                    print(f'[登录] 已自动续期，重试签到...')
                    resp = self.session.post(f'{self.base_url}{self.checkin_path}', timeout=30)
                    body = resp.text or ''
                    status = resp.status_code
                    if VERDICT_AVAILABLE and looks_like_waf_html(body):
                        if detect_cloudflare_block:
                            is_blocked, reason = detect_cloudflare_block(status, body)
                            if is_blocked:
                                print(f'[CF] 检测到 Cloudflare 拦截: {reason}')
                                return self._cf_bypass_checkin()
                        result['message'] = '命中人机盾或返回网页，结果不明确'
                        return result
                    verdict = parse_checkin_response(status, body) if VERDICT_AVAILABLE else \
                        {"kind": "fail", "status": status, "message": body[:200], "quota": None}
                if verdict['kind'] == 'expired':
                    result['message'] = '认证失败: ' + (verdict['message'] or 'token/session 已失效，请重新获取')
                    return result

            # 逐 kind 落定结果（纯函数裁定，见 checkin_verdict.py）
            kind = verdict['kind']
            msg = verdict.get('message') or ''
            quota = verdict.get('quota')

            if kind in ('done', 'already'):
                result['success'] = True
                result['message'] = msg or ('今日已签到' if kind == 'already' else '签到成功')
                result['quota_awarded'] = quota
                # 尽量取签到日期（部分站 data.checkin_date）
                try:
                    d = json.loads(body.strip()) if body.strip().startswith('{') else None
                    if isinstance(d, dict):
                        cd = (d.get('data') or {}).get('checkin_date') or d.get('checkin_date')
                        if cd:
                            result['checkin_date'] = cd
                except (ValueError, TypeError):
                    pass
            elif kind == 'waf':
                result['message'] = msg or '命中人机盾或返回网页，结果不明确'
            elif kind == 'not_open':
                # 站点签到功能/活动整体未开放：不是本工具或账号的故障，
                # 不计入失败数，也不触发重试与浏览器兜底。
                result['message'] = f'签到未开放: {msg or "站点未开放签到"}'
            elif kind == 'unconfirmed':
                result['message'] = f'签到未确认 (HTTP {status}): {msg or "无结构化证据"}'
            else:  # fail
                result['message'] = f'HTTP {status}: {msg or "签到失败"}'

            # 对账兜底：2xx 但裁定为 unconfirmed（站方改了响应结构）→ 复查状态接口
            result = self._reconcile_checkin(result)

            # 站点要求 Turnstile（如 TaiCu）→ Camoufox 求解 token 后重试一次
            if turnstile_solver and 'turnstile' in msg.lower():
                retry = self._turnstile_checkin()
                if retry:
                    result = retry

        except requests.exceptions.Timeout:
            result['message'] = '请求超时'
        except requests.exceptions.RequestException as e:
            result['message'] = f'网络请求失败: {e}'
        except Exception as e:
            result['message'] = f'未知错误: {e}'

        return result

    def _reconcile_checkin(self, result: dict) -> dict:
        """对账兜底：POST 返回 2xx 但裁定为 unconfirmed（站方改了响应结构、丢掉
        success/quota_awarded 字段）时，额外发一次 GET /api/user/checkin 确认
        checked_in_today，真签到了就从「未确认失败」升级为成功。

        对齐 millylee/anyrouter-check-in 的「状态预检 + 对账」设计。纯防御：
        平时零开销（不触发就不发 GET），只在站方 API 漂移时兜住，避免把
        「其实签到了」记成失败。GET 失败/403/非 JSON 一律 fail-closed 保持原判。
        """
        if not VERDICT_AVAILABLE or result.get('success'):
            return result
        if result.get('message', '').startswith('签到未确认'):
            url = f'{self.base_url}{self.checkin_path}'
            try:
                probe = self.session.get(url, timeout=30)
            except requests.exceptions.RequestException:
                return result
            checked = checked_in_today_from(probe.text or '')
            if checked is True:
                result['success'] = True
                result['message'] = '签到已确认（提交响应无奖励证据，经状态接口复查确认今日已签到）'
            elif checked is False:
                result['message'] = result.get('message', '') + '；状态接口复查显示今日尚未签到'
            # checked is None → fail-closed，保持原判
        return result

    def _turnstile_checkin(self):
        """Turnstile 签到：/api/status 取 sitekey → Camoufox 求 token → 带 token 重试。

        成功返回新结果字典；不适用/失败返回 None（保留原错误信息）。
        """
        print('[Turnstile] 站点要求 Turnstile，开始求解...')
        sitekey = turnstile_solver.fetch_sitekey(self.base_url)
        if not sitekey:
            print('[Turnstile] 站点未暴露 sitekey（可能已关闭 Turnstile），跳过')
            return None
        token = turnstile_solver.solve(self.base_url, sitekey)
        if not token:
            return None
        url = f'{self.base_url}{self.checkin_path}?turnstile={token}'
        try:
            resp = self.session.post(url, timeout=30)
            data = resp.json()
        except Exception as e:
            print(f'[Turnstile] 提交失败: {e}')
            return None
        result = {'success': False, 'message': data.get('message', '签到失败'),
                  'checkin_date': None, 'quota_awarded': None}
        if resp.status_code == 200 and data.get('success'):
            result['success'] = True
            checkin_data = data.get('data', {})
            result['checkin_date'] = checkin_data.get('checkin_date')
            result['quota_awarded'] = checkin_data.get('quota_awarded')
        print(f"[Turnstile] 重试结果: {'✅ ' + result['message'] if result['success'] else result['message']}")
        return result

    def _cf_bypass_checkin(self) -> dict:
        """
        CF 绕过签到流程

        在同一个 Playwright 会话中完成 CF 绕过 + 签到，
        不拆分 cookie 提取和 requests 重试（因为 cf_clearance 绑定浏览器指纹）
        """
        result = {
            'success': False,
            'message': '',
            'checkin_date': None,
            'quota_awarded': None
        }

        if not CF_BYPASS_AVAILABLE or not CloudflareBypasser:
            result['message'] = 'Cloudflare 拦截: 需安装 Playwright 才能自动绕过 (pip install playwright && playwright install chromium)'
            return result

        bypasser = CloudflareBypasser(self.base_url, self.session_cookie, self.user_id, self.cookie_name, self.checkin_path, self.auth_type)

        if not bypasser.is_available():
            result['message'] = 'Cloudflare 拦截: Playwright 未正确安装'
            return result

        print('[CF] 开始 Playwright 绕过流程...')
        browser_result = bypasser.bypass_and_checkin()

        if not browser_result:
            result['message'] = 'Cloudflare 绕过失败: 无法通过 CF 验证'
            return result

        self.cf_bypassed = True

        if browser_result.get('error'):
            result['message'] = f'CF 绕过后签到失败: {browser_result["error"]}'
            return result

        if browser_result.get('alreadyCheckedIn'):
            result['success'] = True
            result['message'] = browser_result.get('message', '今日已签到 (CF绕过)')
        elif browser_result.get('success'):
            result['success'] = True
            result['message'] = browser_result.get('message', '签到成功 (CF绕过)')
            data = browser_result.get('data', {})
            if isinstance(data, dict):
                checkin_data = data.get('data', data)
                result['checkin_date'] = checkin_data.get('checkin_date')
                result['quota_awarded'] = checkin_data.get('quota_awarded')
        else:
            result['message'] = browser_result.get('message', 'CF 绕过后签到失败')

        return result

    def get_checkin_history(self, month: str = None) -> Optional[dict]:
        """
        获取签到历史

        Args:
            month: 月份，格式 YYYY-MM，默认当前月
        """
        if month is None:
            month = datetime.now().strftime('%Y-%m')

        try:
            resp = self.session.get(
                f'{self.base_url}/api/user/checkin',
                params={'month': month},
                timeout=30
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get('success'):
                    return data.get('data')
            return None
        except Exception as e:
            print(f'[错误] 获取签到历史失败: {e}')
            return None


def parse_accounts(accounts_str: str) -> list:
    """
    解析账号配置

    支持格式:
    1. 单账号: BASE_URL#SESSION_COOKIE
    2. 多账号: BASE_URL1#SESSION1,BASE_URL2#SESSION2
    3. JSON格式: [{"url": "...", "session": "..."}]
    """
    accounts = []

    if not accounts_str:
        return accounts

    # 尝试 JSON 格式
    try:
        data = json.loads(accounts_str)
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and 'url' in item and 'session' in item:
                    account = {
                        'url': item['url'],
                        'session': item['session'],
                        'name': item.get('name', '')
                    }
                    # 如果提供了 user_id，添加到账号信息中
                    if 'user_id' in item:
                        account['user_id'] = item['user_id']
                    # 如果提供了 cf_clearance，添加到账号信息中
                    if 'cf_clearance' in item:
                        account['cf_clearance'] = item['cf_clearance']
                    # 如果提供了 auth_type，添加到账号信息中
                    if 'auth_type' in item:
                        account['auth_type'] = item['auth_type']
                    if 'checkin_path' in item:
                        account['checkin_path'] = item['checkin_path']
                    # 可选：登录凭据（用于 session 过期自动续期）
                    if 'login_username' in item:
                        account['login_username'] = item['login_username']
                    if 'login_password' in item:
                        account['login_password'] = item['login_password']
                    accounts.append(account)
            return accounts
    except json.JSONDecodeError:
        pass

    # 简单格式: URL#SESSION,URL#SESSION
    for part in accounts_str.split(','):
        part = part.strip()
        if '#' in part:
            url, session = part.split('#', 1)
            accounts.append({
                'url': url.strip(),
                'session': session.strip(),
                'name': ''
            })

    return accounts


def load_config_from_cloud(config_url: str, config_auth: str = None) -> Optional[str]:
    """
    从云端（WebDAV）加载配置

    支持:
    - 坚果云 WebDAV
    - 群晖 NAS WebDAV
    - NextCloud WebDAV
    - 任何支持 WebDAV/直接链接的云存储

    Args:
        config_url: 配置文件 URL (WebDAV 或直接下载链接)
        config_auth: 认证信息，格式:
            - Basic Auth: "username:password"
            - Token Auth: "token:your_token"
    """
    try:
        headers = {}

        if config_auth:
            if config_auth.startswith('token:'):
                headers['Authorization'] = 'Bearer ' + config_auth[6:]
            elif ':' in config_auth:
                import base64 as b64mod
                credentials = b64mod.b64encode(config_auth.encode('utf-8')).decode('utf-8')
                headers['Authorization'] = 'Basic ' + credentials

        print(f'[云端] 正在从云端加载配置: {NewAPICheckin._mask_url(config_url)}')

        resp = requests.get(config_url, headers=headers, timeout=30)

        if resp.status_code == 401:
            print('[云端] 认证失败: 请检查 CONFIG_AUTH 配置')
            return None
        elif resp.status_code == 404:
            print('[云端] 配置文件不存在: 请先通过配置生成器保存到云端')
            return None
        elif resp.status_code != 200:
            print(f'[云端] 加载失败: HTTP {resp.status_code}')
            return None

        data = resp.json()

        if isinstance(data, list):
            accounts_str = json.dumps(data)
            print(f'[云端] 成功加载 {len(data)} 个账号配置')
            return accounts_str
        elif isinstance(data, dict) and 'accounts' in data:
            accounts = data['accounts']
            accounts_str = json.dumps(accounts)
            print(f'[云端] 成功加载 {len(accounts)} 个账号配置')

            if data.get('feishu'):
                fs = data['feishu']
                if fs.get('app_id') and not os.environ.get('FEISHU_APP_ID'):
                    os.environ['FEISHU_APP_ID'] = fs['app_id']
                if fs.get('app_secret') and not os.environ.get('FEISHU_APP_SECRET'):
                    os.environ['FEISHU_APP_SECRET'] = fs['app_secret']
                if fs.get('chat_id') and not os.environ.get('FEISHU_CHAT_ID'):
                    os.environ['FEISHU_CHAT_ID'] = fs['chat_id']
                if fs.get('app_id'):
                    print('[云端] 已从云端加载飞书通知配置')

            return accounts_str
        else:
            print('[云端] 配置格式错误: 无法解析账号列表')
            return None

    except json.JSONDecodeError:
        print('[云端] 配置文件不是有效的 JSON 格式')
        return None
    except requests.exceptions.Timeout:
        print('[云端] 请求超时')
        return None
    except requests.exceptions.RequestException as e:
        print(f'[云端] 网络请求失败: {e}')
        return None
    except Exception as e:
        print(f'[云端] 加载失败: {e}')
        return None

def load_config_from_local_file(config_path: str = None) -> Optional[str]:
    """Load accounts saved by the local web console."""
    base_dir = os.path.dirname(os.path.abspath(__file__))
    candidates = []

    if config_path:
        candidates.append(config_path)
    env_path = os.environ.get('LOCAL_CONFIG_PATH', '')
    if env_path:
        candidates.append(env_path)

    candidates.extend([
        os.path.join(base_dir, 'local_config.json'),
        os.path.join(base_dir, 'newapi_accounts.json'),
    ])

    seen = set()
    for path in candidates:
        if not path or path in seen:
            continue
        seen.add(path)
        if not os.path.exists(path):
            continue

        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)

            if isinstance(data, list):
                accounts = data
            elif isinstance(data, dict):
                accounts = data.get('accounts', [])
                feishu = data.get('feishu', {})
                if isinstance(feishu, dict):
                    if feishu.get('app_id') and not os.environ.get('FEISHU_APP_ID'):
                        os.environ['FEISHU_APP_ID'] = feishu['app_id']
                    if feishu.get('app_secret') and not os.environ.get('FEISHU_APP_SECRET'):
                        os.environ['FEISHU_APP_SECRET'] = feishu['app_secret']
                    if feishu.get('chat_id') and not os.environ.get('FEISHU_CHAT_ID'):
                        os.environ['FEISHU_CHAT_ID'] = feishu['chat_id']
            else:
                accounts = []

            if isinstance(accounts, list) and accounts:
                print(f'[local] Loaded {len(accounts)} account(s) from {path}')
                return json.dumps(accounts, ensure_ascii=False)
        except Exception as e:
            print(f'[local] Failed to load {path}: {e}')

    return None


def main():
    """主函数"""
    import pytz
    beijing_tz = pytz.timezone('Asia/Shanghai')
    execution_time = datetime.now(beijing_tz).strftime("%Y-%m-%d %H:%M:%S")
    print('=' * 50)
    print('NewAPI 自动签到')
    print(f'执行时间: {datetime.now(beijing_tz).strftime("%Y-%m-%d %H:%M:%S")}')
    print('=' * 50)

    config_url = os.environ.get('CONFIG_URL', '')
    config_auth = os.environ.get('CONFIG_AUTH', '')

    accounts_str = ''

    if config_url:
        accounts_str = load_config_from_cloud(config_url, config_auth) or ''

    if not accounts_str:
        accounts_str = os.environ.get('NEWAPI_ACCOUNTS', '')

    if not accounts_str:
        accounts_str = load_config_from_local_file() or ''

    if not accounts_str:
        print('[错误] 未配置账号信息')
        print('请设置 CONFIG_URL（云端配置）或 NEWAPI_ACCOUNTS（本地配置）环境变量')
        sys.exit(1)

    accounts = parse_accounts(accounts_str)

    if not accounts:
        print('[错误] 账号配置解析失败')
        sys.exit(1)

    print(f'共 {len(accounts)} 个账号待签到\n')

    success_count = 0
    fail_count = 0
    checkin_results = []

    for i, account in enumerate(accounts, 1):
        url = account['url']
        session_cookie = account['session']
        user_id = account.get('user_id')  # 获取用户ID（如果提供）
        cf_clearance = account.get('cf_clearance')  # 获取 CF clearance（如果提供）
        auth_type = account.get('auth_type', 'session')  # 认证方式
        checkin_path = account.get('checkin_path')  # 签到路径（如果提供）
        login_username = account.get('login_username')  # 可选：登录凭据（自动续期用）
        login_password = account.get('login_password')
        name = account.get('name') or f'账号{i}'

        print(f'[{i}/{len(accounts)}] {name}')
        print(f'  站点: {NewAPICheckin._mask_url(url)}')
        print(f'  认证: {auth_type}')
        if user_id:
            print(f'  用户ID: {NewAPICheckin._mask_user_id(user_id)}')

        client = NewAPICheckin(url, session_cookie, user_id, cf_clearance, auth_type, checkin_path, login_username, login_password)

        # 获取用户信息
        user_info = client.get_user_info()
        if user_info:
            username = user_info.get('username', '未知')
            # 用户名也脱敏，只显示前3个字符
            masked_username = username[:3] + '***' if len(username) > 3 else '***'
            print(f'  用户: {masked_username}')
        else:
            print('  用户: 获取失败（可能 session 已过期）')

        # 执行签到
        result = client.checkin()
        checkin_count = 0  # 默认值，避免历史接口失败时未定义

        if result['success']:
            success_count += 1
            print(f'  结果: [成功] {result["message"]}')

            # 显示签到日期
            if result['checkin_date']:
                print(f'  日期: {result["checkin_date"]}')

            # 显示获得的额度（格式化显示）
            if result['quota_awarded']:
                quota = result['quota_awarded']
                # 格式化额度显示
                if quota >= 1000000:
                    quota_str = f'{quota / 1000000:.2f}M'
                elif quota >= 1000:
                    quota_str = f'{quota / 1000:.2f}K'
                else:
                    quota_str = str(quota)
                print(f'  奖励: +{quota_str} 额度 ({quota:,} tokens)')

            # 获取本月签到统计
            history = client.get_checkin_history()
            if history and history.get('stats'):
                stats = history['stats']
                checkin_count = stats.get('checkin_count', 0)
                total_quota = stats.get('total_quota', 0)
                if total_quota >= 1000000:
                    total_str = f'{total_quota / 1000000:.2f}M'
                elif total_quota >= 1000:
                    total_str = f'{total_quota / 1000:.2f}K'
                else:
                    total_str = str(total_quota)
                print(f'  统计: 本月已签 {checkin_count} 天，累计 {total_str} 额度')

            # 收集结果用于飞书通知
            account_result = {
                'name': name,
                'success': True,
                'message': result['message'],
                'quota_awarded': result.get('quota_awarded'),
                'checkin_count': checkin_count
            }
            checkin_results.append(account_result)
        elif '签到' in result.get('message', '') and ('今' in result.get('message', '') or 'already' in result.get('message','').lower() or 'repeat' in result.get('message','').lower()):
            success_count += 1  # 今日/今天已签到也视为成功
            print(f'  结果: [成功] {result["message"]}')
            account_result = {
                'name': name,
                'success': True,
                'message': result['message'],
            }
            checkin_results.append(account_result)
        elif '未开放' in result.get('message', '') or 'not_open' in result.get('message', '').lower():
            # 站点签到功能/活动整体未开放（站点没开门），不是本工具或账号的故障：
            # 不计入失败数，也不触发重试与浏览器兜底。
            print(f'  结果: [未开放] {result["message"]}')
            account_result = {
                'name': name,
                'success': False,
                'not_open': True,
                'message': result['message'],
            }
            checkin_results.append(account_result)
        else:
            fail_count += 1
            print(f'  结果: [失败] {result["message"]}')

            # 收集结果用于飞书通知
            message = result.get('message', '')
            account_result = {
                'name': name,
                'success': False,
                'message': message,
                'session_expired': 'session' in message.lower() or '认证' in message
            }
            checkin_results.append(account_result)

        print()

    # 汇总
    print('=' * 50)
    print(f'签到完成: 成功 {success_count}, 失败 {fail_count}')
    print('=' * 50)

    # 发送飞书通知
    if send_checkin_notification:
        print('正在发送飞书通知...')
        send_checkin_notification(checkin_results, execution_time)
    elif os.environ.get('FEISHU_APP_ID'):
        print('[警告] 已配置 FEISHU_APP_ID 但无法导入通知模块')

    # 如果全部失败则返回错误码
    if fail_count == len(accounts):
        sys.exit(1)


if __name__ == '__main__':
    main()

