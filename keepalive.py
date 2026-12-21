#!/usr/bin/env python3
"""FundiGraph keep-alive.

Two tasks:
  aura  - check the Neo4j Aura instance in the configured project and resume it
          if it is paused / suspended (no-op when it is already running).
  site  - request the Render-hosted site and retry until it answers with a
          healthy response, so the page is warm and accessible.

Usage:
  python keepalive.py all|aura|site

Only the Python standard library is used, so no pip install is required.
"""

from __future__ import annotations

import base64
import http.cookiejar
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# --------------------------------------------------------------------------- #
# Configuration (override through environment variables / repo variables)
# --------------------------------------------------------------------------- #

AURA_API = "https://api.neo4j.io"
AURA_TOKEN_URL = f"{AURA_API}/oauth/token"
AURA_INSTANCES_URL = f"{AURA_API}/v1/instances"

DEFAULT_PROJECT_ID = "10b1b43b-f017-4800-8f8a-a93d16c557a6"
# FundiGraph Studio (RAG) — 带登录/聊天/问答，需要检查可访问性 + 管理员登录
DEFAULT_SITE_URL = "https://fundigraph-rag.onrender.com/"
DEFAULT_SITE_EXPECT_TEXT = "FundiGraph"
# 原版 FundiGraph 知识图谱浏览站 — 仅检查可访问性（无登录接口）
DEFAULT_SITE_URL_EXTRA = "https://fundigraph-github-io.onrender.com/"
DEFAULT_SITE_EXPECT_TEXT_EXTRA = "FundiGraph"

AURA_WAIT_SECONDS = int(os.environ.get("AURA_WAIT_SECONDS") or "600")
AURA_POLL_SECONDS = int(os.environ.get("AURA_POLL_SECONDS") or "10")

SITE_ATTEMPTS = int(os.environ.get("SITE_ATTEMPTS") or "4")
SITE_RETRY_DELAY = int(os.environ.get("SITE_RETRY_DELAY_SECONDS") or "15")
SITE_TIMEOUT = int(os.environ.get("SITE_TIMEOUT_SECONDS") or "60")

# Admin login keep-alive
ADMIN_USERNAME = (os.environ.get("ADMIN_USERNAME") or "").strip()
ADMIN_PASSWORD = (os.environ.get("ADMIN_PASSWORD") or "").strip()
LOGIN_ATTEMPTS = int(os.environ.get("LOGIN_ATTEMPTS") or "3")

# Statuses that mean "the instance is not usable right now but is on its way".
TRANSIENT_STATUSES = {"resuming", "restoring", "creating", "updating"}
# Statuses that mean "definitely broken, stop waiting".
DEAD_STATUSES = {"failed", "destroyed", "terminated", "deleting"}


# --------------------------------------------------------------------------- #
# Logging helpers (GitHub Actions annotations + plain stdout)
# --------------------------------------------------------------------------- #


def _escape(message: str) -> str:
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def log(message: str) -> None:
    print(message, flush=True)


def notice(message: str) -> None:
    print(f"::notice::{_escape(message)}", flush=True)


def warning(message: str) -> None:
    print(f"::warning::{_escape(message)}", flush=True)


def error(message: str) -> None:
    print(f"::error::{_escape(message)}", flush=True)


# --------------------------------------------------------------------------- #
# Tiny HTTP helper
# --------------------------------------------------------------------------- #


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = 60,
) -> tuple[int, bytes]:
    """Perform an HTTP request and return (status_code, body).

    HTTP error statuses are returned instead of raised so callers can decide
    whether to retry.
    """
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except Exception:  # pragma: no cover - defensive
            body = b""
        return exc.code, body


# --------------------------------------------------------------------------- #
# Neo4j Aura
# --------------------------------------------------------------------------- #


