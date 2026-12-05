import random

from config import (
    USER_AGENTS,
    get_effective_proxy_string,
    is_headless_forced,
    is_local_mode,
    is_stealth_enabled,
)
from utils.stealth import apply_stealth, get_browser_launch_args


def create_browser_context(playwright, user_agent=None, viewport=None):
    """
    使用调用方传入的 Playwright 实例创建 Chromium 浏览器与上下文（兼容旧接口）。

    早期实现忽略传入的 playwright，转而调用 browser_factory 自行 start()，
    会在同一线程额外启动一个 Playwright 实例并泄漏驱动进程。这里直接复用
    调用方已启动的实例，保证 with sync_playwright() 能完整回收资源。
    返回: (browser, context)
    """
    if playwright is None:
        raise ValueError("create_browser_context 需要已启动的 Playwright 实例")

    headless = is_headless_forced() or not is_local_mode()
    launch_args = get_browser_launch_args(browser_type="chromium", headless=headless)

    try:
        proxy_url = get_effective_proxy_string(exclusive=True)
    except Exception:
        proxy_url = ""
    proxy = {"server": proxy_url} if proxy_url else None

    try:
        browser = playwright.chromium.launch(
            headless=headless,
            channel="chrome",
            args=launch_args,
            proxy=proxy,
        )
    except Exception:
        browser = playwright.chromium.launch(
            headless=headless,
            args=launch_args,
            proxy=proxy,
        )

    context = browser.new_context(
        viewport=viewport or {"width": 1920, "height": 1080},
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        user_agent=user_agent or random.choice(USER_AGENTS),
        ignore_https_errors=True,
        bypass_csp=True,
    )
    if is_stealth_enabled():
        apply_stealth(context, browser_type="chromium")
    return browser, context