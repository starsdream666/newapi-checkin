# -*- coding: utf-8 -*-
"""sotamodel.net (NEW API) 多账号自动签到脚本。

本地运行:
    python checkin.py
    账号配置读 accounts.json, session 缓存复用见 sessions.json。

GitHub Actions 运行:
    账号配置从环境变量 ACCOUNTS_JSON 读入(由 GitHub secret 注入, 结构同 accounts.json),
    结果以 markdown 表格写入 $GITHUB_STEP_SUMMARY(工作流页面 job summary 可见),
    工作流环境无缓存文件, 每次运行自动登录换 session, 不会过期。

工作机制(session 缓存复用, 仅本地有缓存时生效):
    1. 优先使用缓存 session 直接签到;
    2. /api/user/self 探测确认 session 失效时, 自动用账号密码重新登录并覆盖缓存;
    3. 签到前后各查一次余额(data.quota), 随结果一起展示。

用法:
    python checkin.py
"""

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime

# 控制台输出统一走 UTF-8, 避免中文/emoji 在 GBK 管道下抛编码异常
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "accounts.json")
SESSION_CACHE_FILE = os.path.join(BASE_DIR, "sessions.json")
LOG_FILE = os.path.join(BASE_DIR, "checkin.log")

LOGIN_URL = "https://sotamodel.net/api/user/login?turnstile="
CHECKIN_URL = "https://sotamodel.net/api/user/sota-agent-checkin"
SELF_URL = "https://sotamodel.net/api/user/self"
TIMEOUT = 20

BASE_HEADERS = {
    "accept": "application/json, text/plain, */*",
    "accept-language": "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6",
    "cache-control": "no-store",
    "origin": "https://sotamodel.net",
    "referer": "https://sotamodel.net/agents",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36 Edg/151.0.0.0"
    ),
}


def log(msg):
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        print(line)
    except Exception:
        pass  # 任务计划程序无控制台时 stdout 不可用
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_accounts():
    # GitHub Actions 下优先读环境变量 ACCOUNTS_JSON(由 secret 注入)
    env_json = os.environ.get("ACCOUNTS_JSON")
    if env_json:
        data = json.loads(env_json)
    else:
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            raise ValueError(
                "未配置账号: GitHub Actions 请设置 secret ACCOUNTS_JSON, 本地运行请创建 accounts.json"
            )
    if isinstance(data, dict):  # 兼容 {"accounts": [...]} 写法
        data = data.get("accounts", [])
    if not isinstance(data, list) or not data:
        raise ValueError("账号配置格式错误: 应为账号对象数组")
    return data


def request_json(url, data=None, headers=None, method="POST"):
    """发送请求, 返回 (status, headers, body)。网络层错误抛 urllib.error.URLError。"""
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return resp.status, resp.headers, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode("utf-8", errors="replace")


def login(username, password):
    """账号密码登录。返回 (session, server_user_id, detail)。失败时 session 为 None。"""
    headers = dict(BASE_HEADERS)
    headers["content-type"] = "application/json"
    headers["new-api-user"] = "0"
    payload = json.dumps({"username": username, "password": password}).encode("utf-8")
    try:
        status, resp_headers, body = request_json(LOGIN_URL, data=payload, headers=headers)
    except urllib.error.URLError as e:
        return None, None, f"网络错误: {e.reason}"

    # 从 Set-Cookie 里提取 session=...
    session = None
    for sc in resp_headers.get_all("Set-Cookie") or []:
        first = sc.split(";", 1)[0].strip()
        if first.lower().startswith("session="):
            session = first.split("=", 1)[1].strip()
            break

    text = body.strip()
    message = text
    uid = None
    ok = status < 400
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            ok = bool(data.get("success"))
            message = str(data.get("message") or data.get("msg") or text)
            d = data.get("data")
            # 尝试从多种返回结构里提取用户 id
            if isinstance(d, dict):
                uid = d.get("id") or d.get("user_id") or d.get("userId")
                if isinstance(d.get("user"), dict):
                    uid = uid or d["user"].get("id")
            elif isinstance(d, str):
                try:
                    dd = json.loads(d)
                    if isinstance(dd, dict):
                        uid = dd.get("id") or dd.get("user_id") or dd.get("userId")
                except ValueError:
                    pass
    except ValueError:
        pass

    if not session:
        return None, None, f"未收到 session cookie | HTTP {status} | {message[:200]}"
    if not ok:
        return None, None, f"HTTP {status} | {message[:200]}"
    return session, uid, message[:200]


