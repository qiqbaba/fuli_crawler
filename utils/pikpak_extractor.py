import os
import time
import warnings
import requests
import urllib3
from urllib.parse import urlparse, parse_qs, urlencode
from utils.logger import get_logger

logger = get_logger(__name__)

# C2-12：重定向目标主机白名单，仅允许 KeepShare / PikPak 官方域名及其子域
_PIKPAK_REDIRECT_HOSTS = ('pikpak.com', 'mypikpak.com')
_ALLOWED_REDIRECT_HOSTS = ('keepshare.org',) + _PIKPAK_REDIRECT_HOSTS

# 轮询 API 的失败态：旧代码只认 ERROR，其它失败态会一路空转到超时
_FAILURE_STATES = {
    'ERROR', 'FAIL', 'FAILED', 'FAILURE', 'CANCEL', 'CANCELLED', 'CANCELED',
    'TIMEOUT', 'EXPIRED', 'INVALID', 'ABORTED', 'DELETED', 'REMOVED',
}


def _host_matches(url, domain) -> bool:
    """精确校验 URL 主机名是否为指定域名或其子域"""
    try:
        host = (urlparse(url).hostname or '').lower().rstrip('.')
    except Exception:
        return False
    domain = domain.lower().rstrip('.')
    return bool(host) and (host == domain or host.endswith('.' + domain))


def _host_allowed(url) -> bool:
    """校验 URL 的主机名是否在官方域名白名单内（含子域）"""
    return any(_host_matches(url, domain) for domain in _ALLOWED_REDIRECT_HOSTS)


def _get_with_scoped_ssl_warning(url, **kwargs):
    """仅在显式关闭 TLS 校验时局部抑制证书告警，不影响同进程其它模块"""
    if kwargs.get("verify", True) is False:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", urllib3.exceptions.InsecureRequestWarning)
            return requests.get(url, **kwargs)
    return requests.get(url, **kwargs)