def aura_token(client_id: str, client_secret: str) -> str:
    """Exchange Aura API credentials for an OAuth bearer token."""
    credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    status, body = http_request(
        AURA_TOKEN_URL,
        method="POST",
        headers={
            "Authorization": f"Basic {credentials}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        data=b"grant_type=client_credentials",
    )
    if status != 200:
        raise RuntimeError(f"Aura token request failed: HTTP {status}: {body[:300]!r}")
    return json.loads(body)["access_token"]


def aura_call(token: str, method: str, path: str) -> dict:
    """Call an Aura API endpoint and return the decoded JSON payload."""
    status, body = http_request(
        AURA_API + path,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        data=b"" if method == "POST" else None,
    )
    if status not in (200, 202, 204):
        raise RuntimeError(f"Aura API {method} {path} -> HTTP {status}: {body[:300]!r}")
    if not body:
        return {}
    return json.loads(body)


def get_instances(token: str, project_id: str, instance_id: str) -> list[dict]:
    """Return the target instance(s): by explicit id, or everything in the project.

    Note: the list endpoint (GET /v1/instances) does NOT include the `status`
    field. We therefore fetch each instance individually to obtain its real
    current status; otherwise a running instance would be misread as unknown
    and resume would be called unnecessarily.
    """
    if instance_id:
        payload = aura_call(token, "GET", f"/v1/instances/{instance_id}")
        return [payload["data"]]

    query = urllib.parse.urlencode({"tenantId": project_id})
    payload = aura_call(token, "GET", f"/v1/instances?{query}")
    summaries = payload.get("data") or []

    detailed: list[dict] = []
    for summary in summaries:
        iid = summary.get("id")
        if not iid:
            detailed.append(summary)
            continue
        try:
            full = aura_call(token, "GET", f"/v1/instances/{iid}")
            detailed.append(full.get("data") or summary)
        except RuntimeError as exc:
            # Keep the summary if the detail call fails; status stays unknown.
            log(f"[aura] 无法获取实例 {iid} 的详细信息: {exc}")
            detailed.append(summary)
    return detailed


def wait_until_running(token: str, instance_id: str, name: str) -> bool:
    """Poll the instance until it reports status=running (or we run out of time)."""
    deadline = time.time() + AURA_WAIT_SECONDS
    last_status: str | None = None

    while time.time() < deadline:
        instance = aura_call(token, "GET", f"/v1/instances/{instance_id}")["data"]
        status = instance.get("status", "unknown")

        if status != last_status:
            log(f"[aura] 实例 {name} 状态: {status}")
            last_status = status

        if status == "running":
            notice(f"Neo4j Aura 实例 {name} 已处于运行状态 (running)。")
            return True

        if status in DEAD_STATUSES:
            error(f"Neo4j Aura 实例 {name} 状态异常: {status}，请到 console.neo4j.io 手动检查。")
            return False

        time.sleep(AURA_POLL_SECONDS)

    error(
        f"等待 Neo4j Aura 实例 {name} 启动超时（{AURA_WAIT_SECONDS}s，最后状态: {last_status}）。"
    )
    return False


def ensure_aura_running() -> bool:
    """Resume the Aura instance if it is not running. Returns True on success."""
    client_id = (os.environ.get("AURA_CLIENT_ID") or "").strip()
    client_secret = (os.environ.get("AURA_CLIENT_SECRET") or "").strip()
    project_id = (os.environ.get("AURA_PROJECT_ID") or DEFAULT_PROJECT_ID).strip()
    instance_id = (os.environ.get("AURA_INSTANCE_ID") or "").strip()

    if not client_id or not client_secret:
        error(
            "未配置 AURA_CLIENT_ID / AURA_CLIENT_SECRET，无法检查或启动 Neo4j Aura 实例。"
            "请在仓库 Settings → Secrets and variables → Actions 中添加这两个 secret。"
        )
        return False

    token = aura_token(client_id, client_secret)
    instances = get_instances(token, project_id, instance_id)

    if not instances:
        error(f"在项目 {project_id} 下没有找到任何 Neo4j Aura 实例。")
        return False

    all_ok = True

    for instance in instances:
        iid = instance.get("id", "")
        name = instance.get("name") or iid or "unknown"
        status = instance.get("status", "unknown")
        log(f"[aura] 实例 {name} ({iid}) 当前状态: {status}")

        if status == "running":
            notice(f"Neo4j Aura 实例 {name} 已在运行，无需操作。")
            continue

        if status not in TRANSIENT_STATUSES:
            # paused / suspended / stopped / anything else -> ask Aura to resume.
            log(f"[aura] 实例 {name} 未在运行（{status}），调用 resume ...")
            try:
                aura_call(token, "POST", f"/v1/instances/{iid}/resume")
            except RuntimeError as exc:
                error(
                    f"恢复 Neo4j Aura 实例 {name} 失败: {exc}。"
                    "如果是计费或账户问题，请到 console.neo4j.io 手动处理。"
                )
                all_ok = False
                continue
            log(f"[aura] 已提交 resume 请求，等待实例变为 running ...")

        if not wait_until_running(token, iid, name):
            all_ok = False

    return all_ok


# --------------------------------------------------------------------------- #
# Render site ping
# --------------------------------------------------------------------------- #


def check_site(
    url: str | None = None,
    expect_text: str | None = None,
    label: str = "site",
) -> bool:
    """GET a site with retries until it responds with HTTP 200 and real content.

    When url/expect_text are omitted, they fall back to the main Studio site
    (SITE_URL / SITE_EXPECT_TEXT). Pass explicit values to check the second site.
    """
    if url is None:
        url = (os.environ.get("SITE_URL") or DEFAULT_SITE_URL).strip()
    if expect_text is None:
        expect_text = (os.environ.get("SITE_EXPECT_TEXT") or DEFAULT_SITE_EXPECT_TEXT).strip()
    if expect_text == "-":
        expect_text = ""

    for attempt in range(1, SITE_ATTEMPTS + 1):
        started = time.time()
        status: int | None = None
        body = b""
        failure = ""

        try:
            status, body = http_request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; FundiGraphKeepalive/1.0)",
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Cache-Control": "no-cache",
                },
                timeout=SITE_TIMEOUT,
            )
        except Exception as exc:  # network error / timeout
            failure = f"{type(exc).__name__}: {exc}"

        elapsed = time.time() - started

        if not failure and status == 200 and body:
            if not expect_text or expect_text.encode("utf-8") in body:
                notice(
                    f"[{label}] 站点访问正常: {url} -> HTTP 200, {len(body)} 字节, "
                    f"耗时 {elapsed:.1f}s（第 {attempt}/{SITE_ATTEMPTS} 次尝试）。"
                )
                return True
            failure = f"HTTP 200 但页面中缺少预期内容 {expect_text!r}"
        elif not failure:
            failure = f"HTTP {status}, {len(body)} 字节"

        log(f"[{label}] 第 {attempt}/{SITE_ATTEMPTS} 次尝试失败: {failure}（耗时 {elapsed:.1f}s）")

        if attempt < SITE_ATTEMPTS:
            log(f"[{label}] {SITE_RETRY_DELAY}s 后重试 ...")
            time.sleep(SITE_RETRY_DELAY)

    error(f"[{label}] 站点 {url} 连续 {SITE_ATTEMPTS} 次访问失败，请检查 Render 服务状态。")
    return False


