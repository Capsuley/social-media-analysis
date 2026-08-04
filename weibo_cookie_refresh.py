#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Automatic Weibo cookie maintenance.

The Weibo timeline APIs require a logged-in session, and the session cookie
(``SUB``/``ALF``) expires after roughly a month. Pasting a fresh cookie by hand
every month is exactly the chore this module removes.

How it works
------------
The script owns a **dedicated browser profile** (``browser_profile/``) driven by
Playwright. You log in once with ``--login``; from then on every daily run opens
that profile headlessly, loads the target page and lets Weibo's own JavaScript
perform its session round-trip. Weibo re-issues ``SUB``/``ALF`` whenever a real
browser session visits while still logged in, so a job that runs daily keeps the
cookie alive indefinitely and never needs manual intervention.

This deliberately does *not* touch Edge/Chrome/Firefox profiles. Modern browsers
encrypt their cookie stores precisely to stop other processes reading them, and
that protection should be respected - so the tool logs in to its own profile
instead.

Playwright is an optional dependency; ``weibo_feishu_digest.py`` degrades to the
manual ``--set-cookie`` flow when it is not installed.

    pip install playwright
    python -m playwright install chromium
"""
from __future__ import annotations

import datetime
import logging
import os
import re
import time
from typing import Dict, List, Optional, Sequence, Tuple

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(BASE_DIR, "browser_profile")

CST = datetime.timezone(datetime.timedelta(hours=8))
LOG = logging.getLogger("weibo_digest.cookie")

#: Cookies that actually matter for the timeline endpoints, in a stable order.
WANTED = ("SUB", "SUBP", "ALF", "SCF", "XSRF-TOKEN", "WBPSESS", "_T_WM", "MLOGIN")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

LOGIN_HELP = """\
即将打开一个浏览器窗口（这是本脚本专用的浏览器配置，和你日常用的 Edge/Chrome 互不影响）。

请在弹出的窗口里完成微博登录：
  1. 用微博 App 扫码，或输入账号密码登录
  2. 登录成功、能看到自己的微博首页后，本窗口会自动关闭
  3. 之后每天的定时任务会用同一个浏览器配置自动续期，无需再手动贴 Cookie

如果窗口一直不关闭，说明还没有检测到登录状态，请确认已经真正登录成功。
"""


# --------------------------------------------------------------------------- #
# Expiry helpers (pure stdlib - always available)
# --------------------------------------------------------------------------- #
def cookie_pairs(cookie: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in (cookie or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        out[name.strip()] = value.strip()
    return out


def cookie_expiry(cookie: str) -> Optional[datetime.datetime]:
    """Return when the session dies, decoded from the ``ALF`` cookie.

    ``ALF`` ("auto login failure") holds a unix timestamp, optionally prefixed
    like ``02_1788422287``. It is the authoritative expiry of ``SUB``.
    """
    alf = cookie_pairs(cookie).get("ALF", "")
    match = re.search(r"(\d{10})", alf)
    if not match:
        return None
    try:
        return datetime.datetime.fromtimestamp(int(match.group(1)), CST)
    except (ValueError, OverflowError, OSError):
        return None


def days_left(cookie: str, now: Optional[datetime.datetime] = None) -> Optional[float]:
    expiry = cookie_expiry(cookie)
    if expiry is None:
        return None
    now = now or datetime.datetime.now(CST)
    return (expiry - now).total_seconds() / 86400.0


def expiry_note(cookie: str, now: Optional[datetime.datetime] = None) -> str:
    """Human readable one-liner about the cookie's remaining life."""
    expiry = cookie_expiry(cookie)
    if expiry is None:
        return "Cookie 有效期未知（没有找到 ALF 字段）"
    left = days_left(cookie, now)
    assert left is not None
    if left <= 0:
        return "Cookie 已于 {:%Y-%m-%d %H:%M} 过期".format(expiry)
    return "Cookie 有效期至 {:%Y-%m-%d %H:%M}（剩余 {:.1f} 天）".format(expiry, left)


