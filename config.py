import os
import sys
import threading
from typing import Dict, Optional

# ========== 项目根目录（用于解析相对路径，跨平台兼容） ==========
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))

# 尝试加载本地 .env 文件（本地开发时使用，CI 环境中无效但无副作用）
try:
    from dotenv import load_dotenv
    # 显式指向项目根目录：从非项目 cwd 启动（计划任务/服务/CI）时也能读到同一份 .env。
    # override=False 保留真实环境变量与 CI Secrets 的优先级。
    load_dotenv(os.path.join(PROJECT_ROOT, ".env"), override=False)
except ImportError:
    pass

from utils.logger import get_logger
logger = get_logger(__name__)


def _mask_proxy_url(proxy_url: str) -> str:
    """把代理 URL 中的账号密码替换为掩码，避免日志泄露凭据。"""
    try:
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(proxy_url)
        if not parts.hostname:
            return "***"
        host = parts.hostname
        if parts.port:
            host = f"{host}:{parts.port}"
        netloc = f"***:***@{host}" if parts.username else host
        return urlunsplit((parts.scheme, netloc, "", "", ""))
    except Exception:
        return "***"


def _mask_proxy_map(proxies: dict) -> dict:
    """对整个代理字典做脱敏，供日志输出使用。"""
    return {k: _mask_proxy_url(str(v)) for k, v in proxies.items()}


# 代理自愈的幂等状态：避免重复调用时反复包装 urllib.request.getproxies，
# 也避免"先全部失效后再恢复"时 NO_PROXY=* 永久屏蔽所有代理。
_proxy_patch_lock = threading.Lock()
_getproxies_patched = False
_orig_getproxies = None
# H1 修复：必须是 dict（proto -> proxy_url）。原实现用 set 却在 _clean_getproxies 中
# 调用 .items()，一旦安装补丁必然抛 AttributeError；且 set.update(dict) 只存协议名，
# 代理地址被丢弃，屏蔽逻辑完全失效。
_blocked_proxy_values = {}
# H2 修复：首次发现的原始代理快照 + 由自愈机制写入 NO_PROXY 的 host。
# 有了快照，被屏蔽代理恢复后可被重新探测到并从 NO_PROXY 中移除，避免"全失效后永久直连"。
_original_proxies_snapshot = {}
_blocked_proxy_hosts = set()