def self_info(session, user_id=0):
    """调 /api/user/self。返回 (status, user_id, quota)。网络错误时 status 为 None。

    new-api-user 头必须与 session 登录用户一致, 否则接口返回 401。
    """
    headers = dict(BASE_HEADERS)
    headers["new-api-user"] = str(user_id or 0)
    headers["cookie"] = f"session={session}"
    try:
        status, _, body = request_json(SELF_URL, data=None, method="GET", headers=headers)
    except urllib.error.URLError:
        return None, None, None
    uid = None
    quota = None
    if status == 200:
        try:
            data = json.loads(body)
            if isinstance(data, dict) and isinstance(data.get("data"), dict):
                d = data["data"]
                uid = d.get("id")
                quota = d.get("quota")
        except ValueError:
            pass
    return status, uid, quota


def relogin(username, password):
    """账号密码登录并确定 user_id/余额。返回 (session, uid, quota, detail)。失败 session=None。"""
    session, server_uid, detail = login(username, password)
    if session is None:
        return None, None, None, detail
    status, uid, quota = self_info(session, server_uid or 0)
    return session, uid or server_uid, quota, detail


def needs_relogin_by_message(summary):
    """签到接口 HTTP 200 但 message 提示登录态失效时, 也需重新登录。"""
    low = summary.lower()
    return any(
        kw in low
        for kw in ("登录", "login", "unauthorized", "expired", "未授权", "已失效", "session")
    )


def load_session_cache():
    try:
        with open(SESSION_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_session_cache(cache):
    try:
        tmp = SESSION_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=2)
        os.replace(tmp, SESSION_CACHE_FILE)
    except OSError:
        pass


def checkin(session, user_id):
    """发送签到请求, 返回 (state, 摘要)。state: ok / warn / error。"""
    headers = dict(BASE_HEADERS)
    headers["new-api-user"] = str(user_id)
    headers["cookie"] = f"session={session}"
    try:
        status, _, body = request_json(CHECKIN_URL, data=b"", headers=headers)
    except urllib.error.URLError as e:
        return ("error", f"网络错误: {e.reason}")

    state = "ok" if status < 400 else "error"
    text = body.strip()
    message = text
    if text:
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                # 接口返回 success=false(如"今日已签到")归为 warn, 优先展示 message
                if data.get("success") is not None and not data["success"]:
                    state = "warn"
                message = str(
                    data.get("message")
                    or data.get("msg")
                    or data.get("error")
                    or text
                )
        except ValueError:
            pass
    if len(message) > 300:
        message = message[:300] + "..."
    return (state, f"HTTP {status} | {message}")


QUOTA_PER_DOLLAR = 500_000  # NEW API 额度换算: 500,000 quota = $1


def fmt_quota(q):
    """余额格式化: 原始 quota 值 ÷ 500,000 换算为美元显示。None -> "-"。"""
    if q is None:
        return "-"
    try:
        dollars = float(q) / QUOTA_PER_DOLLAR
        return f"${dollars:,.2f}"
    except (TypeError, ValueError):
        return str(q)


