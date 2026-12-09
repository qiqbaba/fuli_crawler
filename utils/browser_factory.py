import os
import time
import random
import threading
from typing import Optional, Tuple
from playwright.sync_api import Playwright, Browser, BrowserContext

from config import USER_AGENTS, get_effective_proxy_string, is_local_mode
from utils.logger import get_logger
from utils.stealth import get_browser_launch_args, apply_stealth

logger = get_logger(__name__)

class BrowserFactory:
    """统一的浏览器工厂类，负责创建和管理浏览器资源"""
    
    def __init__(self):
        self._thread_local = threading.local()
        self._resources_lock = threading.Lock()
        self._active_resources = []
        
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
        
        # 检查线程本地资源是否已存在且仍可用（可能已被 destroy_all_resources 关闭）
        if hasattr(self._thread_local, "context"):
            try:
                browser = self._thread_local.browser
                context = self._thread_local.context
                # 持久化模式：launch_persistent_context 返回的 context.browser 恒为 None，
                # browser.is_connected() 永远为 False，须按持久化标记单独探活。
                # N3 修复：原实现用 `context.pages` 访问探活，但 Playwright 的 pages
                # 是纯属性（mapping.from_impl_list(self._impl_obj.pages)），context
                # 关闭后返回空列表而不抛异常，恒被误判为有效。内部实现
                # playwright._impl._browser_context.BrowserContext 提供可靠的
                # is_closed()（基于 _closing_or_closed 标志），经 _impl_obj 访问。
                if getattr(self._thread_local, "is_persistent", False):
                    impl = getattr(context, "_impl_obj", None)
                    closed = None
                    if impl is not None:
                        is_closed = getattr(impl, "is_closed", None)
                        if callable(is_closed):
                            closed = bool(is_closed())
                    if closed is None:
                        # 兜底：底层连接已停止亦视为失效
                        connection = getattr(impl, "_connection", None)
                        stopped = getattr(connection, "is_stopped", None)
                        closed = bool(stopped()) if callable(stopped) else False
                    if not closed:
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
        
        # 确定 headless 模式
        if headless is None:
            local_mode = is_local_mode()
            headless = not local_mode
            
        # 获取启动参数
        launch_args = get_browser_launch_args(browser_type=browser_type, headless=headless)
        
        # 配置代理
        playwright_proxy = None
        if not no_proxy:
            try:
                proxy_url = get_effective_proxy_string(exclusive=True, source=source)
                if proxy_url:
                    playwright_proxy = {"server": proxy_url}
            except Exception as ex:
                logger.warning("获取自动代理失败: %s", ex)
        
        # 配置 User-Agent
        ua = user_agent or random.choice(USER_AGENTS)
        
        # 配置视口
        viewport = viewport or {"width": 1280, "height": 900}
        
        browser: Optional[Browser] = None
        context: Optional[BrowserContext] = None
        profile_dir: Optional[str] = None
        
        try:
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
            
            with self._resources_lock:
                self._active_resources.append((p, browser, context, profile_dir))
                
            return p, browser, context
            
        except Exception as e:
            logger.error("创建浏览器上下文失败: %s", e)
            # 统一走 _cleanup_resources 清理已创建的资源：内部 _safe_close
            # 对每步关闭操作有异常保护，且负责删除已创建的 profile_dir，
            # 避免清理中断留下残留目录或裸抛二级异常
            self._cleanup_resources(p, browser, context, profile_dir)
            raise

    def _cleanup_resources(self, p, browser, context, profile_dir):
        """通用资源清理方法"""
        def _safe_close(name, action):
            try:
                action()
            except Exception as e:
                err_msg = str(e)
                if "cannot switch to a different thread" in err_msg:
                    logger.debug("%s静默忽略(跨线程): %s", name, e)
                else:
                    logger.warning("%s失败: %s", name, e)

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

    def destroy_thread_resources(self):
        """清理当前线程的浏览器资源"""
        p = getattr(self._thread_local, "playwright", None)
        browser = getattr(self._thread_local, "browser", None)
        context = getattr(self._thread_local, "context", None)
        profile_dir = getattr(self._thread_local, "profile_dir", None)
        
        self._cleanup_resources(p, browser, context, profile_dir)
        
        # 从活跃资源列表中移除
        with self._resources_lock:
            self._active_resources = [
                item for item in self._active_resources
                if item[0] != p
            ]
                
        # 清除线程本地属性
        for attr in ["playwright", "browser", "context", "profile_dir", "is_persistent"]:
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
        """清理除当前线程外其他所有线程的浏览器资源"""
        current_p = getattr(self._thread_local, "playwright", None)
        
        with self._resources_lock:
            # 找出其他线程的资源
            other_resources = [
                item for item in self._active_resources
                if item[0] != current_p
            ]
            # 保留当前线程的资源
            self._active_resources = [
                item for item in self._active_resources
                if item[0] == current_p
            ]
            
        for p, browser, context, profile_dir in other_resources:
            self._cleanup_resources(p, browser, context, profile_dir)

    def destroy_all_resources(self):
        """清理所有线程的浏览器资源"""
        with self._resources_lock:
            resources = list(self._active_resources)
            self._active_resources.clear()
            
        for p, browser, context, profile_dir in resources:
            self._cleanup_resources(p, browser, context, profile_dir)
            
        # 清除当前线程的线程本地属性
        for attr in ["playwright", "browser", "context", "profile_dir", "is_persistent"]:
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