import random

from config import (
    USER_AGENTS,
    get_effective_proxy_string,
    get_crawler_proxy,
    is_headless_forced,
    is_local_mode,
    is_proxy_disabled,
    is_proxy_manager_enabled,
    is_stealth_enabled,
)
from utils.stealth import apply_stealth, get_browser_launch_args
from utils.logger import get_logger

logger = get_logger(__name__)


def _is_channel_missing_error(exc: Exception) -> bool:
    """判断异常是否明确表示 channel='chrome' 对应的浏览器不存在。

    Playwright 在不同版本下可能报 "channel ... not found"，也可能只报
    "Executable doesn't exist at ..." 并附带 playwright install 提示。
    """
    text = str(exc).lower()
    if 'channel' in text:
        return any(k in text for k in (
            'not found', 'not installed', 'no such', "doesn't exist",
            'does not exist', 'not registered', 'unknown',
        ))
    return "executable doesn't exist" in text or "executable does not exist" in text


def _is_proxy_required() -> bool:
    """判断当前是否处于“必须代理”模式（M10/M11 共用策略）。

    显式配置了固定代理，或启用了代理管理器且未显式禁用代理时，代理获取失败
    不能再静默降级为直连：裸连会暴露真实 IP、导致目标站封禁且问题难以定位。
    其余场景按“允许直连”处理，仅记录告警后降级。
    """
    try:
        if is_proxy_disabled():
            return False
        if get_crawler_proxy():
            return True
        return is_proxy_manager_enabled()
    except Exception:
        return False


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
    except Exception as ex:
        # M11 修复：不再静默吞掉代理获取异常。必须代理模式 fail-fast；
        # 允许直连模式记录明确告警后降级为直连，便于定位代理链路故障。
        if _is_proxy_required():
            logger.error("获取自动代理失败（必须代理模式，终止启动）: %s", ex)
            raise RuntimeError(f"必须代理模式下获取代理失败: {ex}") from ex
        logger.warning("获取自动代理失败，允许直连模式下降级为直连: %s", ex)
        proxy_url = ""
    proxy = {"server": proxy_url} if proxy_url else None

    try:
        browser = playwright.chromium.launch(
            headless=headless,
            channel="chrome",
            args=launch_args,
            proxy=proxy,
        )
    except Exception as e:
        # C2-7：记录原始错误，且只在确认是 channel 缺失时回退；
        # 其它启动错误（如代理无效、驱动异常）必须抛出，不能静默吞掉。
        logger.warning("以 channel=chrome 启动浏览器失败，原始错误: %s", e)
        if not _is_channel_missing_error(e):
            raise
        logger.warning("判定为 chrome channel 不存在，回退到默认 Chromium 启动")
        browser = playwright.chromium.launch(
            headless=headless,
            args=launch_args,
            proxy=proxy,
        )

    # H8 修复：new_context / apply_stealth 任一步抛异常时，必须先关闭已启动的
    # browser（及可能已创建的 context）再抛出，避免 Playwright 驱动与浏览器
    # 进程随异常累积泄漏。
    context = None
    try:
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
    except Exception as e:
        logger.error("创建浏览器上下文或注入 stealth 失败，清理已启动的浏览器资源: %s", e)
        if context is not None:
            try:
                context.close()
            except Exception as close_ex:
                logger.warning("异常清理浏览器上下文失败: %s", close_ex)
        try:
            browser.close()
        except Exception as close_ex:
            logger.warning("异常清理浏览器实例失败: %s", close_ex)
        raise