def write_summary(rows, errors):
    """写 GitHub Actions job summary(markdown 表格)。本地运行无此环境变量时跳过。"""
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_file:
        return
    try:
        lines = [
            "## NEW API 每日签到",
            "",
            "| 账号 | 签到结果 | 签到前余额 | 签到后余额 |",
            "| --- | --- | --- | --- |",
        ]
        for r in rows:
            name = str(r["name"]).replace("|", "\\|").replace("\n", " ")
            detail = str(r["detail"]).replace("|", "\\|").replace("\n", " ")
            lines.append(
                f"| {name} | {r['icon']} {detail} | {r['q_before']} | {r['q_after']} |"
            )
        lines.append("")
        lines.append(f"共 {len(rows)} 个账号, {errors} 个请求失败")
        with open(summary_file, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main():
    try:
        accounts = load_accounts()
    except (OSError, ValueError) as e:
        log(f"读取配置失败: {e}")
        return 1

    cache = load_session_cache()
    errors = 0
    rows = []
    for idx, acc in enumerate(accounts):
        name = acc.get("name") or "未命名账号"
        username = str(acc.get("username") or "").strip()
        password = str(acc.get("password") or "")
        user_id = acc.get("user_id")
        session = str(acc.get("session") or "").strip()
        has_login = bool(username and password and not username.startswith("在此"))

        # 缓存 key: 有真实 username 用 username, 否则用 name#序号
        key = username if has_login else f"{name}#{idx}"
        cached = cache.get(key) or {}
        # 可用 session 优先级: 缓存文件 > accounts.json 的 session 字段
        session = str(cached.get("session") or "").strip() or session
        user_id = cached.get("user_id") or user_id

        quota_before = None
        quota_after = None

        if not session:
            if not has_login:
                log(f"{name}: 跳过(未配置 username/password 或 session)")
                rows.append({"name": name, "icon": "⏭️", "detail": "跳过: 未配置凭据", "q_before": "-", "q_after": "-"})
                continue
            state, summary = ("error", "无可用 session, 需登录")
        else:
            # 签到前: 探测 session 有效性并取余额
            self_status, _, quota_before = self_info(session, user_id or 0)
            if self_status is None or self_status >= 400:
                state, summary = ("error", f"session 已失效(探测 HTTP {self_status})")
            else:
                state, summary = checkin(session, user_id or 0)
                # HTTP 200 但 message 提示登录态失效时视为过期
                if state == "warn" and needs_relogin_by_message(summary):
                    state = "error"

        # session 失效 → 用账号密码重新登录换新 session
        if state == "error" and has_login:
            had_session = bool(session)
            new_session, uid, quota, detail = relogin(username, password)
            if new_session is None:
                errors += 1
                log(f"{name}: ❌ 重新登录失败 | {detail}")
                rows.append({"name": name, "icon": "❌", "detail": f"重新登录失败 | {detail}", "q_before": fmt_quota(quota_before), "q_after": "-"})
                continue
            cache[key] = {"session": new_session, "user_id": uid}
            save_session_cache(cache)
            user_id = uid
            session = new_session
            quota_before = quota
            if had_session:
                log(f"{name}: session 已过期, 重新登录成功(user {uid})")
            else:
                log(f"{name}: 首次登录成功(user {uid})")
            state, summary = checkin(session, uid)
        elif state == "error" and not has_login:
            errors += 1
            log(f"{name}: ❌ session 已失效且未配置账号密码, 请在 accounts.json 填写 username/password | {summary}")
            rows.append({"name": name, "icon": "❌", "detail": f"session 已失效且未配置账号密码 | {summary}", "q_before": fmt_quota(quota_before), "q_after": "-"})
            continue

        # 签到后余额
        if state != "error" and session:
            _, _, quota_after = self_info(session, user_id or 0)

        icon = {"ok": "✅", "warn": "⚠️", "error": "❌"}[state]
        if state == "error":
            errors += 1
        log(f"{name} (user {user_id}): {icon} {summary} | 余额 {fmt_quota(quota_before)} → {fmt_quota(quota_after)}")
        rows.append({"name": name, "icon": icon, "detail": summary, "q_before": fmt_quota(quota_before), "q_after": fmt_quota(quota_after)})

    log(f"全部结束: {len(accounts)} 个账号, {errors} 个请求失败")
    write_summary(rows, errors)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