def _sanitize_dead_proxies():
    """
    自愈机制：检测系统代理与环境变量中的代理是否可用。
    在 Windows 下，当本地代理软件（如 Clash、v2rayN 等）异常关闭但系统代理（注册表 ProxyEnable=1）未关闭时，
    urllib.request.getproxies() 会返回不可用的 127.0.0.1:7890，导致 boto3、httpx、requests 等全部报
    ProxyConnectionError: Failed to connect to proxy URL: "http://127.0.0.1:7890" 或 WinError 10061。
    本函数在启动时快速探测该代理端口，若无法连通则自动屏蔽该失效代理，保证程序可直接直连云端服务（R2、Supabase、DynamoDB）。
    """
    import socket
    import urllib.request
    from urllib.parse import urlparse

    global _getproxies_patched, _orig_getproxies, _blocked_proxy_values
    global _original_proxies_snapshot, _blocked_proxy_hosts

    try:
        # H2 修复：必须从"未被补丁过滤"的源头读取系统代理，否则所有代理首次被屏蔽后，
        # 补丁让 getproxies() 返回空，本函数会提前 return，代理恢复也永远探测不到。
        source_getproxies = _orig_getproxies or urllib.request.getproxies
        discovered = source_getproxies() or {}

        # 首次调用记录原始快照；后续把当前发现的条目并入快照（支持运行时新增代理）。
        # 快照保留被屏蔽代理的原始地址，使其恢复后能被重新探测并解除屏蔽。
        if not _original_proxies_snapshot:
            _original_proxies_snapshot = {
                k: v for k, v in discovered.items() if k != "no" and v
            }
        else:
            for k, v in discovered.items():
                if k != "no" and v:
                    _original_proxies_snapshot[k] = v
        # 快照为空但环境变量中存在代理时也要纳入（覆盖先屏蔽后恢复的场景）。
        proxies = dict(_original_proxies_snapshot)
        if discovered.get("no"):
            proxies["no"] = discovered["no"]
        if not proxies:
            return

        dead_proxies = {}
        malformed_proxies = {}
        live_proxies = {}
        for proto, proxy_url in list(proxies.items()):
            # no_proxy/no 是排除规则而非代理地址，不能拿去做端口探测。
            if proto == 'no' or not proxy_url:
                continue
            test_url = proxy_url if "://" in proxy_url else f"http://{proxy_url}"
            try:
                parsed = urlparse(test_url)
                host = parsed.hostname
                try:
                    port = parsed.port
                except ValueError:
                    # 畸形端口（如 http://127.0.0.1:abc）属于地址格式问题，并非代理失效。
                    # 单独记录并在下方从 getproxies/环境变量中屏蔽，避免仍被真正使用该代理的库读到。
                    logger.debug("代理地址端口畸形，将屏蔽该代理: %s", _mask_proxy_url(proxy_url))
                    malformed_proxies[proto] = proxy_url
                    continue
                port = port or (443 if parsed.scheme == "https" else 80)
                if not host:
                    continue

                # 对所有代理（含远程代理）做短超时 TCP 探测，失效代理不再交给网络库。
                # 本地代理多为代理软件残留端口，用 0.3s 快速识别；远程代理给 1s
                # 避免网络正常抖动时被误判失效。总耗时仍受代理条目数限制。
                timeout = 0.3 if host in ("127.0.0.1", "localhost", "::1") else 1.0
                with socket.create_connection((host, port), timeout=timeout):
                    pass
                # H2 修复：探测连通的代理记为存活，用于下方"解除屏蔽"。
                live_proxies[proto] = proxy_url
            except Exception:
                dead_proxies[proto] = proxy_url

        blocked_proxies = {}
        blocked_proxies.update(malformed_proxies)
        blocked_proxies.update(dead_proxies)

        # H2 修复：用字典同步屏蔽集合。已恢复（本次探测存活）的代理从集合中移除，
        # 使代理软件重启后本进程能立即恢复走代理，而不是永久停留在直连状态。
        with _proxy_patch_lock:
            recovered = {
                k: v for k, v in _blocked_proxy_values.items()
                if k not in live_proxies or live_proxies.get(k) != v
            }
            _blocked_proxy_values.clear()
            _blocked_proxy_values.update(recovered)
            _blocked_proxy_values.update(blocked_proxies)
            was_blocked_all = bool(_getproxies_patched) and not any(
                v in _blocked_proxy_values.values() for v in _original_proxies_snapshot.values()
            )

        # 计算当前被屏蔽代理的 host，供 NO_PROXY 黑名单使用（'no' 条目不是 URL）。
        blocked_hosts = []
        for blocked_proto, blocked_url in blocked_proxies.items():
            if blocked_proto == "no":
                continue
            try:
                parsed_blocked = urlparse(
                    blocked_url if "://" in blocked_url else f"http://{blocked_url}"
                )
            except Exception:
                continue
            host = parsed_blocked.hostname
            if host and host not in blocked_hosts:
                blocked_hosts.append(host)
        # H2：记录"上一轮由自愈加入 NO_PROXY 的 host"，本轮先全部撤销再加入当前失效 host，
        # 这样代理恢复后其 host 一定会被移出 NO_PROXY，而用户手工配置的 NO_PROXY 项不受影响。
        previous_healed_hosts = set(_blocked_proxy_hosts)
        _blocked_proxy_hosts = set(blocked_hosts)

        if blocked_proxies:
            if dead_proxies:
                logger.warning(
                    "检测到系统/环境代理已开启但目标端口未连通 %s，仅屏蔽失效代理",
                    _mask_proxy_map(dead_proxies),
                )
            if malformed_proxies:
                logger.warning(
                    "检测到系统/环境代理地址端口畸形 %s，已从代理发现中屏蔽",
                    _mask_proxy_map(malformed_proxies),
                )

        # H2 修复：不再写全局 NO_PROXY=*。统一改为"清除旧的 * 后，仅把失效 host 追加进 NO_PROXY"。
        # 这样即便全部代理都失效，也只是不走这些失效代理，而不会把直连状态 sticky 下去。
        for var in ("no_proxy", "NO_PROXY"):
            parts = [
                p.strip() for p in os.environ.get(var, "").split(",")
                if p.strip() and p.strip() != "*"
            ]
            # 先移除上一轮由自愈加入、但本轮已恢复的 host，再追加本轮失效 host。
            parts = [p for p in parts if p not in previous_healed_hosts]
            for host in blocked_hosts:
                if host not in parts:
                    parts.append(host)
            if parts:
                os.environ[var] = ",".join(parts)
            else:
                os.environ.pop(var, None)

        # 删除与被屏蔽代理地址完全匹配的环境变量（不再删除已恢复代理的环境变量）。
        for proto, proxy_url in blocked_proxies.items():
            if proto == "no":
                continue
            candidates = (f"{proto}_proxy", f"{proto.upper()}_PROXY", "all_proxy", "ALL_PROXY")
            for var in candidates:
                if os.environ.get(var) == proxy_url:
                    os.environ.pop(var, None)

        # 全部代理已恢复时，主动清除残留的 NO_PROXY=*，保证直连屏蔽不会 sticky。
        if was_blocked_all and not blocked_proxies:
            for var in ("no_proxy", "NO_PROXY"):
                parts = [p.strip() for p in os.environ.get(var, "").split(",") if p.strip() and p.strip() != "*"]
                if parts:
                    os.environ[var] = ",".join(parts)
                else:
                    os.environ.pop(var, None)
            logger.info("检测到代理已恢复，已清除代理自愈屏蔽状态")

        # 幂等补丁：保存原始 getproxies，只包装一次，避免多次调用形成嵌套链。
        # blocked 是 dict（proto -> url），按「值」过滤失效代理地址，大小写不敏感。
        with _proxy_patch_lock:
            if not _getproxies_patched:
                if _orig_getproxies is None:
                    _orig_getproxies = urllib.request.getproxies

                def _clean_getproxies():
                    curr = _orig_getproxies()
                    blocked_values = {v.lower() for v in _blocked_proxy_values.values()}
                    return {
                        k: v for k, v in curr.items()
                        if v.lower() not in blocked_values
                    }

                urllib.request.getproxies = _clean_getproxies
                _getproxies_patched = True
    except Exception as e:
        logger.warning("检测代理健康状态失败: %s", e)


