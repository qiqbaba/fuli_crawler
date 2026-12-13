import time
import random
from curl_cffi import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from config import USER_AGENTS, is_proxy_manager_enabled
from crawlers.base_crawler import BaseCrawler
from utils.proxy_manager import get_proxy_manager
from utils.logger import get_logger

logger = get_logger(__name__)

try:
    from utils.pikpak_extractor import get_pikpak_link
except ImportError:
    logger.warning("[!] 警告: 无法导入 pikpak_extractor，PikPak 链接解析功能将不可用")
    def get_pikpak_link(url, timeout=30, poll_interval=2, quiet=False):
        # 解析模块不可用时返回空，避免把中转链接当真实网盘链接写入
        return None

class U3c3Crawler(BaseCrawler):
    default_end_page = 20
    default_workers = 50

    def __init__(self, db_manager):
        super().__init__(db_manager, "u3c3")
        self.base_url = "https://u3c3.com/?p={}"
        self.max_consecutive_existing = None
        self.max_consecutive_duplicate_pages = 3
        # M16：开启磁力链接去重，避免同磁力换新 URL 后重复抓取与入库。
        self.check_resource_link = True

    # 不使用 Playwright，覆写为空方法避免基类 ThreadPoolExecutor 清理路径产生 Playwright 相关开销
    def release_thread_resources(self):
        pass

    def on_start(self):
        """初始化代理管理器"""
        if is_proxy_manager_enabled():
            self.log.info("[*] 代理管理器已启用，正在获取和验证代理IP...")
            from config import get_proxy_verify_workers
            manager = get_proxy_manager()
            if manager:
                manager.fetch_proxies(force=False)
                manager.verify_proxies(
                    force=False, 
                    max_workers=get_proxy_verify_workers(), 
                    target_count=1000,
                    start_threshold=100,
                    test_url="https://u3c3.com/",
                    source=self.source_name
                )
                stats = manager.get_stats()
                self.log.info("[*] 代理管理器就绪: 总计 %s 个，可用 %s 个", stats['total'], stats['working'])

    def fetch_list_page(self, page_num):
        """抓取页面 HTML 内容，包含重试逻辑"""
        url = self.base_url.format(page_num)
        headers = {
            "User-Agent": random.choice(USER_AGENTS)
        }
        
        from config import get_effective_proxy, get_crawler_proxy

        # E12: 配置了固定代理时，末次重试也必须继续使用它，不能无条件直连绕过用户强制代理
        fixed_proxy = get_crawler_proxy()
        max_retries = getattr(self, 'max_retries', 3)
        for attempt in range(max_retries):
            # 末次是否直连兜底：仅在无固定代理时生效
            proxies = None
            if attempt < max_retries - 1 or fixed_proxy:
                proxies = get_effective_proxy(source=self.source_name)
            
            try:
                response = requests.get(url, headers=headers, timeout=(4.0, 20), proxies=proxies, impersonate="chrome120")
                if response.status_code == 200:
                    response.encoding = 'utf-8'
                    return response.text
                self.log.info("[*] 页面 %s 抓取失败 (HTTP %s)，尝试重试 (%s/%s)...", page_num, response.status_code, attempt + 1, max_retries)
                if response.status_code in (403, 407, 502, 503, 504) and proxies and is_proxy_manager_enabled():
                    # M29: 统一走基类上报，遍历 http/https 全部代理值
                    self._report_proxy_failure(proxies, get_proxy_manager(), source=self.source_name)
            except Exception as e:
                self.log.info("[*] 页面 %s 抓取异常 (%s)，尝试重试 (%s/%s)...", page_num, e, attempt + 1, max_retries)
                if proxies and is_proxy_manager_enabled():
                    self._report_proxy_failure(proxies, get_proxy_manager(), source=self.source_name)
            if attempt < max_retries - 1:
                time.sleep(random.uniform(2.0, 4.0))
            
        return None

    def parse_list_page(self, list_page_content, page_num):
        """解析列表页 HTML，提取列表项"""
        soup = BeautifulSoup(list_page_content, "lxml")
        table = soup.find('table', class_='torrent-list')
        if not table:
            return []
            
        tbody = table.find('tbody')
        if not tbody:
            return []
            
        parsed_items = []
        for tr in tbody.find_all('tr'):
            tds = tr.find_all('td')
            if len(tds) < 6:
                continue
                
            # 1. 提取分类
            cat_td = tds[0]
            cat_a = cat_td.find('a')
            category = ""
            if cat_a:
                category = cat_a.get('title', '').strip()
                if not category:
                    cat_img = cat_a.find('img')
                    if cat_img:
                        category = cat_img.get('alt', '').strip()
                        
            # 2. 提取名称和详情 URL
            name_td = tds[1]
            name_a = name_td.find('a')
            if not name_a:
                continue
                
            href = name_a.get('href', '')
            # 过滤广告与置顶贴
            if "/view?id=" not in href:
                continue
                
            url = urljoin(self.base_url.split('?', 1)[0], href)
            title = name_a.get('title', '').strip()
            if not title:
                title = name_a.text.strip()
                
            # 3. 提取链接 (仅磁力链接)
            link_td = tds[2]
            magnet_link = ""
            for a_link in link_td.find_all('a'):
                href_val = a_link.get('href', '')
                if href_val.lower().startswith('magnet:'):
                    magnet_link = href_val.strip()
                    break
                    
            if not magnet_link:
                continue
                
            # 4. 提取大小
            size_table = tds[3].text.strip()
            
            # 5. 提取日期
            date_str = tds[4].text.strip()
            
            # 6. 提取云盘 (PikPak 链接)
            # 云盘列可能先出现 javascript:; 按钮或相对广告链接，必须遍历
            # 所有 anchor 只取 http(s) 地址，优先 keepshare/mypikpak。
            cloud_td = tds[5]
            pikpak_link = ""
            for cloud_a in cloud_td.find_all('a', href=True):
                href_val = (cloud_a.get('href') or '').strip()
                if not href_val.lower().startswith(("http://", "https://")):
                    continue
                pikpak_link = href_val
                if "keepshare" in href_val.lower() or "mypikpak" in href_val.lower():
                    break
                
            parsed_items.append({
                'title': title,
                'url': url,
                'category': category,
                'magnet_link': magnet_link,
                'size_table': size_table,
                'date_str': date_str,
                'pikpak_link': pikpak_link
            })
            
        return parsed_items

    def process_sub_page_if_needed(self, raw_item, idx):
        """
        数据获取与二次转换。
        因为 u3c3 是直接在列表获取完了所有字段，所以这里不需要发网络请求解析子页面。
        但在这里需要通过 pikpak_extractor 获取真实的 pikpak 链接。
        """
        url = raw_item['url']
        is_existing = False  # 外部 BaseCrawler 已进行过批量去重过滤
            
        pikpak_link = raw_item['pikpak_link']
        real_pikpak = None
        if pikpak_link:
            try:
                # 限制超时为 30 秒（与 pikpak_extractor 函数默认值一致），防止过短超时导致频繁解析失败
                real_pikpak = get_pikpak_link(pikpak_link, timeout=30, quiet=self.quiet)
            except Exception:
                pass
            # 解析失败时不要把 keepshare/中转地址或无效链接当 PikPak
            # 链接入库，留空让下游按“无 PikPak”处理。
            if not real_pikpak:
                real_pikpak = None
                
        # M16：详情页按磁力链接做二次去重；命中时仍返回数据用于统计，但标记已存在。
        magnet_link = raw_item.get('magnet_link', '')
        if self.check_resource_link and magnet_link:
            try:
                existing_links = self.db_manager.filter_existing_resource_links([magnet_link])
                if magnet_link in existing_links:
                    self.log.info("[%s] 磁力链接已存在，标记为已处理: %s...", idx, magnet_link[:60])
                    is_existing = True
            except Exception as e:
                self.log.warning("[%s] 磁力链接去重检查失败: %s", idx, e)

        # 2. 调用公共清洗逻辑
        data = self.clean_common_metadata(
            title=raw_item['title'],
            date_str=raw_item['date_str'],
            resource_link=magnet_link,
            category=raw_item['category'],
            url=url,
            pikpak_link=real_pikpak,
            pdf_path=''
        )
        
        # 3. 覆盖大小字段为网页列表自带的更精准的大小值；列表为空时保留标题解析值
        if raw_item.get('size_table'):
            data['size'] = raw_item['size_table']
        
        return is_existing, data
