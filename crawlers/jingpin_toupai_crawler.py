import base64
import random
import time
import threading
import json
from curl_cffi import requests
from urllib.parse import urljoin

from crawlers.base_crawler import PlaywrightBaseCrawler, DomainRotationMixin, DecryptMixin
from utils.fanhao_filter import has_fanhao
from utils.lang_filter import is_japanese
from utils.logger import get_logger

logger = get_logger(__name__)


class JingpinToupaiCrawler(PlaywrightBaseCrawler, DomainRotationMixin, DecryptMixin):
    default_end_page = 20
    default_workers = 8
    # 站点 2026-12 改版后旧分类 ID 全部失效，旧集群域名 pms.532862.xyz
    # 不再提供可用的列表接口，这里只保留当前可用的新集群域名。
    _OLD_CLUSTER_CATEGORIES = set()
    # 站点拦截页标记（含 2026-12 改版后的栏目错误/页面未找到），
    # 统一常量供列表页与详情页判定及域名刷新复用。
    _INVALID_MARKERS = ("正在检测", "页面跳转中", "栏目ID错误", "页面未找到")

    def __init__(self, db_manager):
        super().__init__(db_manager, "jingpin_toupai")
        self.check_resource_link = True  # 启用磁力链接二次去重
        self.domains = [
            "rjt.259298.com",
            "jdb.935283.com",
            "scb.868362.com",
        ]
        self.main_domain = "https://rjt.259298.com"
        self.domain_pattern = r'([a-z0-9]{2,10}\.\d{5,7}\.[a-z]{2,4})'
        self.current_domain_idx = 0
        self.base_domain = f"https://{self.domains[self.current_domain_idx]}"
        # 新版接口：/list.php?id={cat}&page={page}；旧的 /list/{cat}-{page}.html
        # 会返回「栏目ID错误」提示页，导致列表页请求判定为失败并熔断。
        self.list_url_template = "{base}/list.php?id={cat}&page={page}"
        self.base_list_url = f"{self.base_domain}/list.php?id={{cat}}&page={{page}}"
        self.current_class = "10016"
        self.max_consecutive_existing = 15  # 连续抓到历史数据时早停
        self.category_map = {
            # 2026-12 新版统一集群分类 ID（均返回 torrent.php 磁力条目）
            "10016": "国产",
            "40016": "欧美",
            "50016": "国产",
        }
        
        # 域名冷却机制
        self._domain_cooldown = {}
        self._cooldown_seconds = 60
        self._domain_lock = threading.Lock()

        # 尝试从本地缓存加载之前发现的最新域名
        self._load_domains_from_cache()

        from utils.pdf_generator import build_pdf_render_config
        self.pdf_config = build_pdf_render_config("jingpin_toupai")

    # _build_headers 已提取到 BaseCrawler 基类中

    # _save_pdf 逻辑已抽象到 base_crawler.py 和 utils/pdf_generator.py 中

    def fetch_list_page(self, page_num):
        """拉取列表页 HTML 并解码（解密全页倒序 Base64），支持多域名轮换与跳转页面检测"""
        for _ in range(len(self.domains)):
            url = self._format_list_url(self.current_class, page_num)
            headers = self._build_headers()

            max_retries = self.max_retries
            for attempt in range(max_retries):
                # 前 max_retries - 1 次尝试用代理，最后一次降级为直连（避免代理异常导致误判网站不可达）
                proxies = None
                if attempt < max_retries - 1:
                    from config import get_effective_proxy
                    proxies = get_effective_proxy(source=self.source_name)

                try:
                    self.log.info("[*] 正在拉取列表页 (尝试 %s/%s): %s", attempt + 1, max_retries, url)
                    r = requests.get(url, headers=headers, impersonate="chrome120", timeout=(4.0, 20), proxies=proxies)
                    r.encoding = 'utf-8'
                    if r.status_code == 200:
                        # H6：HTTP 200 明文页可能直接包含 j_b64 变量，必须直接作为输入，
                        # 不能因为没有整页加密就把 r.text 判为解密失败。
                        html_input = r.text if "var j_b64 = '" in r.text else self.decrypt_html(r.text)
                        # 跳转页可能是加密的（解密后可见标记），也可能直接是
                        # 明文 HTML；两种形态都要先尝试刷新域名，不能只检查
                        # 解密成功的结果。
                        invalid_markers = self._INVALID_MARKERS
                        content_to_check = html_input or r.text
                        if content_to_check and any(m in content_to_check for m in invalid_markers):
                            if self._update_domains_from_redirect(content_to_check):
                                self.log.info("[+] 检测到跳转线路更新，重新拉取列表页...")
                                url = self._format_list_url(self.current_class, page_num)
                                # E8: 域名已变更，必须重建 headers，避免 Referer 仍指向旧域名
                                headers = self._build_headers()
                                continue
                            # 域名刷新失败时绝不能把拦截页当正常列表页返回，
                            # 否则 parse_list_page 会解析为空并连续触发熔断。
                            self.log.warning("[-] 列表页为跳转拦截页且未能刷新域名，丢弃本次响应")
                        elif html_input:
                            return html_input
                        else:
                            self.log.error("[-] 列表页解密失败")
                    else:
                        self.log.error("[-] 列表页请求失败，状态码: %s", r.status_code)
                except Exception as e:
                    self.log.error("[-] 拉取列表页异常: %s", e)
                if attempt < max_retries - 1:
                    time.sleep(random.uniform(1.0, 3.0))

            # 如果失败，轮换域名再试
            self._rotate_domain()

        return None

    def parse_list_page(self, list_page_html, page_num):
        """解析列表页解密后的 HTML，从 JSON 中提取条目信息（包含标题与详情页 URL）"""
        if not list_page_html:
            return []

        # 匹配其中的 JSON 密文
        start_marker = "var j_b64 = '"
        start_idx = list_page_html.find(start_marker)
        if start_idx == -1:
            self.log.error("[-] 未在解密的列表页中匹配到 'j_b64' 变量")
            return []

        val_start = start_idx + len(start_marker)
        end_idx = list_page_html.find("'", val_start)
        if end_idx == -1:
            self.log.error("[-] 未在解密的列表页中匹配到 'j_b64' 变量结束符")
            return []

        j_b64_str = list_page_html[val_start:end_idx]
        try:
            decoded_bytes = base64.b64decode(j_b64_str)
            decoded_json = decoded_bytes.decode('utf-8')
            data = json.loads(decoded_json)
            
            l_data = data.get('l') or {}
            items = l_data.get('a') or []
            parsed_items = []
            for item in items:
                # 接口数组中偶尔混入 null/字符串，单条脏数据不能让整页
                # 正常条目一起被外层 except 丢弃。
                if not isinstance(item, dict):
                    continue
                href = item.get('url', '')
                if href:
                    full_url = urljoin(self.base_domain, href)
                    title = item.get('name', '') or item.get('title', '') or item.get('t', '')
                    parsed_items.append({
                        'url': full_url,
                        'title': str(title).strip()
                    })
            return parsed_items
        except Exception as e:
            self.log.error("[-] 解析列表页 JSON 数据失败: %s", e)
            return []

    def process_sub_page_if_needed(self, raw_item, idx):
        """提取详情页数据并进行解密和 PDF 渲染"""
        original_url = raw_item['url'] if isinstance(raw_item, dict) else raw_item
        sub_url = original_url
        
        # 确保详情页 URL 与当前可用域名同步
        from urllib.parse import urlparse, urlunparse
        parsed = urlparse(sub_url)
        current_netloc = urlparse(self.base_domain).netloc
        if parsed.netloc != current_netloc:
            sub_url = urlunparse(parsed._replace(netloc=current_netloc))

        headers = self._build_headers(referer=self.base_domain + "/")
        
        html_text = None
        max_retries = self.max_retries
        for attempt in range(max_retries):
            # 前 max_retries - 1 次尝试用代理，最后一次降级为直连（避免代理异常导致误判网站不可达）
            proxies = None
            if attempt < max_retries - 1:
                from config import get_effective_proxy
                proxies = get_effective_proxy(source=self.source_name)

            try:
                r = requests.get(sub_url, headers=headers, impersonate="chrome120", timeout=(4.0, 20), proxies=proxies)
                r.encoding = 'utf-8'
                if r.status_code == 200:
                    # H6：明文详情页同样可能直接内嵌 j_b64，优先原样解析。
                    html_text = r.text if "var j_b64 = '" in r.text else self.decrypt_html(r.text)
                    invalid_markers = self._INVALID_MARKERS
                    content_to_check = html_text or r.text
                    if content_to_check and any(m in content_to_check for m in invalid_markers):
                        # 详情页同样可能返回 200 的反爬跳转页，刷新域名后
                        # 重新请求当前详情页，绝不能把拦截页当详情 JSON 解析。
                        if self._update_domains_from_redirect(content_to_check):
                            current_netloc = urlparse(self.base_domain).netloc
                            sub_url = urlunparse(parsed._replace(netloc=current_netloc))
                            # E8: 域名已变更，重建 headers，Referer 使用更新后的 base_domain
                            headers = self._build_headers(referer=self.base_domain + "/")
                            html_text = None
                            continue
                        self.log.warning("[-] 详情页为跳转拦截页且未能刷新域名，丢弃本次响应")
                        html_text = None
                    elif html_text:
                        break
                elif r.status_code == 404 and len(self.domains) > 1:
                    # 若当前域名返回 404，尝试切换其它域名重试该详情页
                    self._rotate_domain()
                    current_netloc = urlparse(self.base_domain).netloc
                    sub_url = urlunparse(parsed._replace(netloc=current_netloc))
                    # 域名切换后必须重建 headers，否则 Referer 仍指向旧域名
                    headers = self._build_headers(referer=self.base_domain + "/")
            except Exception as e:
                self.log.warning("[-] 抓取详情页异常 (尝试 %s/%s, URL=%s): %s",
                                 attempt + 1, max_retries, sub_url, e)
                from config import is_proxy_manager_enabled
                if proxies and is_proxy_manager_enabled():
                    from utils.proxy_manager import get_proxy_manager
                    self._report_proxy_failure(proxies, manager=get_proxy_manager())
            if attempt < max_retries - 1:
                time.sleep(random.uniform(0.5, 1.5))

        if not html_text:
            self.log.error("[-] 抓取详情页并解密失败: %s", sub_url)
            return False, None

        # 匹配其中的 JSON 密文
        start_marker = "var j_b64 = '"
        start_idx = html_text.find(start_marker)
        if start_idx == -1:
            self.log.error("[-] 详情页中找不到 'j_b64' 变量: %s", sub_url)
            return False, None

        val_start = start_idx + len(start_marker)
        end_idx = html_text.find("'", val_start)
        if end_idx == -1:
            self.log.error("[-] 详情页中找不到 'j_b64' 变量结束符: %s", sub_url)
            return False, None

        j_b64_str = html_text[val_start:end_idx]
        try:
            decoded_bytes = base64.b64decode(j_b64_str)
            decoded_json = decoded_bytes.decode('utf-8')
            data = json.loads(decoded_json)

            # JSON 中的字段可能是 null / 数字，直接 .strip() 会抛 AttributeError
            # 并被外层 except 吞掉，导致整条记录被静默丢弃，这里统一转成字符串。
            title = str(data.get('name') or '无标题').strip()
            pub_time = "Unknown_Date" # 原始数据未直接暴露发布时间，留空
            
            # 该网站的 "tm" 字段就是其解密出来的磁力链接
            resource_link = str(data.get('tm') or '').strip()
            if not resource_link:
                self.log.error("[%s] 详情页缺少磁力链接，跳过该条记录: %s", idx, original_url)
                return False, None
            size = str(data.get('ts') or '').strip()
            res_format = str(data.get('tr') or '').strip()
            category = self.category_map.get(self.current_class, '自拍')

            self.log.info("[%s] 解析详情页成功: %s | 大小: %s | 链接: %s...", idx, title, size, resource_link[:50])

            # === 提前去重：在 PDF 生成前检查磁力链接是否已存在 ===
            if self.check_resource_link and resource_link:
                existing_links = self.db_manager.filter_existing_resource_links([resource_link])
                if resource_link in existing_links:
                    processed_data = self.clean_common_metadata(
                        title=title,
                        date_str=pub_time,
                        resource_link=resource_link,
                        category=category,
                        # M14：改写域名只用于请求/PDF，落库保留列表页原始 URL。
                        url=original_url,
                        pdf_path=''
                    )
                    if size:
                        processed_data['size'] = size
                    if res_format:
                        processed_data['resource_format'] = res_format
                    processed_data['source'] = self.source_name
                    self.log.info("[%s] ✅ 抓取成功: %s", idx, title[:60])
                    return True, processed_data

            # 写入 PDF 文件（测试模式跳过，番号/日语跳过）
            pdf_path = ''
            if (self.skip_fanhao and has_fanhao(title)) or (self.skip_japanese and is_japanese(title)):
                self.log.info("[%s] 详情页标题命中番号/日语过滤，跳过 PDF 生成: %s", idx, title[:40])
            elif not self.is_test:
                pdf_path = self.retry_generate_pdf(sub_url, pub_time, title, no_proxy_last=True)

            # 数据清洗入库
            processed_data = self.clean_common_metadata(
                title=title,
                date_str=pub_time,
                resource_link=resource_link,
                category=category,
                # M14：改写域名只用于请求/PDF，落库保留列表页原始 URL。
                url=original_url,
                pdf_path=pdf_path
            )

            # 覆盖具体的额外数据（详情字段为空时保留标题中解析出的值）
            if size:
                processed_data['size'] = size
            if res_format:
                processed_data['resource_format'] = res_format
            processed_data['source'] = self.source_name

            self.log.info("[%s] ✅ 抓取成功: %s", idx, title[:60])
            return False, processed_data

        except Exception as e:
            self.log.error("[-] 解析详情页 JSON 密文发生错误: %s", e)
            return False, None

    def get_categories(self):
        """返回站点改版后仍可用的分类 ID（旧 ID 已全部失效）。"""
        return ["10016", "40016", "50016"]

    def _domain_matches_current_cluster(self, domain: str) -> bool:
        """新分类 ID 只在新集群域名有效，旧域名 532862.xyz 一律跳过。"""
        return self._is_domain_allowed(domain)

    @staticmethod
    def _is_domain_allowed(domain: str) -> bool:
        """缓存中的旧集群域名在站点改版后已失效，加载时直接过滤。"""
        return "532862.xyz" not in domain

    def _rotate_domain(self):
        """域名轮换时只允许切换到与当前分类 ID 兼容的新集群域名。"""
        for _ in range(len(self.domains)):
            super()._rotate_domain()
            if self._domain_matches_current_cluster(self.base_domain):
                return
        self.log.warning("[!] 未找到与当前分类同集群的可用域名，保留当前域名继续尝试")

    def _update_domains_from_redirect(self, content):
        """让基类识别本站「栏目ID错误 / 页面未找到」拦截页并刷新域名。

        基类只把「正在检测」等标记视为跳转页；本站改版后这两种标记同样
        表示当前域名已失效，补齐基类标记后再交由基类提取并更新域名列表。
        """
        if content and any(marker in content for marker in ("栏目ID错误", "页面未找到")):
            content = "正在检测\n" + content
        return super()._update_domains_from_redirect(content)

    def before_category_crawl(self, category):
        """爬取分类前的准备工作：确保所有新分类都在新集群域名下。"""
        self.current_class = category
        if "532862.xyz" in self.base_domain:
            self._update_base_domain(0)

    def run(self, is_test=False, start_page=1, end_page=1, max_workers=None, **kwargs):
        """爬虫流程入口，使用基类的多板块爬取逻辑"""
        self.no_pdf = bool(kwargs.get("no_pdf", getattr(self, "no_pdf", False)))
        if max_workers is None:
            import os
            if os.environ.get("GITHUB_ACTIONS") == "true":
                max_workers = 4
            elif self.no_pdf:
                max_workers = 30
            else:
                max_workers = 5

        super().run(is_test=is_test, start_page=start_page, end_page=end_page, 
                   max_workers=max_workers, **kwargs)