_sanitize_dead_proxies()
sanitize_dead_proxies = _sanitize_dead_proxies

# ========== 运行模式配置 ==========
_force_mode = None  # 可选值为 'local' 或 'cloud'
_force_mode_lock = threading.Lock()
# H13：PDF 根目录改为惰性求值，缓存由 get_pdf_base_dir() 维护；
# set_run_mode() 改变模式时清空缓存，使后续导入重新按新模式计算。
_pdf_base_dir_cache = None
_pdf_base_dir_lock = threading.Lock()

def set_run_mode(mode):
    """设置运行模式（通常由 main.py 命令行参数指定）"""
    global _force_mode, _pdf_base_dir_cache
    changed = False
    with _force_mode_lock:
        if mode in ('local', 'cloud'):
            changed = (_force_mode != mode)
            _force_mode = mode
    # H13：在 _force_mode_lock 外清缓存，避免与 get_pdf_base_dir() 的
    # pdf_lock -> force_lock 顺序形成死锁。
    if changed:
        with _pdf_base_dir_lock:
            _pdf_base_dir_cache = None

def is_local_mode():
    """判断当前是否为本地模式"""
    with _force_mode_lock:
        if _force_mode == 'local':
            return True
        if _force_mode == 'cloud':
            return False
    # 默认 auto 模式：如果未检测到 GitHub Actions 环境，则判定为本地模式
    return os.environ.get("GITHUB_ACTIONS") != "true"


