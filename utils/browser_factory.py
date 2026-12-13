import os
import time
import random
import threading
from typing import Optional, Tuple, Dict
from playwright.sync_api import Playwright, Browser, BrowserContext

from config import (
    USER_AGENTS,
    get_effective_proxy_string,
    get_crawler_proxy,
    is_local_mode,
    is_proxy_disabled,
    is_proxy_manager_enabled,
)
from utils.logger import get_logger
from utils.stealth import get_browser_launch_args, apply_stealth

logger = get_logger(__name__)


def _is_proxy_required() -> bool:
    """判断当前是否处于“必须代理”模式（M10 修复，与 browser_manager 策略一致）。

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


class BrowserFactory:
    """统一的浏览器工厂类，负责创建和管理浏览器资源"""
    
    def __init__(self):
        self._thread_local = threading.local()
        self._resources_lock = threading.Lock()
        self._active_resources = []
        # Playwright sync API 的 greenlet 绑定在创建它的线程，close/stop 必须
        # 回到所属线程执行。跨线程发起的清理先投递到所属线程的待执行队列；
        # 所属线程已退出时只能尝试直接关闭，并如实记录失败，不再打印假成功。
        self._pending_cleanups: Dict[int, list] = {}
        self._cleanup_failure_count = 0
        
    @staticmethod
    def _is_context_closed(context) -> bool:
        """可靠判断 BrowserContext 是否已关闭（M10 修复）。

        Playwright 的 ``context.pages`` 是纯属性，context 关闭后返回空列表而非
        抛异常，不能用于探活；底层 ``_impl_obj.is_closed()`` 基于
        ``_closing_or_closed`` 标志，持久化与普通两种模式都可靠。无内部实现
        可探活时按失效处理，触发重建，避免返回无法使用的 context。
        """
        impl = getattr(context, "_impl_obj", None)
        if impl is None:
            return True
        is_closed = getattr(impl, "is_closed", None)
        if callable(is_closed):
            try:
                return bool(is_closed())
            except Exception:
                return True
        # 兜底：底层连接已停止亦视为失效
        connection = getattr(impl, "_connection", None)
        stopped = getattr(connection, "is_stopped", None)
        return bool(stopped()) if callable(stopped) else False

    def create_browser_context(
        self, 
        headless: Optional[bool] = None,
        browser_type: str = "chromium",
        enable_stealth: bool = True,
        use_persistent_context: bool = False,
        no_proxy: bool = False,
        user_agent: Optional[str] = None,
        viewport: Optional[dict] = None,
        locale: str = "zh-CN",
        timezone_id: str = "Asia/Shanghai",
        source: Optional[str] = None,
        ignore_https_errors: bool = True
    ) -> Tuple[Playwright, Browser, BrowserContext]:
        """创建浏览器上下文，支持线程隔离和持久化模式"""
        # 线程本地资源复用必须比较完整参数签名，否则不同 headless/代理/UA/区域等配置
        # 会错误复用上一次创建的浏览器上下文，导致参数静默失效。
        # headless 的解析提前到签名计算处，确保签名与实际启动参数完全一致。
        effective_headless = headless if headless is not None else not is_local_mode()
        viewport_sig = tuple(sorted(viewport.items())) if isinstance(viewport, dict) else viewport
        # 固定代理切换必须使旧 context 失效；代理池轮换仍只按 source 复用，
        # 因此这里只取固定代理快照，不调用可能分配独占代理的 get_effective_proxy_string。
        fixed_proxy_sig = "" if no_proxy else (get_crawler_proxy() or "")
        context_sig = (
            effective_headless,
            browser_type,
            enable_stealth,
            use_persistent_context,
            no_proxy,
            fixed_proxy_sig,
            user_agent,
            viewport_sig,
            locale,
            timezone_id,
            source,
            ignore_https_errors,
        )

        # 检查线程本地资源是否已存在且仍可用（可能已被 destroy_all_resources 关闭）
        if hasattr(self._thread_local, "context"):
            cached_sig = getattr(self._thread_local, "context_sig", None)
            if cached_sig == context_sig:
                try:
                    browser = self._thread_local.browser
                    context = self._thread_local.context
                    # M10 修复：普通模式与持久化模式统一按 context 探活。
                    # 原实现普通模式只查 browser.is_connected()，context 已关闭而
                    # browser 仍连接时会返回失效 context，后续 new_page() 抛异常。
                    # 持久化模式 context.browser 恒为 None，仍需单独返回 None。
                    if not self._is_context_closed(context):
                        if getattr(self._thread_local, "is_persistent", False):
                            return self._thread_local.playwright, None, context
                        if browser is not None and browser.is_connected():
                            return self._thread_local.playwright, browser, context
                except Exception:
                    pass
            try:
                self.destroy_thread_resources()
            except Exception:
                pass

        from playwright.sync_api import sync_playwright
        p = sync_playwright().start()
        
        # 针对 Python 3.11+ 的 Playwright CancelledError 异常静默
        try:
            import asyncio
            loop = asyncio.get_event_loop()
            
            def playwright_exception_handler(loop, context):
                exc = context.get("exception")
                if isinstance(exc, asyncio.CancelledError):
                    # 静默 CancelledError
                    return
                message = context.get("message", "")
                if "Connection.dispatch" in message or "_done_callback" in message:
                    # 静默 Connection 调度回调中的错误
                    return
                # 使用默认异常处理器
                loop.default_exception_handler(context)
                
            loop.set_exception_handler(playwright_exception_handler)
        except Exception as handler_err:
            logger.debug("设置事件循环异常处理器失败: %s", handler_err)
        
        # 确定 headless 模式（签名计算时已解析，避免复用判断与实际启动参数不一致）
        headless = effective_headless
            
        # 获取启动参数
        launch_args = get_browser_launch_args(browser_type=browser_type, headless=headless)
        
        # 配置 User-Agent
        ua = user_agent or random.choice(USER_AGENTS)
        
        # 配置视口
        viewport = viewport or {"width": 1280, "height": 900}
        
        browser: Optional[Browser] = None
        context: Optional[BrowserContext] = None
        profile_dir: Optional[str] = None
        
        try:
            # M10 修复：代理获取移入主 try，确保 fail-fast 抛异常时，已 start()
            # 的 sync_playwright 实例也会被下方 except 统一清理，不引入驱动泄漏。
            playwright_proxy = None
            if not no_proxy:
                try:
                    proxy_url = get_effective_proxy_string(exclusive=True, source=source)
                    if proxy_url:
                        playwright_proxy = {"server": proxy_url}
                except Exception as ex:
                    if _is_proxy_required():
                        logger.error("获取自动代理失败（必须代理模式，终止启动）: %s", ex)
                        raise RuntimeError(f"必须代理模式下获取代理失败: {ex}") from ex
                    logger.warning("获取自动代理失败，允许直连模式下降级为直连: %s", ex)

            if use_persistent_context:
                # 创建持久化上下文
                profile_dir = os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "temp_profiles",
                    f"profile_{threading.get_ident()}_{random.randint(1000, 9999)}_{int(time.time())}"
                )
                os.makedirs(profile_dir, exist_ok=True)
                
                try:
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=profile_dir,
                        headless=headless,
                        channel="chrome",
                        args=launch_args,
                        user_agent=ua,
                        viewport=viewport,
                        bypass_csp=True,
                        ignore_https_errors=ignore_https_errors,
                        proxy=playwright_proxy,
                        locale=locale,
                        timezone_id=timezone_id
                    )
                    browser = context.browser
                    logger.debug("[+] 线程 %s 成功启动真实 Chrome 持久化上下文", threading.get_ident())
                except Exception as e:
                    logger.info("[*] 启动真实 Chrome 失败，回退到内置 Chromium: %s", e)
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=profile_dir,
                        headless=headless,
                        args=launch_args,
                        user_agent=ua,
                        viewport=viewport,
                        bypass_csp=True,
                        ignore_https_errors=ignore_https_errors,
                        proxy=playwright_proxy,
                        locale=locale,
                        timezone_id=timezone_id
                    )
                    browser = context.browser
                    logger.info("[+] 线程 %s 成功启动内置 Chromium 持久化上下文", threading.get_ident())
            else:
                # 创建临时上下文 — 代理仅在 launch() 层设置，new_context() 不再重复传递
                # 避免 Playwright 双层代理可能导致连接冲突或认证失败，优先使用本地已安装的 Chrome
                try:
                    browser = p.chromium.launch(headless=headless, channel="chrome", args=launch_args, proxy=playwright_proxy)
                except Exception:
                    browser = p.chromium.launch(headless=headless, args=launch_args, proxy=playwright_proxy)
                context = browser.new_context(
                    viewport=viewport,
                    locale=locale,
                    timezone_id=timezone_id,
                    user_agent=ua,
                    ignore_https_errors=ignore_https_errors,
                    bypass_csp=True
                )
                logger.debug("[+] 线程 %s 成功启动临时浏览器上下文", threading.get_ident())
                
            # 注入 stealth 伪装
            if enable_stealth:
                apply_stealth(context, browser_type=browser_type)
                logger.debug("[+] 已注入 stealth 伪装脚本")
                
            # 保存线程本地资源
            self._thread_local.playwright = p
            self._thread_local.browser = browser
            self._thread_local.context = context
            self._thread_local.profile_dir = profile_dir
            # 持久化标记：持久模式 True（复用判断走 context 探活），普通模式 False
            self._thread_local.is_persistent = use_persistent_context
            # 缓存创建时参数签名；后续复用前必须逐项比较，不一致则销毁重建
            self._thread_local.context_sig = context_sig
            
            with self._resources_lock:
                # 记录资源所属线程，供跨线程清理时投递回原线程执行
                self._active_resources.append(
                    (p, browser, context, profile_dir, threading.get_ident())
                )
                
            return p, browser, context
            
        except Exception as e:
            logger.error("创建浏览器上下文失败: %s", e)
            # 统一走 _cleanup_resources 清理已创建的资源：内部 _safe_close
            # 对每步关闭操作有异常保护，且负责删除已创建的 profile_dir，
            # 避免清理中断留下残留目录或裸抛二级异常
            self._cleanup_resources(p, browser, context, profile_dir)
            raise

    def _cleanup_resources(self, p, browser, context, profile_dir, owner_thread_id=None):
        """通用资源清理方法。

        Returns:
            bool: True 表示已在资源所属线程执行清理；False 表示已投递回所属线程
                  待执行，或关闭过程中出现失败（未真正完成，不再打印假成功）。
        """
        current_tid = threading.get_ident()
        if owner_thread_id is not None and owner_thread_id != current_tid:
            owner_alive = any(
                t.ident == owner_thread_id for t in threading.enumerate() if t.ident is not None
            )
            if owner_alive:
                with self._resources_lock:
                    self._pending_cleanups.setdefault(owner_thread_id, []).append(
                        (p, browser, context, profile_dir)
                    )
                logger.warning(
                    "[!] 资源属于线程 %s，当前线程 %s 无法跨线程关闭 Playwright；"
                    "已投递回所属线程待执行队列（该线程销毁资源时执行）",
                    owner_thread_id, current_tid,
                )
                return False
            logger.warning(
                "[!] 资源所属线程 %s 已退出，只能尝试跨线程直接关闭（可能失败）",
                owner_thread_id,
            )

        failures = [0]

        def _safe_close(name, action):
            try:
                action()
            except Exception as e:
                err_msg = str(e)
                if "cannot switch to a different thread" in err_msg:
                    # 跨线程关闭不再被 debug 吞掉：提升为 error 并计入失败数，
                    # 避免日志假成功、Chrome/driver 残留却无人知晓。
                    logger.error(
                        "[!] %s失败（跨线程，资源无法在此线程关闭）: %s", name, e
                    )
                else:
                    logger.warning("%s失败: %s", name, e)
                failures[0] += 1

        if context:
            # 在关闭 context 前，先对所有 page 逐一 unroute + close，
            # 避免 Playwright 内部待处理的 _on_route 协程在事件循环关闭后
            # 尝试 asyncio.create_task() 而触发 RuntimeError: no running event loop
            try:
                for page in list(context.pages):
                    try:
                        page.unroute("**/*")
                    except Exception:
                        pass
                    try:
                        page.close()
                    except Exception:
                        pass
            except Exception as e:
                logger.debug("清理 context pages 失败（已忽略）: %s", e)
            _safe_close("关闭浏览器上下文", context.close)

        if browser:
            _safe_close("关闭浏览器实例", browser.close)

        if p:
            _safe_close("停止 Playwright 实例", p.stop)

        if profile_dir and os.path.exists(profile_dir):
            try:
                import shutil
                shutil.rmtree(profile_dir)
            except Exception as e:
                logger.warning("删除临时用户数据目录失败: %s", e)
                failures[0] += 1

        if failures[0]:
            with self._resources_lock:
                self._cleanup_failure_count += failures[0]
                total_failures = self._cleanup_failure_count
            logger.warning(
                "[!] 本次资源清理有 %s 项失败（累计 %s 项），请检查 Chrome/driver 进程是否残留",
                failures[0], total_failures,
            )
        return failures[0] == 0

    def destroy_thread_resources(self):
        """清理当前线程的浏览器资源，并执行其他线程投递到本线程的清理闭包"""
        current_tid = threading.get_ident()
        p = getattr(self._thread_local, "playwright", None)
        browser = getattr(self._thread_local, "browser", None)
        context = getattr(self._thread_local, "context", None)
        profile_dir = getattr(self._thread_local, "profile_dir", None)

        self._cleanup_resources(p, browser, context, profile_dir, owner_thread_id=current_tid)

        # 从活跃资源列表中移除
        with self._resources_lock:
            self._active_resources = [
                item for item in self._active_resources
                if item[0] != p
            ]
            # 取出其他线程投递到本线程的清理闭包，稍后在本线程执行
            pending = self._pending_cleanups.pop(current_tid, [])
            if pending:
                pending_ids = {id(item[0]) for item in pending}
                self._active_resources = [
                    item for item in self._active_resources
                    if id(item[0]) not in pending_ids
                ]

        # Playwright 只能在资源所属线程关闭：投递回本线程的清理在这里真正执行
        for res_p, res_browser, res_context, res_profile in pending:
            self._cleanup_resources(
                res_p, res_browser, res_context, res_profile, owner_thread_id=current_tid
            )
                
        # 清除线程本地属性
        for attr in ["playwright", "browser", "context", "profile_dir", "is_persistent", "context_sig"]:
            if hasattr(self._thread_local, attr):
                delattr(self._thread_local, attr)

        # 清除代理绑定
        try:
            from utils.proxy_manager import get_proxy_manager
            from config import is_proxy_manager_enabled
            if is_proxy_manager_enabled():
                mgr = get_proxy_manager()
                if mgr:
                    tid = threading.get_ident()
                    with mgr._lock:
                        if tid in mgr._thread_proxy_map:
                            del mgr._thread_proxy_map[tid]
        except Exception as e:
            logger.warning("清除线程代理绑定失败: %s", e)

    def destroy_other_threads_resources(self):
        """清理除当前线程外其他所有线程的浏览器资源（跨线程清理投递回所属线程）"""
        current_p = getattr(self._thread_local, "playwright", None)

        with self._resources_lock:
            # 找出其他线程的资源（第 5 项为所属线程 id）
            other_resources = [
                item for item in self._active_resources
                if item[0] != current_p
            ]
            # 保留当前线程的资源
            self._active_resources = [
                item for item in self._active_resources
                if item[0] == current_p
            ]

        for p, browser, context, profile_dir, owner_tid in other_resources:
            self._cleanup_resources(p, browser, context, profile_dir, owner_thread_id=owner_tid)

    def destroy_all_resources(self):
        """清理所有线程的浏览器资源（跨线程清理投递回所属线程）"""
        with self._resources_lock:
            resources = list(self._active_resources)
            self._active_resources.clear()

        for p, browser, context, profile_dir, owner_tid in resources:
            self._cleanup_resources(p, browser, context, profile_dir, owner_thread_id=owner_tid)
            
        # 清除当前线程的线程本地属性
        for attr in ["playwright", "browser", "context", "profile_dir", "is_persistent", "context_sig"]:
            if hasattr(self._thread_local, attr):
                delattr(self._thread_local, attr)
                
        # 清除所有代理绑定
        try:
            from utils.proxy_manager import get_proxy_manager
            from config import is_proxy_manager_enabled
            if is_proxy_manager_enabled():
                mgr = get_proxy_manager()
                if mgr:
                    with mgr._lock:
                        mgr._thread_proxy_map.clear()
        except Exception as e:
            logger.warning("清除所有代理绑定失败: %s", e)

# 创建全局实例
browser_factory = BrowserFactory()