def check_site_extra() -> bool:
    """检查第二个站点：原版 FundiGraph 知识图谱浏览站（无登录接口，仅唤醒+可访问性）。"""
    url = (os.environ.get("SITE_URL_EXTRA") or DEFAULT_SITE_URL_EXTRA).strip()
    expect_text = (os.environ.get("SITE_EXPECT_TEXT_EXTRA") or DEFAULT_SITE_EXPECT_TEXT_EXTRA).strip()
    if not url or url == "-":
        log("[graph] 未配置第二站点 SITE_URL_EXTRA，跳过。")
        return True
    return check_site(url=url, expect_text=expect_text, label="graph")


# --------------------------------------------------------------------------- #
# Admin login
# --------------------------------------------------------------------------- #


def login_admin() -> bool:
    """Log in as the configured admin to keep the session and the site warm.

    Uses a cookie jar to hold the session cookie returned by /api/auth/login,
    then verifies the session with /api/auth/me.
    """
    if not ADMIN_USERNAME or not ADMIN_PASSWORD:
        warning(
            "未配置 ADMIN_USERNAME / ADMIN_PASSWORD，跳过管理员登录。"
            "请在仓库 Settings → Secrets and variables → Actions 中添加这两个 secret。"
        )
        return False

    base_url = (os.environ.get("SITE_URL") or DEFAULT_SITE_URL).strip().rstrip("/")
    login_url = base_url + "/api/auth/login"
    me_url = base_url + "/api/auth/me"
    payload = json.dumps({"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}).encode("utf-8")

    for attempt in range(1, LOGIN_ATTEMPTS + 1):
        started = time.time()
        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        status: int | None = None
        body = b""
        failure = ""
        try:
            req = urllib.request.Request(
                login_url,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "Mozilla/5.0 (compatible; FundiGraphKeepalive/1.0)",
                    "Cache-Control": "no-cache",
                },
            )
            with opener.open(req, timeout=SITE_TIMEOUT) as response:
                status = response.status
                body = response.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                body = exc.read()
            except Exception:
                body = b""
        except Exception as exc:  # network error / timeout (Render cold start)
            failure = f"{type(exc).__name__}: {exc}"

        elapsed = time.time() - started

        if not failure and status == 200:
            # Verify the session cookie actually authenticates.
            me_ok = False
            try:
                me_req = urllib.request.Request(
                    me_url,
                    headers={"Accept": "application/json", "User-Agent": "FundiGraphKeepalive/1.0"},
                )
                with opener.open(me_req, timeout=SITE_TIMEOUT) as me_response:
                    me_payload = json.loads(me_response.read())
                    me_ok = bool(me_payload.get("authenticated"))
            except Exception:
                pass
            try:
                user = (json.loads(body).get("user") or {}).get("username") or ADMIN_USERNAME
            except Exception:
                user = ADMIN_USERNAME
            notice(
                f"管理员登录成功: {user}，会话验证={'OK' if me_ok else '未确认'}，"
                f"耗时 {elapsed:.1f}s（第 {attempt}/{LOGIN_ATTEMPTS} 次）。"
            )
            return True

        if not failure:
            failure = f"HTTP {status}, {body[:200]!r}"
        log(f"[login] 第 {attempt}/{LOGIN_ATTEMPTS} 次登录失败: {failure}（耗时 {elapsed:.1f}s）")
        if attempt < LOGIN_ATTEMPTS:
            log(f"[login] {SITE_RETRY_DELAY}s 后重试 ...")
            time.sleep(SITE_RETRY_DELAY)

    error(f"管理员账号登录失败（已重试 {LOGIN_ATTEMPTS} 次），请检查 ADMIN_USERNAME / ADMIN_PASSWORD。")
    return False


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def main(argv: list[str]) -> int:
    task = (argv[1] if len(argv) > 1 else "all").strip().lower()
    if task not in ("all", "aura", "site", "login", "site-login"):
        error(f"未知任务: {task!r}，可选值为 all / aura / site / login / site-login。")
        return 2

    results: dict[str, bool] = {}

    if task in ("all", "aura"):
        log("=== 任务: 检查并启动 Neo4j Aura 实例 ===")
        try:
            results["aura"] = ensure_aura_running()
        except Exception as exc:
            error(f"Neo4j Aura 任务异常: {type(exc).__name__}: {exc}")
            results["aura"] = False

    if task in ("all", "site", "site-login"):
        log("=== 任务: 检查 FundiGraph Studio（RAG）可访问性 ===")
        try:
            results["site"] = check_site()
        except Exception as exc:
            error(f"Studio 站点检查任务异常: {type(exc).__name__}: {exc}")
            results["site"] = False

        log("=== 任务: 检查原版 FundiGraph 浏览站可访问性 ===")
        try:
            results["graph"] = check_site_extra()
        except Exception as exc:
            error(f"FundiGraph 浏览站检查任务异常: {type(exc).__name__}: {exc}")
            results["graph"] = False

    if task in ("all", "login", "site-login"):
        log("=== 任务: 登录管理员账号 ===")
        try:
            results["login"] = login_admin()
        except Exception as exc:
            error(f"管理员登录任务异常: {type(exc).__name__}: {exc}")
            results["login"] = False

    log("=== 结果汇总 ===")
    for name, ok in results.items():
        log(f"  {name}: {'OK' if ok else 'FAILED'}")

    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main(sys.argv))