def get_pikpak_link(keepshare_url, timeout=30, poll_interval=2, quiet=False, verify_ssl=None):
    """
    直接获取 keepshare.org 链接对应的 pikpak 分享链接，免去浏览器等待时间。
    
    参数:
        keepshare_url: 原始 keepshare 链接，例如 https://keepshare.org/7f70llj0/magnet%3A%3F...
        timeout: 针对未转存完成资源的轮询超时时间(秒)
        poll_interval: 轮询间隔(秒)，用作指数退避的基数(base)
        quiet: 是否静音模式，不输出明细日志
        verify_ssl: 是否校验 TLS 证书。默认 True；异常环境可通过参数或
                    环境变量 PIKPAK_VERIFY_SSL=0 显式关闭。
        
    返回:
        成功转存或已有缓存时返回 pikpak 链接(str)；
        如果超时或失败则返回 None。
    """
    def log(msg):
        if not quiet:
            logger.info(msg)

    if verify_ssl is None:
        verify_ssl = os.environ.get('PIKPAK_VERIFY_SSL', '1').strip().lower() not in ('0', 'false', 'no')

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    
    log(f"开始请求 KeepShare 链接: {keepshare_url}")
    
    # 获取全局代理配置以规避网络异常
    proxies = None
    try:
        from config import get_effective_proxy
        proxies = get_effective_proxy()
    except Exception:
        pass

    current_url = keepshare_url
    max_redirects = 5
    redirect_count = 0
    
    while redirect_count < max_redirects:
        try:
            # 发送 GET 请求，禁止自动跳转；默认校验 TLS 证书
            res = _get_with_scoped_ssl_warning(current_url, headers=headers, allow_redirects=False, timeout=10, proxies=proxies, verify=verify_ssl)

            # 只有 3xx 才可能是有效重定向；软错误页/5xx 响应头里的 Location 不可信
            if not (300 <= res.status_code < 400):
                log(f"[-] 初始 GET 未返回重定向状态码: {res.status_code}")
                return None

            # 1. 检查重定向地址
            location = res.headers.get("Location")
            if not location:
                log("[-] 未在响应头中找到 Location 重定向地址。")
                return None
                
            log(f"[+] 重定向目标: {location}")
            
            # 如果重定向 URL 是相对路径，拼接成绝对路径
            # 协议相对 URL（//host/path）必须先用当前 scheme 补齐，
            # 否则 urlparse 解析出的 host 为空，白名单校验失败导致秒跳缓存失效。
            if location.startswith("//"):
                scheme = urlparse(current_url).scheme or "https"
                location = f"{scheme}:{location}"
            elif location.startswith("/"):
                parsed_curr = urlparse(current_url)
                location = f"{parsed_curr.scheme}://{parsed_curr.netloc}{location}"

            # C2-12：跟随或拼接 API 之前，先对重定向主机做白名单校验
            if not _host_allowed(location):
                log(f"[-] 重定向目标主机不在官方白名单内，已拒绝: {location}")
                return None

            parsed_loc = urlparse(location)
            loc_path = parsed_loc.path.rstrip('/')

            # 情况 A: 已经转存过，直接 302 到 PikPak 官方链接。
            # 只比较主机名，避免查询串里携带官方域名的第三方 URL 绕过。
            if any(_host_matches(location, domain) for domain in _PIKPAK_REDIRECT_HOSTS):
                log("[OK] 资源已存在缓存，直接秒级获取成功！")
                return location
                
            # 情况 B: 尚未转存成功，跳转到了 KeepShare 状态等待页。
            # 状态页同时校验主机名和解析后的 path，避免整串子串误判。
            if _host_matches(location, 'keepshare.org') and loc_path == '/console/shared/status':
                log("[*] 资源尚未转存完成，正在解析 API 并开始后台轮询...")
                
                # 解析 URL 中的参数 id 和 request_id
                params = parse_qs(parsed_loc.query)
                
                task_id = params.get("id", [None])[0]
                request_id = params.get("request_id", [""])[0]
                
                if not task_id:
                    log("[-] 无法从状态 URL 中解析出任务 id。")
                    return None
                    
                # 开始轮询后台 API，使用 location 的 scheme 和 host 动态拼接，兼容域名跳转
                # C2-11：parse_qs 解码后的参数必须重新 urlencode，避免特殊字符破坏查询串
                query_string = urlencode({
                    "id": task_id,
                    "request_id": request_id,
                    "is_end": "false",
                })
                api_url = f"{parsed_loc.scheme}://{parsed_loc.netloc}/api/shared_link?{query_string}"
                log(f"[+] API 查询接口: {api_url}")
                
                start_time = time.time()
                attempt = 0
                max_interval = 30  # 退避上限 30 秒
                while time.time() - start_time < timeout:
                    try:
                        attempt += 1
                        api_res = _get_with_scoped_ssl_warning(api_url, headers=headers, timeout=10, proxies=proxies, verify=verify_ssl)
                        if api_res.status_code == 200:
                            data = api_res.json()
                            state = data.get("state")
                            pikpak_link = data.get("host_shared_link")
                            
                            log(f"    [轮询] 当前状态: {state} | 链接: {pikpak_link or '等待生成中...'}")
                            
                            if pikpak_link:
                                log(f"[OK] 资源转存成功，轮询获取到 PikPak 链接！花费时间: {int(time.time() - start_time)}秒")
                                return pikpak_link
                                
                            # 失败态黑名单：命中即终止，避免无效轮询到超时
                            state_norm = str(state or '').strip().upper()
                            if state_norm in _FAILURE_STATES:
                                log(f"[-] 转存任务进入失败态 {state}，错误原因: {data.get('error')}")
                                return None
                        else:
                            log(f"    [警告] API 请求失败，状态码: {api_res.status_code}")
                    except Exception as api_err:
                        log(f"    [警告] 轮询请求发生异常: {api_err}")
                    
                    # 指数退避：间隔 = min(base * 2^attempt, max_interval)
                    sleep_time = min(poll_interval * (2 ** (attempt - 1)), max_interval)
                    # 同时确保不超过剩余超时时间
                    remaining = timeout - (time.time() - start_time)
                    sleep_time = min(sleep_time, max(remaining, 0))
                    if sleep_time > 0:
                        time.sleep(sleep_time)
                    
                log(f"[-] 轮询超时 ({timeout}秒)，资源可能在排队离线中，您可以稍后直接请求该 KeepShare 链接。")
                return None
                
            # 情况 C: 如果是 KeepShare 域名跳转，跟随重定向继续请求
            if _host_matches(location, 'keepshare.org'):
                log(f"[*] 发现 KeepShare 域名跳转，跟随重定向: {location}")
                current_url = location
                redirect_count += 1
                continue
                
            # 其他不认识的重定向
            log(f"[-] 遇到未知的重定向目标: {location}")
            return None
            
        except Exception as e:
            log(f"[-] 请求发生错误: {e}")
            return None
            
    log(f"[-] 达到最大重定向次数 ({max_redirects})，未获取到有效目标")
    return None

if __name__ == "__main__":
    # 测试用例 1: 已缓存的资源（秒跳）
    test_cached = "https://keepshare.org/7f70llj0/magnet%3A%3Fxt%3Durn%3Abtih%3A20e7c99dd69926c7b617f6e74268de9b961e7f10"
    print("=" * 60)
    print("测试用例 1 (已缓存资源):")
    res_link1 = get_pikpak_link(test_cached)
    print(f"最终结果: {res_link1}")
    
    # 测试用例 2: 队列中的资源
    test_queued = "https://keepshare.org/7f70llj0/magnet%3A%3Fxt%3Durn%3Abtih%3A648c31129ae03a0626c95153883f4434d0e2b1e2"
    print("\n" + "=" * 60)
    print("测试用例 2 (列队中资源，测试轮询和超时处理):")
    res_link2 = get_pikpak_link(test_queued, timeout=10, poll_interval=2)
    print(f"最终结果: {res_link2}")
