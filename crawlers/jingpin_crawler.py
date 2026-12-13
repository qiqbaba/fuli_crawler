import re
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse

from crawlers.base_crawler import DecryptSiteBaseCrawler, CrawlConfig


class JingpinCrawler(DecryptSiteBaseCrawler):
    CATEGORIES = ["guochan", "oumei"]
    default_end_page = 50
    default_workers = 4  # GitHub Actions runner 内存约 7GB，降低并发避免 OOM

    def __init__(self, db_manager):
        config = CrawlConfig(
            source_name="jingpin",
            categories=["guochan", "oumei"],
            initial_domains=["kyy.282969.xyz", "fes.399695.xyz", "uah.292368.xyz"],
            main_domain="https://jpbt3.com",
            domain_pattern=r'([a-z0-9]{2,10}\.\d{5,7}\.[a-z]{2,4})',
        )
        super().__init__(db_manager, "jingpin", config=config)
        self.current_class = "guochan"

        # 尝试从本地缓存加载之前发现的最新域名
        self._load_domains_from_cache()

        from utils.pdf_generator import build_pdf_render_config
        self.pdf_config = build_pdf_render_config("jingpin")

    def _is_valid_list_page(self, html):
        """判断 Playwright 兜底时页面是否有效"""
        return 'var __data__' in html or 'list_items' in html or 'class="movie_list"' in html or 'class="bt_ul"' in html or 'class="list"' in html or "class='list'" in html or "list.php" in html

    def parse_list_page(self, list_page_content, page_num):
        """解析解密后的列表页，提取条目信息"""
        spa_items = self.parse_spa_list_items(list_page_content)
        if spa_items is not None:
            return spa_items

        soup = BeautifulSoup(list_page_content, "lxml")
        
        # M15：候选 ul 按优先级统一筛选，排除 pagination 分页控件并要求包含详情链接。
        ul = self._find_detail_list_ul(
            soup,
            preferred_classes=('bt_ul', 'list'),
            container_classes=('movie_list',)
        )

        if not ul:
            return []

        parsed_items = []
        rows = ul.find_all('li')
        for li in rows:
            # 提取日期：优先读取 <span class="date">，兼容正则
            date_str = ""
            date_span = li.find(class_='date')
            if date_span:
                date_str = date_span.get_text().strip()
            else:
                li_text = li.get_text()
                date_match = re.search(r"(?<!\d)(\d{4}-\d{2}-\d{2}|\d{2}-\d{2})(?!\d)", li_text)
                if date_match:
                    date_str = date_match.group(1)

            a = li.find('a')
            if not a:
                continue
            href = a.get('href', '')
            if not href or href.startswith('javascript:'):
                continue
            url = urljoin(self.base_domain, href)

            # 提取加密 title
            title = ""
            script = a.find('script')
            if script:
                script_text = script.string or script.get_text() or ""
                title_match = re.search(r"d\(['\"](.*?)['\"]", script_text)
                if title_match:
                    encrypted_title = title_match.group(1)
                    # M28b: 解密失败回退 DOM 文本，避免密文当标题入库
                    decoded = self.decrypt_title(encrypted_title)
                    if decoded and decoded != encrypted_title:
                        title = decoded

            if not title:
                title = a.get_text().strip()

            if not title:
                continue

            parsed_items.append({
                'title': title,
                'url': url,
                'date_str': date_str,
                'class_name': self.current_class
            })
        return parsed_items

    # ------------------------------------------------------------------ #
    #  钩子方法：覆盖 DecryptSiteBaseCrawler 中的差异化逻辑
    # ------------------------------------------------------------------ #

    def _is_valid_detail_page(self, html):
        """判断 Playwright 兜底时详情页是否有效"""
        return super()._is_valid_detail_page(html)

    def _should_rewrite_url(self, netloc):
        """判断是否应使用当前域名重写 URL"""
        main_netloc = urlparse(self.main_domain).netloc if getattr(self, "main_domain", None) else ""
        if main_netloc and main_netloc in self.base_domain:
            return False
        return any(d in netloc for d in self.domains)

    def _get_category_map(self):
        return {"guochan": "国产", "oumei": "欧美"}