# ========== 数据库配置 ==========
# 优先读取环境变量（云端运行）；若无则使用本地 SQLite 路径（本地开发）
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

# 本地 SQLite 回退路径（优先检查历史 seju 目录，最后回退到项目根目录主库，跨平台兼容）
_LOCAL_DB_PATHS = [
    os.path.join(PROJECT_ROOT, "..", "seju", "all_data.db"),
    os.path.join(PROJECT_ROOT, "..", "..", "seju", "all_data.db"),
    os.path.join(PROJECT_ROOT, "all_data.db"),
]
DB_PATHS = _LOCAL_DB_PATHS


def get_db_path():
    """获取有效的本地 SQLite 数据库路径（仅在未配置 Supabase 时使用）"""
    for path in _LOCAL_DB_PATHS:
        if os.path.exists(path):
            return path
    return os.path.join(PROJECT_ROOT, "all_data.db")

def use_supabase():
    """判断是否使用 Supabase（通过环境变量是否配置来决定）"""
    if is_local_mode():
        return False
    return bool(SUPABASE_URL and SUPABASE_KEY)

# ========== Cloudflare R2 配置 ==========
R2_ACCOUNT_ID      = os.environ.get("R2_ACCOUNT_ID", "")
R2_ACCESS_KEY_ID   = os.environ.get("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET_NAME     = os.environ.get("R2_BUCKET_NAME", "")
R2_ENDPOINT_URL    = os.environ.get("R2_ENDPOINT_URL", "")
if not R2_ENDPOINT_URL and R2_ACCOUNT_ID:
    R2_ENDPOINT_URL = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"

def use_r2():
    """判断是否使用 Cloudflare R2 存储 PDF"""
    if is_local_mode():
        return False
    return bool(R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY and R2_BUCKET_NAME and R2_ENDPOINT_URL)

# PDF 本地存储目录
# Windows 本地默认统一存放到 E:\hide\fuli_pdf；其它平台或 E 盘不可用时回退到项目内 pdf/
DEFAULT_PDF_BASE_DIR = (
    r"E:\hide\fuli_pdf"
    if sys.platform.startswith("win") and os.path.isdir("E:\\")
    else os.path.join(PROJECT_ROOT, "pdf")
)

def _get_default_pdf_base_dir():
    pdf_dir = os.environ.get("PDF_BASE_DIR")
    if pdf_dir:
        # 必须确认是「目录」而非同名普通文件；存在但为文件时尝试清理障碍不现实，直接回退。
        if os.path.isdir(pdf_dir):
            return pdf_dir
        if os.path.exists(pdf_dir):
            logger.warning("PDF_BASE_DIR 指向的不是目录: %s，回退到默认路径", pdf_dir)
        else:
            try:
                os.makedirs(pdf_dir, exist_ok=True)
                logger.info("已创建 PDF 输出目录: %s", pdf_dir)
                return pdf_dir
            except Exception as e:
                logger.warning("PDF_BASE_DIR 环境变量指向的目录不可用 (%s)，回退到默认路径: %s", e, DEFAULT_PDF_BASE_DIR)
    # 云端模式禁止选用项目外的 seju/ 本地备选目录，避免 PDF 写入非预期位置；
    # 仅本地模式保留这些历史兼容路径。
    _LOCAL_PDF_PATHS = [DEFAULT_PDF_BASE_DIR]
    if is_local_mode():
        _LOCAL_PDF_PATHS += [
            os.path.join(PROJECT_ROOT, "..", "seju", "pdf"),
            os.path.join(PROJECT_ROOT, "..", "..", "seju", "pdf"),
        ]
    for path in _LOCAL_PDF_PATHS:
        if os.path.isdir(path):
            return path
    # 默认 fallback 到统一的 PDF 目录，确保目录存在
    default_path = DEFAULT_PDF_BASE_DIR
    try:
        os.makedirs(default_path, exist_ok=True)
        return default_path
    except OSError as e:
        # 目录不可写/被占用等场景：模块导入期不能直接崩溃，回退到项目内 pdf/
        logger.warning("默认 PDF 目录 %s 不可用 (%s)，回退到项目内 pdf/", default_path, e)
        fallback = os.path.join(PROJECT_ROOT, "pdf")
        os.makedirs(fallback, exist_ok=True)
        return fallback

# H13：删除导入期常量赋值，改为惰性 getter + 模块级 __getattr__，
# 保证 set_run_mode() 之后首次访问才按当前模式计算 PDF 根目录。
def get_pdf_base_dir():
    """获取 PDF 本地根目录（惰性求值并缓存）。

    set_run_mode() 改变运行模式时会清空缓存，下一次调用按新模式重新计算；
    旧代码 from config import PDF_BASE_DIR 由模块级 __getattr__ 兼容。
    """
    global _pdf_base_dir_cache
    if _pdf_base_dir_cache is not None:
        return _pdf_base_dir_cache
    with _pdf_base_dir_lock:
        if _pdf_base_dir_cache is None:
            _pdf_base_dir_cache = _get_default_pdf_base_dir()
    return _pdf_base_dir_cache


def __getattr__(name):
    """PEP 562 模块级属性拦截：兼容旧代码 from config import PDF_BASE_DIR。

    模块 __dict__ 中不保留 PDF_BASE_DIR，因此每次 from config import 都会
    触发本函数，返回当前运行模式下缓存的 PDF 根目录。
    """
    if name == "PDF_BASE_DIR":
        return get_pdf_base_dir()
    raise AttributeError(f"模块 {__name__!r} 没有属性 {name!r}")

# ========== AWS 配置（DynamoDB 等） ==========
AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID", "")
AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "")
AWS_REGION = os.environ.get("AWS_REGION", "ap-northeast-1")

