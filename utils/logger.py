"""
统一的日志系统模块。

替代原来散落在各文件中的 print() 调用，提供一致的日志格式和级别控制。

用法:
    from utils.logger import get_logger
    logger = get_logger(__name__)
    logger.info("消息")    # 替代 print("[+] ...") 或 print("[*] ...")
    logger.warning("消息") # 替代 print("[!] ...")
    logger.error("消息")   # 替代 print("[-] ...")

    带 source_name 的爬虫实例日志:
    from utils.logger import get_source_logger
    log = get_source_logger(__name__, "madou")
    log.info("消息")       # 输出: [INFO] [madou] 消息
"""

import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler
from typing import Optional


# 根 logger 名称
_ROOT_LOGGER_NAME = "fuli_crawler"
# M1 修复：多线程同时首次调用 get_logger 时保护 handler 初始化，
# 避免竞态下重复 addHandler 导致日志双份输出。
_SETUP_LOCK = threading.Lock()

# 日志格式：保留原始 print 风格的前缀符号，便于阅读
_FORMAT = "[%(levelname)s] %(name)s: %(message)s"

# 控制台 handler（输出到 stderr，避免干扰 stdout 管道输出）
_console_handler: logging.Handler = None
# 文件 handler（可选）：后台/容器运行时 print 不可见，日志必须落盘
_file_handler: logging.Handler = None

# 日志文件配置：默认落在项目根 logs/fuli_crawler.log；可用 FULI_LOG_FILE 环境变量
# 或 setup_logging(log_file=...) 覆盖；设为 "0"/"none"/"off"/空 可显式关闭文件日志。
_LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
_DEFAULT_LOG_FILE = os.path.join(_LOG_DIR, "fuli_crawler.log")
_FILE_LOG_ENV = "FULI_LOG_FILE"
_LOG_FILE_OVERRIDE: Optional[str] = None


def _resolve_log_file() -> str:
    """解析最终日志文件路径；返回空串表示关闭文件日志。"""
    path = (
        _LOG_FILE_OVERRIDE
        if _LOG_FILE_OVERRIDE is not None
        else os.environ.get(_FILE_LOG_ENV, _DEFAULT_LOG_FILE)
    )
    if path is None:
        return ""
    path = str(path).strip()
    return "" if path.lower() in ("", "0", "none", "off", "false") else path


def _detach_file_handlers(keep_path: str = "") -> None:
    """从根 logger 移除并关闭旧文件 handler，避免切换 log_file 后双写与句柄泄漏。"""
    root_logger = logging.getLogger(_ROOT_LOGGER_NAME)
    for handler in list(root_logger.handlers):
        handler_path = getattr(handler, "_fuli_log_path", None)
        if handler_path and handler_path != keep_path:
            root_logger.removeHandler(handler)
            handler.close()


def _get_file_handler() -> Optional[logging.Handler]:
    """获取或创建全局 RotatingFileHandler；不可用时返回 None 不影响控制台日志。"""
    global _file_handler
    path = _resolve_log_file()
    if not path:
        return None
    # 切换日志路径前先清理旧文件 handler；保留当前路径的 handler 供复用。
    _detach_file_handlers(path)
    if _file_handler is not None and getattr(_file_handler, "_fuli_log_path", None) == path:
        return _file_handler
    if _file_handler is not None:
        _file_handler.close()
        _file_handler = None
    try:
        log_dir = os.path.dirname(path)
        if log_dir:
            os.makedirs(log_dir, exist_ok=True)
        handler = RotatingFileHandler(
            path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter(_FORMAT))
        handler._fuli_log_path = path
        _file_handler = handler
        return handler
    except Exception as e:
        # 只读文件系统等场景无法落盘，退化为仅控制台输出
        _detach_file_handlers("")
        sys.stderr.write("[WARN] 无法初始化文件日志(%s): %s\n" % (path, e))
        return None


