"""
代理IP管理模块（兼容门面）
向后兼容原 ProxyManager 的各种全局方法和常量
"""
import threading
from typing import Optional, Dict
from utils.logger import get_logger

logger = get_logger(__name__)

# 导入拆分后的组件以实现向后兼容
from utils.proxy_pool import ProxyPool

# ========== 全局代理管理器实例 ==========
_proxy_manager: Optional[ProxyPool] = None
_proxy_manager_lock = threading.Lock()


def should_enable_proxy_manager() -> bool:
    """统一判断代理管理器是否启用（M22：config 与 proxy_manager 共用此入口）。

    本地模式（is_local_mode）或显式启用（is_proxy_manager_enabled）任一为真即启用；
    显式禁用（disable_proxy）优先级最高，任何模式下都不启用代理池。
    get_proxy_string / config.get_effective_proxy* 都必须走此函数，避免判定分叉。
    """
    from config import is_local_mode, is_proxy_manager_enabled, is_proxy_disabled
    if is_proxy_disabled():
        return False
    return is_local_mode() or is_proxy_manager_enabled()


def get_proxy_manager() -> Optional[ProxyPool]:
    """获取全局代理管理器实例"""
    global _proxy_manager
    from config import PROXY_CACHE_TTL
    with _proxy_manager_lock:
        if _proxy_manager is None:
            if should_enable_proxy_manager():
                _proxy_manager = ProxyPool(cache_ttl=PROXY_CACHE_TTL)
            else:
                return None
        return _proxy_manager


def init_proxy_manager(
    force_fetch: bool = False,
    force_verify: bool = False,
    target_count: int = 1000,
    start_threshold: Optional[int] = None,
    post_start_workers: Optional[int] = None,
    source: Optional[str] = None
) -> Optional[ProxyPool]:
    """
    初始化并预加载代理管理器
    
    Args:
        force_fetch: 是否强制获取新代理
        force_verify: 是否强制验证代理
        target_count: 目标可用代理数量 (默认 1000)
        start_threshold: 达到此数量后主线程提前返回，后台继续验证
        post_start_workers: 达到启动阈值后后台保留的并发协程数（用于降速让路）
        source: 针对的爬虫源名称
        
    Returns:
        ProxyPool 实例或 None
    """
    manager = get_proxy_manager()
    if manager is None:
        return None
    
    if force_fetch or len(manager._proxies) < 500:
        manager.fetch_proxies(force=force_fetch)
    
    if force_verify or not manager._working_proxies or (start_threshold and len(manager._working_proxies) < start_threshold):
        manager.verify_proxies(
            force=force_verify,
            target_count=target_count,
            start_threshold=start_threshold,
            post_start_workers=post_start_workers,
            source=source
        )
    
    return manager


def get_proxy_string(exclusive: bool = True, source: Optional[str] = None) -> str:
    """
    获取当前代理字符串，遵循 config 的运行时参数覆盖及禁用设置
    
    Args:
        exclusive: 是否使用线程独占模式。默认为 True（给 Playwright 等长效客户端使用）
        source: 针对的爬虫源名称
    """
    from config import get_crawler_proxy
    
    # 1. 优先使用命令行或环境变量中配置的固定代理
    fixed_proxy = get_crawler_proxy()
    if fixed_proxy:
        return fixed_proxy
        
    # 2. 如果没有指定固定代理且启用了代理IP管理器，使用管理器拿代理
    #    C2-4：与 get_proxy_manager 共用统一判定，本地模式不再失效。
    if should_enable_proxy_manager():
        manager = get_proxy_manager()
        if manager:
            if exclusive:
                return manager.get_thread_exclusive_proxy(source=source) or ""
            else:
                return manager.get_random_pool_proxy(source=source) or ""
            
    return ""


def get_proxy_dict(exclusive: bool = False, source: Optional[str] = None) -> Optional[Dict[str, str]]:
    """
    获取代理字典（用于 requests/curl_cffi 库）
    默认使用非线程独占模式，每次请求使用高频随机轮换的代理IP
    
    Args:
        exclusive: 是否使用线程独占模式。默认为 False（requests 默认不独占）
        source: 针对的爬虫源名称
    Returns:
        {"http": "...", "https": "..."} 或 None
    """
    proxy_url = get_proxy_string(exclusive=exclusive, source=source)
    if proxy_url:
        return {"http": proxy_url, "https": proxy_url}
    return None


def report_failure(proxy_url: str, source: Optional[str] = None):
    """全局代理失败汇报门面"""
    manager = get_proxy_manager()
    if manager:
        manager.report_failure(proxy_url, source=source)


def report_success(proxy_url: str, source: Optional[str] = None):
    """全局代理成功汇报门面"""
    manager = get_proxy_manager()
    if manager:
        manager.report_success(proxy_url, source=source)


if __name__ == "__main__":
    # 测试代理管理器
    logger.info("=" * 60)
    logger.info("代理IP管理器（兼容测试层）测试")
    logger.info("=" * 60)
    
    manager = ProxyPool()
    
    # 获取代理
    count = manager.fetch_proxies(force=True)
    logger.info("获取到 %s 个代理", count)
    
    # 验证代理
    if count > 0:
        working = manager.verify_proxies(force=True, max_workers=100, target_count=5)
        logger.info("可用代理: %s 个", working)
        
        # 显示统计
        stats = manager.get_stats()
        logger.info("统计信息: %s", stats)
        
        # 获取随机代理
        proxy = manager.get_random_proxy()
        logger.info("随机代理: %s", proxy)
    else:
        logger.warning("未获取到代理，请检查网络连接")
