import re
import time
from urllib.parse import urljoin
from curl_cffi import requests
from bs4 import BeautifulSoup
from crawlers.base_crawler import PlaywrightBaseCrawler
from utils.fanhao_filter import has_fanhao
from utils.lang_filter import is_japanese
from utils.logger import get_logger

logger = get_logger(__name__)


class GcbtCrawler(PlaywrightBaseCrawler):
    default_end_page = 20
    default_workers = 8
    max_retries = 5
    max_pdf_retries = 5

    def __init__(self, db_manager):
        super().__init__(db_manager, "gcbt")
        self.base_url = "https://guochanbt.com/"
        self.target_domain = "guochanbt.com"
        self.use_persistent_context = True
        self.proxy_test_url = "https://guochanbt.com/"
        self.proxy_expected_content = "国产BT"
        self.check_resource_link = True  # 启用磁力链接二次去重
        self.site_unavailable = False    # 站点级 5xx 故障时跳过本次抓取，避免误报爬虫熔断
        # 默认早停阈值为连续 20 条已存在记录
        self.max_consecutive_existing = 20
        self.max_consecutive_duplicate_pages = 3

        from utils.pdf_generator import build_pdf_render_config
        self.pdf_config = build_pdf_render_config("gcbt")


    def get_list_url(self, page_num):
        """获取指定页码的列表页 URL"""
        if page_num == 1:
            return self.base_url
        return urljoin(self.base_url, f"page/{page_num}/")

    # _http_get 继承自 BaseCrawler，无需重复实现

    def _site_available(self, attempts=6):
        """探测站点是否可用。

        2026-12 起 gcbt.net 301 跳转到 guochanbt.com（页面标题为「国产BT」），
        继续抓取只会连续 5 页网络失败并触发熔断，把 GitHub Action 标红。
        这里先做健康检查，源站恢复后再正常抓取。

        代理策略与正式抓取 _http_get 保持一致：前 attempts-1 次走代理池
        （每轮不同出口 IP），仅最后一次降级直连兜底。原实现全程裸直连，会被
        WAF 按 CI runner 单一机房 IP 一致拦截（403），把"IP 被拦"误判成
        "站点挂了"而提前放弃抓取。

        代理探测失败（SOCKS 连接被关 / 连接超时）时立即 report_failure，
        让坏代理尽快降到熔断阈值（fail_count>=2 或 score<=-3）后从池中剔除，
        下一轮重抽即可拿到更可能可用的代理，避免连续抽到死代理直接放弃。
        """
        from config import get_effective_proxy, is_proxy_manager_enabled, get_crawler_proxy
        from utils.proxy_manager import get_proxy_manager

        proxy_manager = get_proxy_manager() if is_proxy_manager_enabled() else None
        # E11: 固定代理必须全程使用；末次直连兜底只在无固定代理时生效，
        # 否则用户强制指定的固定代理会被健康检查最后一次请求绕过。
        fixed_proxy = get_crawler_proxy()

        for i in range(attempts):
            is_last = (i == attempts - 1)
            if is_last and not fixed_proxy:
                proxies = None
                if i > 0:
                    self.log.warning("[gcbt] 前 %s 次代理探测失败，健康检查末次切换直连兜底", i)
            else:
                proxies = get_effective_proxy(source=self.source_name)
            try:
                r = requests.get(self.base_url, impersonate="chrome120",
                                 timeout=(4, 15), proxies=proxies)
                if r.status_code == 200:
                    # HTTP 200 也可能是反爬软错误页/跳转页，必须用站点标识校验正文，
                    # 否则会把不可达站点误判为可用并继续抓取触发熔断。
                    expected = getattr(self, 'proxy_expected_content', None)
                    body = r.text or ""
                    if expected and expected not in body:
                        self.log.warning("[-] 站点健康检查 HTTP 200 但正文缺少站点标识 '%s'，按不可用处理 (代理=%s, %s/%s)",
                                         expected, (proxies or {}).get("http", "直连"), i + 1, attempts)
                        if proxies and proxy_manager:
                            self._report_proxy_failure(proxies, manager=proxy_manager)
                        continue
                    if proxies and proxy_manager:
                        proxy_manager.report_success(proxies.get("http", ""), source=self.source_name)
                    return True
                self.log.warning("[-] 站点健康检查返回 HTTP %s (代理=%s, %s/%s)",
                                 r.status_code, (proxies or {}).get("http", "直连"), i + 1, attempts)
            except Exception as e:
                self.log.warning("[-] 站点健康检查异常 (%s/%s): %s", i + 1, attempts, e)
                # 代理通道本身失败（SOCKS 关连接 / 超时 / 拒绝）时汇报失败，
                # 推动坏代理快速熔断出池，减少后续重抽仍命中死代理的概率。
                if proxies and proxy_manager and proxies.get("http"):
                    try:
                        proxy_manager.report_failure(proxies["http"], source=self.source_name)
                    except Exception:
                        pass
            if i < attempts - 1:
                time.sleep(5)
        return False

    def run(self, is_test=False, start_page=1, end_page=1, max_workers=None, **kwargs):
        """站点级 5xx 故障时优雅跳过，避免误报为爬虫熔断导致 CI 失败。"""
        if not self._site_available():
            # 与基类 run() 保持一致的状态初始化，确保摘要与日志字段完整可用
            self.start_time = time.time()
            self.is_test = is_test
            self.quiet = kwargs.get('quiet', False)
            self.resume = kwargs.get('resume', False)
            self.no_pdf = kwargs.get('no_pdf', False)

            self.site_unavailable = True
            msg = (f"[{self.source_name}] 站点 {self.base_url} 当前返回 5xx/不可达，"
                   "跳过本次抓取，待站点恢复后自动继续")
            self.log.warning(msg)
            print(f"::warning title=站点暂不可用 [{self.source_name}]::{msg}", flush=True)

            # 提前 return 也必须走 on_finish() 释放 Playwright 资源。
            # 但基类 on_finish()/_write_crawler_summary() 会把零入库、零失败的本次运行
            # 误判为 success，因此这里在 on_finish() 之后覆盖写入站点不可用专用摘要。
            try:
                self.on_finish()
            except Exception as e:
                self.log.warning("站点不可用跳过时释放资源/生成摘要失败: %s", e)

            # E10: 站点级不可达不能报 success，显式写 site_unavailable 摘要供汇总 Job 识别
            try:
                import json
                import os
                os.makedirs("logs", exist_ok=True)
                duration_str = self.format_elapsed_time(time.time() - self.start_time) if self.start_time else "0秒"
                summary_data = {
                    "crawler": self.source_name,
                    "status": "site_unavailable",
                    "site_unavailable": True,
                    "circuit_break": False,
                    "circuit_break_reason": "",
                    "failed_categories": [],
                    "failed_category_reasons": {},
                    "completed_categories": [],
                    "total_crawled_pages": 0,
                    "total_failed_pages": 0,
                    "total_failed_items": 0,
                    "total_inserted": 0,
                    "total_skipped": 0,
                    "duration": duration_str,
                }
                summary_path = os.path.join("logs", f"summary_{self.source_name}.json")
                with open(summary_path, "w", encoding="utf-8") as f:
                    json.dump(summary_data, f, ensure_ascii=False, indent=2)
            except Exception as e:
                self.log.warning("写入站点不可用摘要失败: %s", e)
            return
        self.site_unavailable = False
        return super().run(
            is_test=is_test,
            start_page=start_page,
            end_page=end_page,
            max_workers=max_workers,
            **kwargs
        )

    def fetch_list_page(self, page_num):
        """抓取列表页内容"""
        list_url = self.get_list_url(page_num)
        self.log.info("正在访问列表页: %s", list_url)
        _, html_text = self._http_get(list_url, timeout=25)
        return html_text

    def parse_list_page(self, list_page_html, page_num):
        """解析列表页卡片，提取条目信息（包含标题与详情页 URL）"""
        if not list_page_html:
            return []
        
        soup = BeautifulSoup(list_page_html, 'html.parser')
        parsed_items = []
        list_url = self.get_list_url(page_num)
        seen_urls = set()
        
        for header in soup.find_all(['h2', 'h1']):
            a_tag = header.find('a')
            if a_tag:
                href = a_tag.get('href', '')
                if '/download/' in href and href.endswith('.html'):
                    full_url = urljoin(list_url, href)
                    if full_url not in seen_urls:
                        seen_urls.add(full_url)
                        title = a_tag.get_text().strip() or a_tag.get('title', '').strip()
                        if title.endswith(" - 国产BT"):
                            title = title.removesuffix(" - 国产BT").strip()
                        parsed_items.append({
                            'url': full_url,
                            'title': title,
                            'class_name': '视频'
                        })
                        
        return parsed_items



    # _save_pdf 逻辑已抽象到 base_crawler.py 和 utils/pdf_generator.py 中

    def process_sub_page_if_needed(self, raw_item, idx):
        """处理详情页并转换数据与 PDF"""
        sub_url = raw_item['url'] if isinstance(raw_item, dict) else raw_item
        is_existing = False
        _, html_text = self._http_get(sub_url, timeout=25)
        
        if not html_text:
            self.log.error("[-] 子页面 %s 抓取失败", sub_url)
            return False, None
            
        soup = BeautifulSoup(html_text, 'html.parser')
        
        # 1. 解析标题
        title_meta = soup.find('meta', property='og:title')
        if title_meta:
            title = title_meta.get('content', '').strip()
        else:
            title = soup.title.text.strip() if soup.title else "无标题"
        if title.endswith(" - 国产BT"):
            title = title.removesuffix(" - 国产BT").strip()
            
        # 2. 解析发布时间
        pub_time = "Unknown_Date"
        pub_meta = soup.find('meta', property='article:published_time')
        if pub_meta:
            pub_time_val = pub_meta.get('content', '').strip()
            if len(pub_time_val) >= 10:
                pub_time = pub_time_val[:10]
                
        # 3. 解析分类
        category = "视频"
        sec_meta = soup.find('meta', property='article:section')
        if sec_meta:
            category = sec_meta.get('content', '').strip()
            
        # 4. 提取大小与格式
        article = soup.find('article')
        article_text = article.text if article else ""
        
        size = ""
        size_match = re.search(r'[【\[]?(?:影片|文件)大小[】\]]?\s*[:：]\s*([a-zA-Z0-9\.\s]+)', article_text)
        if size_match:
            size = size_match.group(1).strip()
            
        fmt = ""
        fmt_match = re.search(r'[【\[]?(?:影片|文件)格式[】\]]?\s*[:：]\s*([a-zA-Z0-9]+)', article_text)
        if fmt_match:
            fmt = fmt_match.group(1).strip()
            
        # 5. 提取资源下载链接（安全匹配策略）
        download_links = []
        if article:
            for a in article.find_all('a'):
                href = a.get('href', '').strip()
                if not href:
                    continue
                # 详情页常用相对链接，先补全为绝对地址，避免把
                # /xxx.torrent、rlink.php 之类原样写进 resource_link。
                href = urljoin(sub_url, href)
                # rmdown 种子哈希转换
                if 'rmdown.com/link.php' in href:
                    # rmdown 可能返回标准 40 位或带前缀的 42/43 位哈希
                    rm_match = re.search(r'hash=([0-9a-fA-F]{40,43})', href)
                    if rm_match:
                        btih = rm_match.group(1)[-40:].lower()
                        download_links.append(f"magnet:?xt=urn:btih:{btih}")
                # 磁力链接直采（BTIH 同时接受 40 位 hex 与 32 位 Base32）
                elif href.lower().startswith('magnet:'):
                    mag_match = re.search(
                        r'magnet:\?xt=urn:btih:([0-9a-fA-F]{40}|[A-Z2-7]{32})',
                        href, re.IGNORECASE
                    )
                    if mag_match:
                        download_links.append(href)
                # 其他外部种子跳转页
                elif any(domain in href for domain in ['82bt.com', 'rlink.php']) or href.endswith('.torrent'):
                    if 'javascript:' not in href and not any(ad in href for ad in ['t66y.com', 'bitbucket.org', 'chinaurl.github.io', 'madouqu.com', 'taocili.com']):
                        download_links.append(href)
        if not download_links:
            # 备用解析：article 缺失，或 article 内没有扫描到链接时，
            # 从整页锚点兜底（部分模板把下载区放在 </article> 之外）。
            for a in soup.find_all('a'):
                href = a.get('href', '').strip()
                if not href:
                    continue
                href = urljoin(sub_url, href)
                if href.lower().startswith('magnet:'):
                    mag_match = re.search(
                        r'magnet:\?xt=urn:btih:([0-9a-fA-F]{40}|[A-Z2-7]{32})',
                        href, re.IGNORECASE
                    )
                    if mag_match:
                        download_links.append(href)
                elif 'rmdown.com/link.php' in href:
                    rm_match = re.search(r'hash=([0-9a-fA-F]{40,43})', href)
                    if rm_match:
                        btih = rm_match.group(1)[-40:].lower()
                        download_links.append(f"magnet:?xt=urn:btih:{btih}")

        if download_links:
            # M18：选择磁力时同样忽略大小写，兼容大写 MAGNET: 链接。
            magnet_links = [l for l in download_links if l.lower().startswith('magnet:')]
            if magnet_links:
                resource_link = magnet_links[0]
            else:
                resource_link = download_links[0]
        else:
            resource_link = ""
            self.log.warning("[%s] 未找到下载链接，跳过该条记录（避免入库空链接）", idx)
            return False, None
            
        self.log.info("[%s] ✅ 抓取成功: %s | 时间: %s | 大小: %s | 链接: %s...", idx, title[:40], pub_time, size, resource_link[:40])

        # === 提前去重：在 PDF 生成前检查磁力链接是否已存在 ===
        if self.check_resource_link and resource_link:
            existing_links = self.db_manager.filter_existing_resource_links([resource_link])
            if resource_link in existing_links:
                self.log.info("[%s] 磁力链接已存在，跳过 PDF 生成: %s...", idx, resource_link[:60])
                data = self.clean_common_metadata(
                    title=title,
                    date_str=pub_time,
                    resource_link=resource_link,
                    category=category,
                    url=sub_url,
                    pdf_path=''
                )
                # 正则未匹配时 size/fmt 为空串，不能覆盖 clean_common_metadata 已从标题解析出的值
                if size:
                    data['size'] = size
                if fmt:
                    data['resource_format'] = fmt
                data['source'] = self.source_name
                return True, data

        # 6. 生成并渲染 PDF 文件（直接保存原网页，测试模式跳过，番号/日语过滤跳过）
        pdf_path = ''
        if (self.skip_fanhao and has_fanhao(title)) or (self.skip_japanese and is_japanese(title)):
            self.log.info("[%s] 详情页标题命中番号/日语过滤，跳过 PDF 生成: %s", idx, title[:40])
        elif not self.is_test and (article or download_links):
            pdf_path = self.retry_generate_pdf(sub_url, pub_time, title, no_proxy_last=True)
            
        # 7. 调用通用清洗逻辑
        data = self.clean_common_metadata(
            title=title,
            date_str=pub_time,
            resource_link=resource_link,
            category=category,
            url=sub_url,
            pdf_path=pdf_path
        )
        
        # 覆盖精细匹配的字段（仅在详情页确实解析到值时覆盖，避免冲掉标题解析结果）
        if size:
            data['size'] = size
        if fmt:
            data['resource_format'] = fmt
        data['source'] = self.source_name
        
        return is_existing, data