def is_expiring(cookie: str, within_days: float = 7.0) -> bool:
    left = days_left(cookie)
    return left is not None and left <= within_days


# --------------------------------------------------------------------------- #
# Playwright plumbing (optional dependency)
# --------------------------------------------------------------------------- #
class RefreshError(RuntimeError):
    pass


def playwright_available() -> bool:
    try:
        import playwright.sync_api  # noqa: F401
    except Exception:  # noqa: BLE001
        return False
    return True


def profile_exists() -> bool:
    return os.path.isdir(PROFILE_DIR) and bool(os.listdir(PROFILE_DIR))


def _format_cookies(cookies: Sequence[dict]) -> str:
    """Turn Playwright cookie dicts into a request ``Cookie`` header value."""
    best: Dict[str, str] = {}
    for c in cookies:
        name = c.get("name")
        value = c.get("value")
        domain = (c.get("domain") or "").lstrip(".")
        if not name or value is None:
            continue
        if "weibo" not in domain and "sina" not in domain:
            continue
        # Prefer the weibo.com copy when the same name exists on several domains.
        if name in best and "weibo.com" not in domain:
            continue
        best[name] = value

    ordered: List[str] = []
    for name in WANTED:
        if name in best:
            ordered.append("{}={}".format(name, best.pop(name)))
    for name in sorted(best):
        ordered.append("{}={}".format(name, best[name]))
    return "; ".join(ordered)


_PROBE_JS = """
async (uid) => {
  const url = `https://weibo.com/ajax/statuses/mymblog?uid=${uid}&page=1&feature=0`;
  try {
    const r = await fetch(url, { credentials: 'include' });
    const j = await r.json();
    const list = (j && j.data && j.data.list) || [];
    return { ok: j && j.ok, count: list.length };
  } catch (e) {
    return { ok: 0, count: 0, error: String(e) };
  }
}
"""


def _launch(pw, headless: bool):
    os.makedirs(PROFILE_DIR, exist_ok=True)
    return pw.chromium.launch_persistent_context(
        PROFILE_DIR,
        headless=headless,
        user_agent=USER_AGENT,
        viewport={"width": 1280, "height": 900},
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        args=["--disable-blink-features=AutomationControlled"],
    )


def _session_is_live(page, uid: str) -> Tuple[bool, int]:
    try:
        result = page.evaluate(_PROBE_JS, str(uid))
    except Exception as exc:  # noqa: BLE001
        LOG.debug("probe failed: %s", exc)
        return False, 0
    ok = str(result.get("ok")) == "1"
    return ok, int(result.get("count") or 0)


def refresh_cookie(uid: str, headless: bool = True, timeout_ms: int = 45000) -> str:
    """Open the owned profile, let Weibo renew the session, return the cookie.

    Raises :class:`RefreshError` when Playwright is missing, the profile has
    never been logged in, or the session has lapsed and needs ``--login``.
    """
    if not playwright_available():
        raise RefreshError(
            "未安装 playwright。请运行：\n"
            "  pip install playwright\n"
            "  python -m playwright install chromium"
        )
    if not profile_exists():
        raise RefreshError(
            "还没有可用的浏览器配置。请先运行一次：\n"
            "  python weibo_feishu_digest.py --login"
        )

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        ctx = _launch(pw, headless=headless)
        try:
            page = ctx.new_page()
            page.set_default_timeout(timeout_ms)
            # Loading the profile page is what triggers Weibo's session refresh.
            page.goto("https://weibo.com/u/{}".format(uid), wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=timeout_ms)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2.0)

            live, count = _session_is_live(page, uid)
            if not live:
                raise RefreshError(
                    "浏览器配置里的登录状态已失效，请重新运行：\n"
                    "  python weibo_feishu_digest.py --login"
                )
            cookie = _format_cookies(ctx.cookies())
            if "SUB=" not in cookie:
                raise RefreshError("刷新后没有拿到 SUB Cookie，登录状态可能不完整。")
            LOG.info("cookie refreshed from browser profile (%d posts visible)", count)
            return cookie
        finally:
            ctx.close()