# ========== 反爬 User-Agent 列表 ==========
USER_AGENTS = [
    # Chrome 120 (与爬虫 impersonate="chrome120" 版本对齐，减少指纹不一致风险)
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    # Chrome (Windows)
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    # Chrome (Mac)
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
    # Chrome (Linux)
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    # Firefox (Windows)
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:138.0) Gecko/20100101 Firefox/138.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:136.0) Gecko/20100101 Firefox/136.0",
    # Firefox (Mac)
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:138.0) Gecko/20100101 Firefox/138.0",
    # Firefox (Linux)
    "Mozilla/5.0 (X11; Linux x86_64; rv:137.0) Gecko/20100101 Firefox/137.0",
    # Edge (Windows)
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36 Edg/136.0.0.0",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0",
    # Safari (Mac)
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3 Safari/605.1.15",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15",
]

# ========== 爬虫全局代理 ==========
# 可在 GitHub Secrets 或本地环境变量中配置，格式如 http://user:pass@host:port 或 http://host:port
CRAWLER_PROXY = os.environ.get("CRAWLER_PROXY", "")

# ========== 代理IP管理器配置 ==========
# 是否启用自动代理管理（从免费代理源获取并轮换代理）
ENABLE_PROXY_MANAGER = os.environ.get("ENABLE_PROXY_MANAGER", "false").lower() == "true"
def _env_int(name: str, default: int, minimum: int = None) -> int:
    """安全解析整型环境变量，非法值回退默认值；minimum 非空时按该下界钳制。"""
    try:
        value = int(str(os.environ.get(name, default)).strip())
    except (TypeError, ValueError):
        return default
    if minimum is not None and value < minimum:
        return minimum
    return value