def _ensure_root_configured(level: Optional[str] = None) -> None:
    """在 _SETUP_LOCK 内确保根 logger 的级别与 console/file handler 完整。"""
    root_logger = logging.getLogger(_ROOT_LOGGER_NAME)
    with _SETUP_LOCK:
        if level is not None:
            root_logger.setLevel(getattr(logging, level.upper(), logging.INFO))
        elif not root_logger.handlers:
            root_logger.setLevel(logging.INFO)
        if not any(getattr(h, "_fuli_console", False) for h in root_logger.handlers):
            root_logger.addHandler(_get_console_handler())
        fh = _get_file_handler()
        if fh is None:
            # log_file 被关闭时同样清理旧文件 handler，避免继续双写旧日志。
            _detach_file_handlers("")
        elif not any(
            getattr(h, "_fuli_log_path", None) == getattr(fh, "_fuli_log_path", None)
            for h in root_logger.handlers
        ):
            root_logger.addHandler(fh)
        # 阻止日志传播到根 logger，避免重复输出
        root_logger.propagate = False


def _get_console_handler() -> logging.Handler:
    """获取或创建全局控制台 handler"""
    global _console_handler
    if _console_handler is not None:
        return _console_handler

    # 确保 Windows 控制台支持 utf-8 输出
    if sys.platform.startswith('win'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
            sys.stderr.reconfigure(encoding='utf-8')
        except AttributeError:
            pass

    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(logging.DEBUG)
    formatter = logging.Formatter(_FORMAT)
    handler.setFormatter(formatter)
    handler._fuli_console = True
    _console_handler = handler
    return handler


def setup_logging(level: str = "INFO", log_file: Optional[str] = None) -> None:
    """
    初始化根日志配置。通常在程序入口处调用一次即可。

    Args:
        level: 日志级别，可选 DEBUG / INFO / WARNING / ERROR (默认: INFO)
        log_file: 可选日志文件路径；None 时读取 FULI_LOG_FILE 环境变量，
            两者都没有则使用默认 logs/fuli_crawler.log；传 "0"/"none" 关闭文件日志。
    """
    global _LOG_FILE_OVERRIDE
    _LOG_FILE_OVERRIDE = log_file
    _ensure_root_configured(level)


def get_logger(name: str) -> logging.Logger:
    """
    获取指定名称的 logger 实例。

    用法:
        logger = get_logger(__name__)  # 输出: [INFO] crawlers.base_crawler: 消息

    Args:
        name: logger 名称，通常传入 __name__

    Returns:
        logging.Logger 实例
    """
    # 确保根 logger 已配置（如果还未显式调用 setup_logging）。
    # 统一经由 _ensure_root_configured 补齐 console + 可选 file handler，
    # level/handler 初始化共用 _SETUP_LOCK，避免并发重复 addHandler。
    _ensure_root_configured()

    # 如果 name 以 __main__ 开头，简化显示
    if name == "__main__":
        return logging.getLogger(_ROOT_LOGGER_NAME)

    # 返回子 logger: fuli_crawler.<name>
    return logging.getLogger(f"{_ROOT_LOGGER_NAME}.{name}")


class SourceLoggerAdapter(logging.LoggerAdapter):
    """
    为日志消息添加 [source_name] 前缀的适配器，用于区分不同爬虫实例的日志输出。

    用法:
        from utils.logger import SourceLoggerAdapter, get_logger
        logger = get_logger(__name__)
        log = SourceLoggerAdapter(logger, {"source_name": "madou"})
        log.info("消息")  # 输出: [INFO] crawlers.base_crawler [madou]: 消息
    """

    def process(self, msg, kwargs):
        source_name = self.extra.get("source_name", "")
        return f"[{source_name}] {msg}", kwargs


def get_source_logger(name: str, source_name: str) -> SourceLoggerAdapter:
    """
    获取带 source_name 标识的日志适配器，用于爬虫实例区分日志来源。

    用法:
        log = get_source_logger(__name__, "madou")
        log.info("消息")  # 输出: [INFO] crawlers.base_crawler [madou]: 消息

    Args:
        name: logger 名称，通常传入 __name__
        source_name: 爬虫标识名称，如 "madou"、"datang" 等

    Returns:
        SourceLoggerAdapter 实例
    """
    logger = get_logger(name)
    return SourceLoggerAdapter(logger, {"source_name": source_name})


# 入口兜底：模块被 import 时即完成初始化，保证后台/容器（无 stderr 管道）运行
# 也能落盘；程序入口仍可显式调用 setup_logging(level=..., log_file=...) 覆盖级别
# 与日志文件路径，且不会重复添加 handler。
setup_logging()