def seed_profile(uid: str, cookie: str, headless: bool = True, timeout_ms: int = 45000) -> str:
    """Bootstrap the owned profile from an existing cookie - no login window.

    Injects a known-good cookie into the persistent browser profile, then loads
    the target page so Weibo binds the session to that browser. Afterwards the
    profile renews itself and the pasted cookie is never needed again.
    """
    if not playwright_available():
        raise RefreshError(
            "未安装 playwright。请运行：\n"
            "  pip install playwright\n"
            "  python -m playwright install chromium"
        )
    pairs = cookie_pairs(cookie)
    if "SUB" not in pairs:
        raise RefreshError("当前 Cookie 里没有 SUB 字段，无法用它初始化浏览器配置。")

    entries = []
    # Cookies without an explicit expiry are *session* cookies and would be
    # dropped when the browser closes - the profile has to keep them on disk.
    expiry = cookie_expiry(cookie)
    expires = (
        expiry.timestamp()
        if expiry
        else (datetime.datetime.now(CST) + datetime.timedelta(days=30)).timestamp()
    )
    for domain in (".weibo.com", ".sina.com.cn"):
        for name, value in pairs.items():
            entries.append(
                {
                    "name": name,
                    "value": value,
                    "domain": domain,
                    "path": "/",
                    "expires": expires,
                    "httpOnly": False,
                    "secure": True,
                    "sameSite": "None",
                }
            )

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        ctx = _launch(pw, headless=headless)
        try:
            ctx.add_cookies(entries)
            page = ctx.new_page()
            page.set_default_timeout(timeout_ms)
            page.goto("https://weibo.com/u/{}".format(uid), wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=timeout_ms)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2.0)

            live, count = _session_is_live(page, uid)
            if not live:
                raise RefreshError(
                    "用现有 Cookie 初始化浏览器配置失败（登录状态无效）。"
                    "请改用 --login 手动登录一次。"
                )
            fresh = _format_cookies(ctx.cookies())
            if "SUB=" not in fresh:
                fresh = cookie
            LOG.info("browser profile seeded from the existing cookie (%d posts visible)", count)
            return fresh
        finally:
            ctx.close()


def interactive_login(uid: str, wait_seconds: int = 300) -> str:
    """Open a visible browser once so the user can log in; return the cookie."""
    if not playwright_available():
        raise RefreshError(
            "未安装 playwright。请运行：\n"
            "  pip install playwright\n"
            "  python -m playwright install chromium"
        )

    from playwright.sync_api import sync_playwright

    print(LOGIN_HELP)
    with sync_playwright() as pw:
        ctx = _launch(pw, headless=False)
        try:
            page = ctx.new_page()
            page.set_default_timeout(60000)
            page.goto("https://weibo.com/login.php", wait_until="domcontentloaded")

            deadline = time.time() + wait_seconds
            last_report = 0.0
            while time.time() < deadline:
                time.sleep(3.0)
                try:
                    if page.is_closed():
                        raise RefreshError("浏览器窗口被关闭，登录未完成。")
                    live, count = _session_is_live(page, uid)
                except RefreshError:
                    raise
                except Exception:  # noqa: BLE001
                    continue
                if live:
                    cookie = _format_cookies(ctx.cookies())
                    if "SUB=" in cookie:
                        print("\n登录成功，已抓取到 {} 条微博，正在保存…".format(count))
                        return cookie
                now = time.time()
                if now - last_report > 30:
                    last_report = now
                    print("等待登录中…（剩余 {:.0f} 秒）".format(deadline - now))
            raise RefreshError("等待登录超时，未检测到登录状态。")
        finally:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