# 代理缓存有效期（秒），默认12小时（43200秒）；至少 1 秒避免缓存立即失效
PROXY_CACHE_TTL = _env_int("PROXY_CACHE_TTL", 43200, minimum=1)
# 代理验证超时时间（秒）；必须 > 0，否则网络库参数异常
PROXY_VERIFY_TIMEOUT = _env_int("PROXY_VERIFY_TIMEOUT", 10, minimum=1)
# 代理验证时是否校验 SSL 证书（默认 True，关闭存在 MITM 风险）
PROXY_VERIFY_SSL = os.environ.get("PROXY_VERIFY_SSL", "true").lower() == "true"
# 代理验证并发线程数（每次调用实时读取环境变量，支持运行期修改即时生效）
def get_proxy_verify_workers():
    """
    获取代理验证并发数（环境变量 PROXY_VERIFY_WORKERS 优先，否则计算硬件适配值）。
    环境变量值限制在 [1, 300]：0/负数抬升为 1，超大值压缩为 300；
    非法值回退 _compute_auto_workers()。
    """
    env_val = os.environ.get("PROXY_VERIFY_WORKERS")
    if env_val:
        try:
            return max(1, min(int(env_val), 300))
        except ValueError:
            pass
    return _compute_auto_workers()


def _compute_auto_workers(base_multiplier=30, max_limit=300, min_limit=50):
    try:
        # 在 Linux 环境（如 GitHub Actions 容器）且非低内存情况下，提高并发基数充分压榨性能
        if not sys.platform.startswith("win"):
            base_multiplier = 100

        # 1. 获取 CPU 核心数
        cpu_count = os.cpu_count() or 1
        workers = cpu_count * base_multiplier
        
        # 2. 根据内存调整（尝试使用 psutil，若未安装则自动跳过）
        try:
            import psutil
            mem = psutil.virtual_memory()
            total_gb = mem.total / (1024 ** 3)
            
            # 针对低配机器（例如 1G 内存的轻量云服务器）强行限制并发，防止 OOM
            if total_gb < 1.5:
                workers = min(workers, 50)
            elif total_gb < 3.5:
                workers = min(workers, 120)
        except ImportError:
            # 未安装 psutil 时，如果 CPU 核心数极少（例如 1 核），给一个温和的并发值
            if cpu_count == 1:
                workers = min(workers, 60)
                
        # 3. 针对操作系统的限制做保护
        # Windows 的 IOCP/Select 在高并发下较容易达到网络句柄瓶颈，在此限制最高并发
        if sys.platform.startswith("win"):
            max_limit = min(max_limit, 200)
            
    except Exception:
        # 任何异常情况下回退到安全的默认并发数
        workers = 80
        
    # 限制在安全区间内 [min_limit, max_limit]
    return max(min_limit, min(workers, max_limit))


def get_proxy_verify_post_start_workers() -> int:
    """获取达到启动阈值后，后台持续验证保留的温和并发数（默认 40，防止抢占爬虫资源）"""
    env_val = os.environ.get("PROXY_VERIFY_POST_START_WORKERS")
    if env_val:
        try:
            return max(10, min(int(env_val), 100))
        except ValueError:
            pass
    return 40


# ========== 运行时代理覆盖（由 main.py 命令行参数设置） ==========
_runtime_proxy_override = None
_runtime_disable_proxy = False
_runtime_enable_proxy_manager = None
_runtime_config_lock = threading.RLock()


def set_runtime_proxy(proxy_url=None, disable_proxy=False, enable_proxy_manager=None, reset=False):
    """设置运行时代理参数（通常由 main.py 命令行参数指定）。

    reset=True 时恢复全部默认值，使同一进程内先禁用后再设置代理能够生效，
    消除 disable_proxy 的单向 sticky 行为。
    """
    global _runtime_proxy_override, _runtime_disable_proxy, _runtime_enable_proxy_manager
    with _runtime_config_lock:
        if reset:
            _runtime_proxy_override = None
            _runtime_disable_proxy = False
            _runtime_enable_proxy_manager = None
            return
        # 仅非空代理地址才覆盖环境变量配置
        if proxy_url:
            _runtime_proxy_override = proxy_url
        # L1：disable_proxy 按显式值覆盖，False 也要清除先前 sticky 的 True。
        _runtime_disable_proxy = bool(disable_proxy)
        if enable_proxy_manager is not None:
            _runtime_enable_proxy_manager = enable_proxy_manager


