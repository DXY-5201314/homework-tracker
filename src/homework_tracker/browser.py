from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from playwright.sync_api import BrowserContext, Page, sync_playwright

from .storage import AppStorage

LogFn = Callable[[str], None]

BROWSER_LOCK = threading.Lock()


def _noop_log(_msg: str) -> None:
    pass


def _channel_candidates(preferred: str | None) -> list[str | None]:
    candidates: list[str | None] = []
    for ch in [preferred, "msedge", "chrome", None]:
        norm = ch.strip() if isinstance(ch, str) else None
        if norm == "":
            norm = None
        if norm not in candidates:
            candidates.append(norm)
    return candidates


@contextmanager
def open_persistent_context(
    storage: AppStorage,
    config: dict[str, Any],
    log_cb: LogFn | None = None,
    headless: bool = False,
) -> Iterator[BrowserContext]:
    """Launch a persistent Playwright browser context using Edge (with graceful fallback)."""
    log = log_cb or _noop_log
    storage.ensure_dirs()
    preferred = str(config.get("browser_channel") or "msedge")
    last_error: Exception | None = None

    with BROWSER_LOCK:
        with sync_playwright() as p:
            context: BrowserContext | None = None
            for channel in _channel_candidates(preferred):
                kwargs: dict[str, Any] = {
                    "user_data_dir": str(storage.profile_dir),
                    "headless": headless,
                    "viewport": {"width": 1280, "height": 840},
                    "ignore_https_errors": False,
                }
                if channel:
                    kwargs["channel"] = channel
                try:
                    label = channel or "chromium"
                    log(f"正在启动浏览器（{label}）...")
                    context = p.chromium.launch_persistent_context(**kwargs)
                    break
                except Exception as exc:
                    last_error = exc
                    log(f"启动 {channel or 'chromium'} 失败，尝试下一个候选：{exc}")

            if context is None:
                raise RuntimeError(
                    f"无法启动浏览器，请确认本机已安装 Microsoft Edge 或 Chrome。最后错误：{last_error}"
                )

            try:
                yield context
            finally:
                try:
                    context.close()
                except Exception:
                    pass


def get_primary_page(context: BrowserContext) -> Page:
    if context.pages:
        return context.pages[0]
    return context.new_page()


def is_yuketang_logged_in(page: Page) -> bool:
    try:
        res = page.evaluate(
            """async () => {
                for (const xtbz of ['ykt', 'cloud']) {
                    try {
                        const r = await fetch('/v2/api/web/courses/list?identity=2', {
                            credentials: 'include',
                            headers: { 'xtbz': xtbz }
                        });
                        if (!r.ok) continue;
                        const data = await r.json();
                        if (data && (data.errcode === 0 || data.code === 0 || (data.data && (data.data.list || data.data.courses)))) {
                            return true;
                        }
                    } catch (e) {}
                }
                return false;
            }"""
        )
        return bool(res)
    except Exception:
        return False


def is_zhihuishu_logged_in(page: Page) -> bool:
    try:
        url = (page.url or "").lower()
        if not url or url.startswith("about:"):
            return False
        if "passport.zhihuishu.com" in url or "/login" in url:
            return False
        if any(host in url for host in ("onlineweb.zhihuishu.com", "studyweb", "coursehome", "stuonline")):
            # Confirm login form isn't shown inline
            has_login_input = page.evaluate(
                """() => {
                    const pwd = document.querySelector('input[type="password"]');
                    return !!(pwd && pwd.offsetParent !== null);
                }"""
            )
            return not bool(has_login_input)
        return False
    except Exception:
        return False


def wait_for_yuketang_login(page: Page, timeout_seconds: int, log_cb: LogFn) -> bool:
    if is_yuketang_logged_in(page):
        return True
    log_cb("检测到长江雨课堂尚未登录，请在弹出的 Edge 窗口中使用微信扫码登录...")
    deadline = time.time() + max(15, int(timeout_seconds))
    while time.time() < deadline:
        time.sleep(2.0)
        if page.is_closed():
            log_cb("浏览器窗口已关闭，取消等待登录。")
            return False
        if is_yuketang_logged_in(page):
            log_cb("长江雨课堂登录成功，登录态已保存到本地。")
            return True
    log_cb("等待长江雨课堂登录超时。")
    return False


def wait_for_zhihuishu_login(page: Page, timeout_seconds: int, log_cb: LogFn) -> bool:
    if is_zhihuishu_logged_in(page):
        return True
    log_cb("检测到智慧树尚未登录，请在弹出的 Edge 窗口中手动登录（如出现滑块验证请手动完成）...")
    deadline = time.time() + max(15, int(timeout_seconds))
    while time.time() < deadline:
        time.sleep(2.0)
        if page.is_closed():
            log_cb("浏览器窗口已关闭，取消等待登录。")
            return False
        if is_zhihuishu_logged_in(page):
            log_cb("智慧树登录成功，登录态已保存到本地。")
            return True
    log_cb("等待智慧树登录超时。")
    return False


def open_for_login(
    platform: str,
    config: dict[str, Any],
    storage: AppStorage,
    log_cb: LogFn | None = None,
) -> tuple[bool, str]:
    log = log_cb or _noop_log
    timeout = int(config.get("login_timeout_seconds") or 240)
    with open_persistent_context(storage, config, log_cb=log, headless=False) as context:
        page = get_primary_page(context)
        if platform == "yuketang":
            base_url = str(config.get("yuketang_base_url") or "https://changjiang.yuketang.cn").rstrip("/")
            target = f"{base_url}/v2/web/index"
            log(f"正在打开长江雨课堂：{target}")
            page.goto(target, wait_until="domcontentloaded", timeout=45000)
            time.sleep(1.5)
            ok = wait_for_yuketang_login(page, timeout, log)
            if ok:
                time.sleep(1.0)
                return True, "长江雨课堂已登录，会话已持久保存。"
            return False, "长江雨课堂未完成登录或已超时。"
        elif platform == "zhihuishu":
            target = str(config.get("zhihuishu_home_url") or "https://onlineweb.zhihuishu.com/onlinestuh5")
            log(f"正在打开智慧树：{target}")
            page.goto(target, wait_until="domcontentloaded", timeout=45000)
            time.sleep(2.0)
            ok = wait_for_zhihuishu_login(page, timeout, log)
            if ok:
                time.sleep(2.0)
                return True, "智慧树已登录，会话已持久保存。"
            return False, "智慧树未完成登录或已超时。"
        else:
            return False, f"不支持的平台：{platform}"
