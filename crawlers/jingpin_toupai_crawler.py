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
    _OLD_CLUSTER_CATEGORIES = {"2935277", "2965277", "2975277"}

    def __init__(self, db_manager):
        super().__init__(db_manager, "jingpin_toupai")
        self.check_resource_link = True  # 启用磁力链接二次去重
        self.domains = [
            "rjt.259298.com",
            "jdb.935283.com",
            "scb.868362.com",
            "pms.532862.xyz",
        ]
        self.main_domain = "https://www.532862.xyz"
        self.domain_pattern = r'([a-z0-9]{2,10}\.\d{5,7}\.[a-z]{2,4})'
        self.current_domain_idx = 0
        self.base_domain = f"https://{self.domains[self.current_domain_idx]}"
        self.list_url_template = "{base}/list/{cat}-{page}.html"
        self.base_list_url = f"{self.base_domain}/list/{{cat}}-{{page}}.html"
        self.current_class = "19920497"
        self.max_consecutive_existing = 15  # 连续抓到历史数据时早停
        self.category_map = {
            # 新版统一集群分类 (rjt.259298.com, jdb.935283.com, scb.868362.com)
            "19920497": "国产", 
            "19950497": "欧美", 
            "19960497": "国产",
            # 旧版独立站分类 (pms.532862.xyz 兼容)
            "2935277": "国产", 
            "2965277": "欧美", 
            "2975277": "国产",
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
                    proxies = get_effective_proxy()

                try:
                    self.log.info("[*] 正在拉取列表页 (尝试 %s/%s): %s", attempt + 1, max_retries, url)
                    r = requests.get(url, headers=headers, impersonate="chrome120", timeout=20, proxies=proxies)
                    r.encoding = 'utf-8'
                    if r.status_code == 200:
                        decrypted = self.decrypt_html(r.text)
                        if decrypted:
                            if "正在检测" in decrypted or "页面跳转中" in decrypted:
                                if self._update_domains_from_redirect(decrypted):
                                    self.log.info("[+] 检测到解密跳转线路更新，重新拉取列表页...")
                                    url = self._format_list_url(self.current_class, page_num)
                                    continue
                                # 域名刷新失败时绝不能把拦截页当正常列表页返回，
                                # 否则 parse_list_page 会解析为空并连续触发熔断。
                                self.log.warning("[-] 列表页为跳转拦截页且未能刷新域名，丢弃本次响应")
                            else:
                                return decrypted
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
        sub_url = raw_item['url'] if isinstance(raw_item, dict) else raw_item
        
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
                proxies = get_effective_proxy()

            try:
                r = requests.get(sub_url, headers=headers, impersonate="chrome120", timeout=20, proxies=proxies)
                r.encoding = 'utf-8'
                if r.status_code == 200:
                    html_text = self.decrypt_html(r.text)
                    if html_text:
                        break
                elif r.status_code == 404 and len(self.domains) > 1:
                    # 若当前域名返回 404，尝试切换其它域名重试该详情页
                    self._rotate_domain()
                    current_netloc = urlparse(self.base_domain).netloc
                    sub_url = urlunparse(parsed._replace(netloc=current_netloc))
            except Exception:
                pass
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
                        url=sub_url,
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
                url=sub_url,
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
        """返回要爬取的分类列表，根据当前主域名自适应匹配分类 ID"""
        if "532862.xyz" in self.base_domain:
            return ["2935277", "2965277", "2975277"]
        return ["19920497", "19950497", "19960497"]

    def _domain_matches_current_cluster(self, domain: str) -> bool:
        """判断域名是否属于当前分类 ID 所用的新旧集群。"""
        is_old_domain = "532862.xyz" in domain
        is_old_category = self.current_class in self._OLD_CLUSTER_CATEGORIES
        return is_old_domain == is_old_category

    def _rotate_domain(self):
        """域名轮换时只允许切换到与当前分类 ID 同集群的域名。

        新旧集群的分类 ID 不通用（例如用新集群 ID 请求旧站会 404），
        因此普通轮换若切到另一集群必须继续轮换，直到回到同集群。
        """
        for _ in range(len(self.domains)):
            super()._rotate_domain()
            if self._domain_matches_current_cluster(self.base_domain):
                return
        self.log.warning("[!] 未找到与当前分类同集群的可用域名，保留当前域名继续尝试")

    def before_category_crawl(self, category):
        """爬取分类前的准备工作"""
        self.current_class = category
        # 若切换到 532862.xyz 分类，确保 base_domain 兼容
        if category in ["2935277", "2965277", "2975277"] and "532862.xyz" not in self.base_domain:
            for idx, dom in enumerate(self.domains):
                if "532862.xyz" in dom:
                    self._update_base_domain(idx)
                    break
        elif category in ["19920497", "19950497", "19960497"] and "532862.xyz" in self.base_domain:
            for idx, dom in enumerate(self.domains):
                if "532862.xyz" not in dom:
                    self._update_base_domain(idx)
                    break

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