def get_crawler_proxy():
    """获取当前生效的固定代理地址（支持运行时覆盖）"""
    with _runtime_config_lock:
        if _runtime_disable_proxy:
            return ""
        if _runtime_proxy_override is not None:
            return _runtime_proxy_override
    return CRAWLER_PROXY


def is_proxy_manager_enabled():
    """判断代理管理器是否启用（支持运行时覆盖）"""
    with _runtime_config_lock:
        if _runtime_disable_proxy:
            return False
        if _runtime_enable_proxy_manager is not None:
            return _runtime_enable_proxy_manager
    return ENABLE_PROXY_MANAGER


def is_proxy_disabled():
    """是否显式禁用了代理（M22：供 proxy_manager 统一启用判定使用）"""
    with _runtime_config_lock:
        return _runtime_disable_proxy


def get_effective_proxy(exclusive: bool = False, source: Optional[str] = None) -> Optional[Dict[str, str]]:
    """
    统一代理获取入口：固定代理 > 代理池 > 无代理
    
    Args:
        exclusive: 是否为 Playwright 等长连接客户端获取独占代理
        source: 针对的爬虫源名称
    Returns:
        {"http": "...", "https": "..."} 或 None
    """
    fixed = get_crawler_proxy()
    if fixed:
        return {"http": fixed, "https": fixed}
    # M22：启用判定统一走 proxy_manager.should_enable_proxy_manager()，
    # 与 get_proxy_string/get_proxy_manager 一致（含本地模式）；
    # 函数内惰性导入避免 config <-> proxy_manager 循环导入。
    from utils.proxy_manager import should_enable_proxy_manager
    if should_enable_proxy_manager():
        from utils.proxy_manager import get_proxy_dict
        return get_proxy_dict(exclusive=exclusive, source=source)
    return None


def get_effective_proxy_string(exclusive: bool = True, source: Optional[str] = None) -> str:
    """
    统一代理字符串获取入口：固定代理 > 代理池 > 直连
    
    Args:
        exclusive: 是否为 Playwright 等长连接客户端获取独占代理
        source: 针对的爬虫源名称
    Returns:
        代理 URL 字符串，或空字符串（直连）
    """
    fixed = get_crawler_proxy()
    if fixed:
        return fixed
    # M22：与 get_effective_proxy 一致，统一走 should_enable_proxy_manager()。
    from utils.proxy_manager import should_enable_proxy_manager
    if should_enable_proxy_manager():
        from utils.proxy_manager import get_proxy_string
        return get_proxy_string(exclusive=exclusive, source=source)
    return ""


# ========== 反检测 / Stealth 配置 ==========
# 是否启用高级 stealth 注入（推荐 True）
ENABLE_STEALTH = os.environ.get("ENABLE_STEALTH", "true").lower() == "true"

# 浏览器类型固定为 chromium，Workflow 只安装了 Chromium
# 本地开发时是否使用 headful（有头）模式
# headful 模式不会被大多数反爬系统标记为自动化浏览器
HEADFUL_LOCAL = os.environ.get("HEADFUL_LOCAL", "true").lower() == "true"

# 云端运行时是否也使用 headful 模式（默认 false，因为无图形界面）
HEADFUL_CLOUD = os.environ.get("HEADFUL_CLOUD", "false").lower() == "true"

# ========== 运行时 Stealth 覆盖（由 main.py 命令行参数指定） ==========
_runtime_disable_stealth = False
_runtime_force_headless = False


def set_runtime_stealth(disable_stealth=False, force_headless=False):
    """设置运行时反检测参数（通常由 main.py 命令行参数指定）"""
    global _runtime_disable_stealth, _runtime_force_headless
    _runtime_disable_stealth = disable_stealth
    _runtime_force_headless = force_headless


def is_stealth_enabled():
    """判断 stealth 是否启用（支持运行时覆盖）"""
    if _runtime_disable_stealth:
        return False
    return ENABLE_STEALTH


def is_headless_forced():
    """判断是否强制 headless 模式（支持运行时覆盖）"""
    return _runtime_force_headless
