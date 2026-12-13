import os
import re
import json
import time
import csv
import random
import threading
from dataclasses import dataclass, field
from typing import List, Optional, Dict
from utils.pdf_generator import PDFGenerator, PDFRenderConfig
from utils.date_parser import parse_date
from utils.metadata_parser import parse_title, parse_link_metadata, parse_pikpak_link
from utils.lang_filter import is_japanese, batch_is_japanese
from utils.fanhao_filter import has_fanhao, batch_has_fanhao
from utils.logger import get_logger, get_source_logger
from config import USER_AGENTS
from curl_cffi import requests

logger = get_logger(__name__)

_RETRY_CSV_LOCK = threading.Lock()
_RETRY_CSV_PATH = os.path.join("logs", "resource_retry_stats.csv")


def _safe_format_url_template(template, base, cat="{cat}", page="{page}", positional_order=None):
    """安全格式化列表 URL 模板，兼容命名/位置占位符与未知占位符。

    CrawlConfig 阶段希望把 {base} 固化、保留 {cat}/{page}；运行阶段则把三者都替换成实际值。
    positional_order 用于指定纯位置占位符 {} 的填充顺序。
    """
    if not template:
        return ""
    try:
        return template.format(base=base, cat=cat, page=page)
    except (KeyError, ValueError, IndexError):
        pass

    result = template
    for placeholder, value in (("{base}", base), ("{cat}", cat), ("{page}", page)):
        result = result.replace(placeholder, str(value))

    if positional_order is None:
        positional_order = ("cat", "page") if "{base}" in template else ("base", "cat", "page")
    values = {"base": base, "cat": cat, "page": page}
    for key in positional_order:
        if "{}" not in result:
            break
        result = result.replace("{}", str(values[key]), 1)
    return result


def record_resource_retry(source_name: str, title: str, url: str, attempts: int, retry_count: int, status: str, saved_path: str = ""):
    """单独记录每条资源抓取/PDF生成的重试统计数据到 CSV 文件"""
    try:
        os.makedirs("logs", exist_ok=True)

        with _RETRY_CSV_LOCK:
            # 存在性判断必须放在锁内：放锁外时多线程可同时判 False 并各写一行表头
            file_exists = os.path.isfile(_RETRY_CSV_PATH)
            with open(_RETRY_CSV_PATH, mode="a", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                if not file_exists:
                    writer.writerow([
                        "timestamp", "source", "title", "url", 
                        "attempts", "retry_count", "status", "saved_path"
                    ])
                now_str = time.strftime("%Y-%m-%d %H:%M:%S")
                writer.writerow([
                    now_str, source_name, title, url, 
                    attempts, retry_count, status, saved_path
                ])
    except Exception as e:
        logger.warning("写入重试统计文件失败: %s", e)



@dataclass
class CrawlConfig:
    """爬虫配置数据类，替代零散的类属性

    为 DecryptSiteBaseCrawler 及其子类提供统一配置入口。
    初始化后可通过 config.domains / config.base_domain 等访问派生属性。
    """
    source_name: str
    categories: List[str] = field(default_factory=list)
    initial_domains: List[str] = field(default_factory=list)
    main_domain: str = ""
    domain_pattern: str = r'([a-z0-9]{2,10}\.\d{5,7}\.[a-z]{2,4})'
    list_url_template: str = "{base}/list.php?class={cat}&page={page}"
    check_resource_link: bool = True
    max_consecutive_existing: Optional[int] = 15

    # ---- 派生属性（由 init 后调用 build() 生成） ----
    domains: List[str] = field(init=False)
    base_domain: str = field(init=False)
    base_list_url: str = field(init=False)

    def __post_init__(self):
        self.domains = list(self.initial_domains)
        if self.domains:
            self.base_domain = f"https://{self.domains[0]}"
        elif self.main_domain:
            self.base_domain = self.main_domain
        else:
            self.base_domain = ""
        self.base_list_url = _safe_format_url_template(
            self.list_url_template, self.base_domain, "{cat}", "{page}"
        )


class BaseCrawler:
    max_retries = 3
    max_pdf_retries = 3

    def __init__(self, db_manager, source_name):
        self.db_manager = db_manager
        self.source_name = source_name
        self.log = get_source_logger(__name__, source_name)
        self.max_consecutive_existing = 20
        self.max_consecutive_duplicate_pages = None
        self.max_consecutive_failed_pages = 5  # 连续5页抓取失败或无有效数据时触发熔断
        self.circuit_breaker_tripped = False
        self.circuit_breaker_reason = ""
        self.failed_categories: List[str] = []  # 记录连续失败跳过的子板块
        self.failed_category_reasons: Dict[str, str] = {}  # 板块 -> 失败原因类型: network(网络请求失败/超时) / empty_parse(页面解析为空)
        self.completed_categories: List[str] = []  # 记录正常完成的子板块
        self.category_retry_cooldown = 60  # 板块级补救重试前的冷却秒数
        self.total_inserted_count = 0
        self.total_skipped_count = 0
        self.total_failed_pages = 0
        self.total_failed_items = 0  # 详情页抓取失败条目数（区别于整页失败）
        self.total_crawled_pages = 0
        self.check_resource_link = False  # 是否额外检查 resource_link（磁力链接）去重，子类按需开启
        self.skip_japanese = True  # 是否跳过日语标题
        self.skip_fanhao = True  # 是否跳过包含番号的标题（在语言过滤之后执行）
        self.is_test = False
        self.quiet = False  # 静音模式，在 run() 中可被覆盖
        self.no_pdf = False  # 无 PDF 模式，在 run() 中可被覆盖
        self.max_retries = getattr(self.__class__, 'max_retries', 3)
        self.max_pdf_retries = getattr(self.__class__, 'max_pdf_retries', 3)
        self.start_time = None
        # E4: 被过滤 URL 暂存区，须在事务 commit 成功后统一写入去重库；rollback 时丢弃，避免永久漏抓
        self._pending_filtered_urls: List[str] = []
        self._pending_filtered_urls_lock = threading.Lock()

    def format_elapsed_time(self, elapsed_seconds: float) -> str:
        """将已用秒数格式化为人类可读的字符串 (例: 5秒, 2分15秒, 1小时05分20秒)"""
        seconds = max(0, int(elapsed_seconds))
        if seconds < 60:
            return f"{seconds}秒"
        minutes = seconds // 60
        rem_sec = seconds % 60
        if minutes < 60:
            return f"{minutes}分{rem_sec:02d}秒"
        hours = minutes // 60
        rem_min = minutes % 60
        return f"{hours}小时{rem_min:02d}分{rem_sec:02d}秒"

    def _build_headers(self, referer=None):
        """构造完整的浏览器请求头，模拟真实浏览器行为"""
        ua = random.choice(USER_AGENTS)
        headers = {
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate, br",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-User": "?1",
            "Cache-Control": "max-age=0",
        }
        if referer:
            headers["Referer"] = referer
        else:
            base = getattr(self, 'base_domain', None) or getattr(self, 'base_url', None) or ""
            headers["Referer"] = base + "/"
        return headers

    def _report_proxy_failure(self, proxies, manager=None, source=None):
        """上报代理失败：遍历 http/https 等全部代理值，避免坏 https 代理长期滞留在池中。"""
        if not proxies or not manager:
            return
        proxy_values = proxies.values() if isinstance(proxies, dict) else (proxies,)
        seen = set()
        for proxy_url in proxy_values:
            if not proxy_url or proxy_url in seen:
                continue
            seen.add(proxy_url)
            try:
                manager.report_failure(proxy_url, source=source or self.source_name)
            except Exception as e:
                self.log.warning("上报代理失败时出错: %s", e)

    def _http_get(self, url, timeout=20, impersonate="chrome120", no_proxy_last=True):
        """通用 HTTP GET 请求，根据 self.max_retries 重试，支持代理自动切换、失败上报与末次直连降级兜底"""
        from config import get_effective_proxy, is_proxy_manager_enabled, get_crawler_proxy
        from utils.proxy_manager import get_proxy_manager

        # 预先获取代理管理器实例
        proxy_manager = get_proxy_manager() if is_proxy_manager_enabled() else None
        max_retries = getattr(self, 'max_retries', 3)
        # 分离连接超时与读取超时，防止死代理建立 TCP 连接卡死 20 秒
        req_timeout = (4.0, timeout) if isinstance(timeout, (int, float)) else timeout

        fixed_proxy = get_crawler_proxy()

        for attempt in range(1, max_retries + 1):
            proxies = None
            # 若配置了固定代理 (fixed_proxy)，则严格尊重用户强制代理设定；
            # 若未配置固定代理（即使用免费代理池或默认直连），且开启了 no_proxy_last，在最后一次尝试时切换为直连兜底
            use_direct = no_proxy_last and (attempt == max_retries) and not fixed_proxy
            if use_direct and attempt > 1:
                self.log.warning("[HTTP-GET] ⚠️ 第 %s/%s 次尝试: 前 %s 次代理请求均失败，切换直连兜底: %s", attempt, max_retries, attempt - 1, url)

            try:
                ua = random.choice(USER_AGENTS)
                headers = {"User-Agent": ua}
                if not use_direct:
                    proxies = get_effective_proxy(source=self.source_name)

                r = requests.get(url, headers=headers, impersonate=impersonate, timeout=req_timeout, proxies=proxies)
                # 可疑项修复：尊重响应头/站点实际编码，仅对 ISO-8859-1 这类 curl_cffi 默认
                # 占位编码做 apparent_encoding 探测，避免 GBK/Big5 站点被强制 UTF-8 解码成乱码。
                encoding = getattr(r, 'encoding', None)
                if not encoding or encoding.lower() in ('iso-8859-1', 'latin-1'):
                    encoding = getattr(r, 'apparent_encoding', None) or 'utf-8'
                r.encoding = encoding
                if r.status_code == 200:
                    return r.url, r.text
                else:
                    self.log.error("HTTP 请求失败 (%s) [第 %s/%s 次尝试]: 状态码 %s", url, attempt, max_retries, r.status_code)
                    if r.status_code in (403, 407, 502, 503, 504) and proxies and proxy_manager:
                        self._report_proxy_failure(proxies, proxy_manager)
            except Exception as e:
                self.log.error("HTTP 请求异常 (%s) [第 %s/%s 次尝试]: %s", url, attempt, max_retries, e)
                if proxies and proxy_manager:
                    self._report_proxy_failure(proxies, proxy_manager)

            if attempt < max_retries:
                time.sleep(random.uniform(0.5, 1.5))

        return url, None

    def _check_circuit_breaker(self, consecutive_failed_pages: int, page_num: int, class_name: Optional[str] = None, is_multi_category: bool = False, fail_type: str = "unknown") -> bool:
        """检查并触发连续失败熔断机制或多板块级隔离跳过

        fail_type: 本次触发熔断的失败原因类型
            - "network": 列表页网络请求失败/超时 (fetch_list_page 返回空)
            - "empty_parse": 页面抓取成功但解析不到有效条目
        """
        if self.max_consecutive_failed_pages is not None and consecutive_failed_pages >= self.max_consecutive_failed_pages:
            section_info = f"板块: {class_name}, " if class_name else ""
            if fail_type == "network":
                reason = f"连续 {consecutive_failed_pages} 页列表页网络请求失败或超时 (在 {section_info}第 {page_num} 页触发)"
            elif fail_type == "empty_parse":
                reason = f"连续 {consecutive_failed_pages} 页未提取到有效条目，页面可能为空或结构变更 (在 {section_info}第 {page_num} 页触发)"
            else:
                reason = f"连续 {consecutive_failed_pages} 页未提取到有效项或网络超时 (在 {section_info}第 {page_num} 页触发)"

            # 多板块爬虫：若为多板块任务中的子板块连续失败，进行板块级故障隔离，记录并跳过该板块，避免直接杀死整个爬虫任务
            if is_multi_category and class_name:
                if class_name not in self.failed_categories:
                    self.failed_categories.append(class_name)
                self.failed_category_reasons[class_name] = fail_type
                self.log.warning("\n" + "=" * 60)
                self.log.warning("⚠️ [板块连续失败跳过] 爬虫 [%s] %s，已跳过当前板块 [%s]，继续后续任务！", self.source_name, reason, class_name)
                self.log.warning("=" * 60)
                print(f"::warning title=板块抓取失败跳过 [{self.source_name}]::[{self.source_name}] {reason}，已跳过板块 [{class_name}]", flush=True)
                return True

            # 单板块爬虫或全局熔断
            self.circuit_breaker_tripped = True
            self.circuit_breaker_reason = reason
            self.log.critical("\n" + "=" * 60)
            self.log.critical("🚨 [爬虫熔断触发] 爬虫 [%s] %s，已强制终止爬取！", self.source_name, reason)
            self.log.critical("=" * 60)
            print(f"::error title=爬虫熔断报警 [{self.source_name}]::[{self.source_name}] {reason}，已触发熔断终止！", flush=True)
            return True
        return False

    def _write_crawler_summary(self):
        """保存爬虫运行摘要 JSON 并供汇总 Job 使用"""
        os.makedirs("logs", exist_ok=True)
        duration_str = self.format_elapsed_time(time.time() - self.start_time) if self.start_time else "0秒"
        
        status = "success"
        if self.circuit_breaker_tripped:
            status = "circuit_break"
        elif self.failed_categories:
            status = "partial_success"
        elif self.total_inserted_count == 0 and (self.total_failed_pages > 0 or self.total_failed_items > 0):
            # 失败页数未达到熔断阈值（如单板块爬虫总页数不足 5 页），
            # 或只是详情页全部失败时，也不能把零入库运行误报为 success。
            status = "failed"

        summary_data = {
            "crawler": self.source_name,
            "status": status,
            "circuit_break": self.circuit_breaker_tripped,
            "circuit_break_reason": self.circuit_breaker_reason,
            "failed_categories": self.failed_categories,
            "failed_category_reasons": self.failed_category_reasons,
            "completed_categories": self.completed_categories,
            "total_crawled_pages": self.total_crawled_pages,
            "total_failed_pages": self.total_failed_pages,
            "total_failed_items": self.total_failed_items,
            "total_inserted": self.total_inserted_count,
            "total_skipped": self.total_skipped_count,
            "duration": duration_str
        }
        summary_path = os.path.join("logs", f"summary_{self.source_name}.json")
        try:
            with open(summary_path, "w", encoding="utf-8") as f:
                json.dump(summary_data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            self.log.warning("保存爬虫运行摘要 JSON 失败: %s", e)

    def on_start(self):
        """生命周期钩子：爬网开始前（子类可选覆盖）"""
        pass

    def on_finish(self):
        """生命周期钩子：爬网结束后（子类可选覆盖）"""
        self._write_crawler_summary()

    def _format_list_url(self, category, page_num):
        """安全格式化列表页 URL，兼容命名占位符 {cat}/{page}、位置占位符 {} 以及 {base}"""
        url = getattr(self, "base_list_url", "")
        if not url:
            return ""
        return _safe_format_url_template(
            url, getattr(self, "base_domain", ""), category, page_num,
            positional_order=("cat", "page")
        )

    def fetch_list_page(self, page_num):
        """抓取列表页内容，返回原始页面内容或对象"""
        raise NotImplementedError("子类必须实现 fetch_list_page 方法")

    def parse_list_page(self, list_page_content, page_num):
        """解析列表页内容，返回原始 item 字典列表"""
        raise NotImplementedError("子类必须实现 parse_list_page 方法")

    def process_sub_page_if_needed(self, raw_item, idx):
        """
        若需要访问子页面（如 seju），可在这里具体实现。
        若不需要（如 u3c3），直接返回 raw_item 或处理好的数据。
        返回值格式要求:
            (is_existing_in_db, processed_item_data)
            - is_existing_in_db: bool，指示此记录在数据库中是否已存在
            - processed_item_data: dict，最终结构化完毕的数据。如果发生错误或被过滤，可返回 None
        """
        raise NotImplementedError("子类必须实现 process_sub_page_if_needed 方法")

    def clean_common_metadata(self, title, date_str, resource_link, category, url, pikpak_link=None, pdf_path=''):
        """通用的数据清洗与结构化逻辑"""
        # 解析发布日期
        _, publish_date = parse_date(date_str)
        
        # 提取标题元数据
        size_val, res_format = parse_title(title)
        
        # 提取链接元数据
        link_size, link_format = parse_link_metadata(resource_link)
        
        if not size_val:
            size_val = link_size
        if not res_format:
            res_format = link_format
            
        # 提取 PikPak 链接
        real_pikpak = pikpak_link
        if not real_pikpak and resource_link:
            real_pikpak = parse_pikpak_link(resource_link)
            
        return {
            'title': title,
            'publish_time': publish_date,
            'category': category,
            'resource_link': resource_link,
            'pikpak_link': real_pikpak,
            'size': size_val,
            'resource_format': res_format,
            'link_type': '',  # 默认留空
            'url': url,
            'pdf_path': pdf_path,
            'source': self.source_name
        }

    def _is_japanese_title(self, raw_item):
        """
        检查 raw_item 中的标题是否为日语。
        如果 skip_japanese 为 False 或 raw_item 中没有 title 字段，返回 False。
        """
        if not self.skip_japanese:
            return False
        title = None
        if isinstance(raw_item, dict):
            title = raw_item.get('title', '')
        elif isinstance(raw_item, str):
            return False  # 纯字符串(如 URL)无法检测
        if not title:
            return False
        return is_japanese(title)

    def _run_test_mode(self, start_page):
        """测试模式：抓取第一页前 5 条并输出，不入库"""
        if not hasattr(self, 'start_time') or self.start_time is None:
            self.start_time = time.time()
        elapsed_str = self.format_elapsed_time(time.time() - self.start_time)
        self.log.info("【测试模式】正在抓取第一页以提供测试数据 (已用时: %s)...", elapsed_str)
        list_content = self.fetch_list_page(start_page)
        if not list_content:
            self.log.error("抓取列表页测试数据失败。")
            return

        raw_items = self.parse_list_page(list_content, start_page)
        self.log.info("列表页解析完成，共找到 %s 条记录。", len(raw_items))

        test_items = raw_items[:5]
        self.log.info("\n================ 进行前 5 条数据测试 ================")
        for idx, raw_item in enumerate(test_items, 1):
            res = self.process_sub_page_if_needed(raw_item, idx)
            if not res:
                self.log.info("[%s] 提取测试失败", idx)
                continue
            is_existing, data = res
            if data:
                self.log.info("[%s] 状态 (已存在数据库: %s)", idx, is_existing)
                self.log.info("    - title (标题): %s", data['title'])
                self.log.info("    - publish_time (发布时间): %s", data['publish_time'])
                self.log.info("    - category (分类): %s", data['category'])
                self.log.info("    - resource_link (资源链接): %s...", data['resource_link'][:80])
                self.log.info("    - pikpak_link (PikPak): %s", data['pikpak_link'])
                self.log.info("    - size (大小): %s", data['size'])
                self.log.info("    - resource_format (格式): %s", data['resource_format'])
                self.log.info("    - url (链接): %s", data['url'])
                self.log.info("    - pdf_path (PDF): %s", data['pdf_path'])
                print("-" * 80)
        self.log.info("测试完毕。")

    def _save_page_state(self, class_name, page_num, completed=False):
        """保存当前爬取进度到数据库（断点续爬）"""
        try:
            self.db_manager.save_crawl_state(self.source_name, class_name, page_num, completed=completed)
        except Exception as e:
            self.log.warning("保存爬虫断点状态失败: %s", e)

    def _filter_new_items(self, raw_items, existing_urls, consecutive_count):
        """URL级去重过滤 — 分离自 _crawl_pages 的过滤逻辑
        
        Args:
            raw_items: 解析后的原始项列表
            existing_urls: 已存在于数据库中的 URL 集合
            consecutive_count: 当前连续已存在计数
            
        Returns:
            (items_to_process, skipped_count, consecutive_count, early_stop_triggered)
        """
        items_to_process = []
        skipped_count = 0
        early_stop_triggered = False

        # 批量日语预过滤：先收集所有标题，一次性调用 batch_is_japanese
        if self.skip_japanese:
            titles = [
                raw_item.get('title', '') if isinstance(raw_item, dict) else ''
                for raw_item in raw_items
            ]
            is_jp_results = batch_is_japanese(titles)
        else:
            is_jp_results = [False] * len(raw_items)

        # 批量番号预过滤：在语言过滤之后进行
        if self.skip_fanhao:
            titles = [
                raw_item.get('title', '') if isinstance(raw_item, dict) else ''
                for raw_item in raw_items
            ]
            is_fh_results = batch_has_fanhao(titles)
        else:
            is_fh_results = [False] * len(raw_items)

        for idx, raw_item in enumerate(raw_items, 1):
            url = raw_item if isinstance(raw_item, str) else raw_item.get('url')
            
            # 过滤空 URL，避免 None in existing_urls 永远返回 False 导致重复数据
            if not url:
                continue
                
            is_existing = url in existing_urls

            # 日语标题预过滤（使用批量检测结果）
            if not is_existing and is_jp_results[idx - 1]:
                self._stage_filtered_urls([url])
                if not self.quiet:
                    title_preview = (raw_item.get('title', '') if isinstance(raw_item, dict) else str(raw_item))[:40]
                    self.log.info("[%s] 标题检测为日语，跳过: %s", idx, title_preview)
                consecutive_count = 0
                continue

            # 番号预过滤（在语言过滤之后进行）
            if not is_existing and self.skip_fanhao and is_fh_results[idx - 1]:
                self._stage_filtered_urls([url])
                if not self.quiet:
                    title_preview = (raw_item.get('title', '') if isinstance(raw_item, dict) else str(raw_item))[:40]
                    self.log.info("[%s] 标题检测包含番号，跳过: %s", idx, title_preview)
                consecutive_count = 0
                continue

            if is_existing:
                skipped_count += 1
                if self.max_consecutive_existing is not None:
                    consecutive_count += 1
                    if not self.quiet:
                        self.log.info("[%s] 网址已存在数据库中，跳过抓取: %s", idx, url)
                        self.log.info("[*] 连续发现已存在数据: %s/%s", consecutive_count, self.max_consecutive_existing)
                    if consecutive_count >= self.max_consecutive_existing and not early_stop_triggered:
                        self.log.info("\n[触发停止条件] 连续 %s 条数据已存在，当前页处理完后停止后续翻页！", self.max_consecutive_existing)
                        early_stop_triggered = True
                else:
                    if not self.quiet:
                        self.log.info("[%s] 网址已存在数据库中，跳过抓取: %s", idx, url)
            else:
                items_to_process.append((idx, raw_item))
                consecutive_count = 0

        return items_to_process, skipped_count, consecutive_count, early_stop_triggered

    def _check_consecutive_subpage_stop(self, idx, is_existing, consecutive_subpage_count):
        """检查子页面级连续已存在计数，返回 (new_count, should_stop)"""
        if self.max_consecutive_existing is None:
            return 0, False
        if not is_existing:
            return 0, False
        consecutive_subpage_count += 1
        if not self.quiet:
            self.log.info("[%s] 子页面级去重跳过: 连续已存在计数: %s/%s",
                        idx, consecutive_subpage_count, self.max_consecutive_existing)
        should_stop = consecutive_subpage_count >= self.max_consecutive_existing
        return consecutive_subpage_count, should_stop

    def _process_items_concurrently(self, items_to_process, max_workers, consecutive_subpage_count):
        """并发处理子页面 — 分离自 _crawl_pages 的并发处理逻辑
        
        使用预分配 dict 按 idx 索引，避免排序开销。
        
        Args:
            items_to_process: 待处理项列表 [(idx, raw_item), ...]
            max_workers: 最大并发线程数
            consecutive_subpage_count: 当前子页面级连续已存在计数
            
        Returns:
            (results_dict, consecutive_subpage_count, early_stop_triggered)
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        from utils.browser_factory import browser_factory
        results_dict = {}
        early_stop_triggered = False
        # 必须在进入线程池前初始化：线程池创建/提交失败时 finally 之后的
        # 结果收集与返回仍会引用该变量，否则抛 UnboundLocalError 掩盖原始异常。
        failed_items = []

        def _run_with_cleanup(raw_item, idx):
            """在工作线程自身内执行并处理资源，确保资源在其创建线程内释放。"""
            try:
                return self.process_sub_page_if_needed(raw_item, idx)
            finally:
                # N2 修复：原实现在线程池 finally 中提交 max_workers*2 个
                # destroy_thread_resources 任务，由哪个 worker 领取不确定，
                # 部分线程资源残留；且每次调用都会新建 ThreadPoolExecutor，
                # worker 线程不跨页复用，保留 browser 无实际收益。改为由工作
                # 线程在自身 finally 中清理，彻底消除残留。
                try:
                    browser_factory.destroy_thread_resources()
                except Exception as e:
                    self.log.warning("工作单元清理浏览器资源失败: %s", e)

        try:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_idx = {
                    executor.submit(_run_with_cleanup, raw_item, idx): idx
                    for idx, raw_item in items_to_process
                }

                # 预分配 dict，按 idx 索引，避免后续排序
                collected_results = {idx: None for idx, _ in items_to_process}
                try:
                    for future in as_completed(future_to_idx):
                        idx = future_to_idx[future]
                        try:
                            res = future.result()
                            if res:
                                collected_results[idx] = res
                        except Exception as e:
                            self.log.error("线程处理索引为 [%s] 的项目时发生异常: %s", idx, e)
                finally:
                    # N2 修复：清理已前移到 _run_with_cleanup 的工作单元 finally，
                    # 不再向线程池批量提交 destroy_thread_resources（分配不确定、
                    # 部分 worker 资源残留）。此处仅保留结构兼容。
                    pass

                # 按预分配顺序遍历（Python 3.7+ 保持插入顺序），无需排序
                for idx, raw_item in items_to_process:
                    res = collected_results.get(idx)
                    if res is None:
                        # M27: 失败项打断连续已存在链，避免提前早停漏抓新资源
                        consecutive_subpage_count = 0
                        failed_items.append(raw_item)
                        continue
                    is_existing, data = res
                    consecutive_subpage_count, should_stop = self._check_consecutive_subpage_stop(
                        idx, is_existing, consecutive_subpage_count
                    )
                    if should_stop:
                        early_stop_triggered = True
                    if data:
                        results_dict[idx] = data
                    elif not is_existing:
                        # M27: 无有效数据且非已存在的失败项同样重置连续计数
                        consecutive_subpage_count = 0
                        failed_items.append(raw_item)

                self.log.info("正在关闭线程池...")
        finally:
            # 工作线程已在自己的上下文中完成清理，主线程无需也无法跨线程清理
            pass

        if early_stop_triggered:
            self.log.warning("子页面级去重触发早停标记，已完成的结果将继续入库。")

        return results_dict, consecutive_subpage_count, early_stop_triggered, failed_items

    def _stage_filtered_urls(self, urls):
        """将本轮被标题/番号等前置规则过滤的 URL 暂存，等待事务成功后统一标记。"""
        valid_urls = [url for url in (urls or []) if url]
        if not valid_urls:
            return
        with self._pending_filtered_urls_lock:
            self._pending_filtered_urls.extend(valid_urls)

    def _flush_pending_filtered_urls(self):
        """E4: 事务 commit 成功后，将暂存的被过滤 URL 统一写入去重库并清空暂存区。

        去重标记（DynamoDB）不参与本地事务 rollback，必须在确认 commit 成功后才写入，
        否则 rollback 后这些 URL 会被永久标记为已处理，导致 resume 永久漏抓。
        """
        with self._pending_filtered_urls_lock:
            urls = list(self._pending_filtered_urls)
        if not urls:
            return
        try:
            self.db_manager.mark_urls_processed(urls, source=self.source_name)
        except Exception as e:
            # 标记失败时保留暂存 URL，下次 commit 成功后重试，避免 URL 永久丢失。
            self.log.warning("标记被过滤 URL 到去重库失败: %s", e)
            return
        with self._pending_filtered_urls_lock:
            for url in urls:
                try:
                    self._pending_filtered_urls.remove(url)
                except ValueError:
                    pass

    def _discard_pending_filtered_urls(self):
        """E4: rollback 时丢弃暂存的被过滤 URL，使其下次可被重新抓取。"""
        with self._pending_filtered_urls_lock:
            self._pending_filtered_urls.clear()

    def _commit_and_flush_filtered_urls(self):
        """提交当前事务并刷新已暂存的过滤 URL，避免早停/空页路径漏写去重标记。"""
        self.db_manager.commit()
        self._flush_pending_filtered_urls()

    def _write_results_to_db(self, results, consecutive_count):
        """写入结果到数据库并更新计数 — 分离自 _crawl_pages 的写入逻辑
        
        Args:
            results: 待写入的结构化数据列表
            consecutive_count: 当前连续已存在计数
            
        Returns:
            (inserted_count, skipped_count, consecutive_count, early_stop_triggered)
        """
        inserted_count = 0
        skipped_count = 0
        early_stop_triggered = False
        resource_link_skipped = 0

        filtered_out_urls = []

        # 日语标题后置过滤（批量检测）
        if self.skip_japanese:
            titles = [d.get('title', '') for d in results]
            is_jp_results = batch_is_japanese(titles)
            filtered_jp = []
            jp_skipped = 0
            for d, is_jp in zip(results, is_jp_results):
                if is_jp:
                    jp_skipped += 1
                    if d.get('url'):
                        filtered_out_urls.append(d.get('url'))
                    if not self.quiet:
                        self.log.info("[*] 结果标题检测为日语，过滤: %s", d.get('title', '')[:40])
                else:
                    filtered_jp.append(d)
            if jp_skipped > 0:
                self.log.info("[*] 日语标题后置过滤掉 %s 条", jp_skipped)
            results = filtered_jp

        # 番号后置过滤（在语言过滤之后进行）
        if self.skip_fanhao:
            titles = [d.get('title', '') for d in results]
            is_fh_results = batch_has_fanhao(titles)
            filtered_fh = []
            fh_skipped = 0
            for d, is_fh in zip(results, is_fh_results):
                if is_fh:
                    fh_skipped += 1
                    if d.get('url'):
                        filtered_out_urls.append(d.get('url'))
                    if not self.quiet:
                        self.log.info("[*] 结果标题检测包含番号，过滤: %s", d.get('title', '')[:40])
                else:
                    filtered_fh.append(d)
            if fh_skipped > 0:
                self.log.info("[*] 番号后置过滤掉 %s 条", fh_skipped)
            results = filtered_fh

        # 磁力链接二次去重
        if self.check_resource_link:
            resource_links = [d.get('resource_link') for d in results]
            existing_links = self.db_manager.filter_existing_resource_links(resource_links)
            filtered_results = []
            seen_links = set()
            for d in results:
                link = d.get('resource_link', '')
                if link and (link in existing_links or link in seen_links):
                    resource_link_skipped += 1
                    if d.get('url'):
                        filtered_out_urls.append(d.get('url'))
                    if not self.quiet:
                        self.log.info("[*] 磁力链接已存在数据库中，跳过: %s...", link[:60])
                else:
                    if link:
                        seen_links.add(link)
                    filtered_results.append(d)
            if resource_link_skipped > 0:
                self.log.info("[*] 磁力链接去重过滤掉 %s 条", resource_link_skipped)
            results = filtered_results

        # E4: 被过滤/跳过的数据的 URL 先暂存，等外层事务 commit 成功后统一标记到去重库。
        # DynamoDB 去重标记不参与本地事务 rollback，若在 commit 前写入，rollback 后会导致永久漏抓。
        if filtered_out_urls:
            with self._pending_filtered_urls_lock:
                self._pending_filtered_urls.extend(filtered_out_urls)

        self.log.info("[*] 正在批量写入 %s 条新纪录到数据库...", len(results))
        if results:
            inserted_count, skipped_count = self.db_manager.insert_resources_batch(results)
            if inserted_count > 0:
                consecutive_count = 0
            elif skipped_count > 0:
                if self.max_consecutive_existing is not None:
                    consecutive_count += skipped_count
                    if not self.quiet:
                        self.log.info("[*] 批量写入跳过 %s 条已存在数据，连续已存在计数: %s/%s", skipped_count, consecutive_count, self.max_consecutive_existing)
                    if consecutive_count >= self.max_consecutive_existing:
                        early_stop_triggered = True
        else:
            # 当整批数据都被过滤/跳过时，只有磁力链接重复属于「已存在」，
            # 语言/番号过滤不能累加连续已存在计数，否则会误触发早停。
            if filtered_out_urls:
                skipped_count = len(filtered_out_urls)
                if self.max_consecutive_existing is not None and resource_link_skipped > 0:
                    consecutive_count += resource_link_skipped
                    if not self.quiet:
                        self.log.info("[*] 磁力链接重复 %s 条，连续已存在计数: %s/%s", resource_link_skipped, consecutive_count, self.max_consecutive_existing)
                    if consecutive_count >= self.max_consecutive_existing:
                        early_stop_triggered = True

        return inserted_count, skipped_count, consecutive_count, early_stop_triggered

    def _check_early_stop_condition(self, consecutive_count, consecutive_subpage_count):
        """检查是否触发早停条件（连续已存在数据超过阈值）
        
        Args:
            consecutive_count: URL 级连续已存在计数
            consecutive_subpage_count: 子页面级连续已存在计数
            
        Returns:
            是否应早停
        """
        if self.max_consecutive_existing is None:
            return False
        return max(consecutive_count, consecutive_subpage_count) >= self.max_consecutive_existing

    def _retry_category_failed_items(self, failed_list_pages, failed_subpage_items, max_workers, class_name=None):
        """板块结束时的末尾补救重试：对跳过的列表页与抓取失败的资源子页面再重试一次"""
        if self.circuit_breaker_tripped:
            self.log.warning("[*] 已触发熔断，跳过板块末尾补救重试，避免继续空转请求。")
            return list(failed_list_pages), list(failed_subpage_items)
        cat_label = f"[{class_name}]" if class_name else f"[{self.source_name}]"
        
        # 1. 过滤已存在的资源项（避免重复抓取）
        if failed_subpage_items:
            urls_to_check = [item if isinstance(item, str) else item.get('url') for item in failed_subpage_items]
            existing_urls = self.db_manager.filter_existing_urls(urls_to_check, source=self.source_name)
            failed_subpage_items = [item for item in failed_subpage_items if (item if isinstance(item, str) else item.get('url')) not in existing_urls]

        if not failed_list_pages and not failed_subpage_items:
            return [], []

        remaining_subpages = []
        from config import is_local_mode
        is_gha = not is_local_mode()

        if is_gha:
            print(f"::group::{cat_label} 板块结束：开始末尾失败补救重试 (跳过列表页: {len(failed_list_pages)}, 失败资源: {len(failed_subpage_items)})", flush=True)
        else:
            self.log.info("\n%s ================= 板块结束：开始末尾失败补救重试 =================", cat_label)

        if failed_list_pages:
            self.log.info("%s 待重试的跳过列表页: %s (共 %s 页)", cat_label, failed_list_pages, len(failed_list_pages))
        if failed_subpage_items:
            self.log.info("%s 待重试的失败资源页面: %s 条", cat_label, len(failed_subpage_items))

        # A. 列表页补救重试
        retried_list_pages = list(failed_list_pages)
        for page_num in retried_list_pages:
            self.log.info("%s 正在补救重试列表页: 第 %s 页...", cat_label, page_num)
            try:
                list_content = self.fetch_list_page(page_num)
                if not list_content:
                    self.log.warning("%s 补救重试列表页第 %s 页依然失败 (获取为空)", cat_label, page_num)
                    continue
                raw_items = self.parse_list_page(list_content, page_num)
                if not raw_items:
                    self.log.warning("%s 补救重试列表页第 %s 页依然解析为空", cat_label, page_num)
                    continue
                
                urls_to_check = [r if isinstance(r, str) else r.get('url') for r in raw_items]
                existing_urls = self.db_manager.filter_existing_urls(urls_to_check, source=self.source_name)
                items_to_proc, sk_cnt, _, _ = self._filter_new_items(raw_items, existing_urls, consecutive_count=0)
                if not items_to_proc:
                    self.log.info("%s 补救重试列表页第 %s 页所有项已存在，跳过", cat_label, page_num)
                    if page_num in failed_list_pages:
                        failed_list_pages.remove(page_num)
                    continue
                
                r_dict, _, _, retry_failed = self._process_items_concurrently(items_to_proc, max_workers, consecutive_subpage_count=0)
                if retry_failed:
                    failed_subpage_items.extend(retry_failed)
                
                results = [r_dict[idx] for idx in sorted(r_dict.keys()) if r_dict.get(idx)]
                if results:
                    ins_cnt, db_sk, _, _ = self._write_results_to_db(results, consecutive_count=0)
                    self.log.info("%s ✅ 补救重试列表页第 %s 页成功入库 %s 条新记录", cat_label, page_num, ins_cnt)
                self.db_manager.commit()
                self._flush_pending_filtered_urls()
                # 仅在 commit 成功后计数，避免回滚时虚报入库
                if results:
                    self.total_inserted_count += ins_cnt
                    self.total_skipped_count += (sk_cnt + db_sk)
                if page_num in failed_list_pages:
                    failed_list_pages.remove(page_num)
            except Exception as e:
                self.log.error("%s 补救重试列表页第 %s 页异常: %s", cat_label, page_num, e)
                try:
                    self.db_manager.rollback()
                except Exception:
                    pass
                self._discard_pending_filtered_urls()

        # B. 资源子页面补救重试
        if failed_subpage_items:
            seen_urls = set()
            unique_items = []
            for item in failed_subpage_items:
                u = item if isinstance(item, str) else item.get('url', '')
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    unique_items.append(item)
            
            urls_to_check = [it if isinstance(it, str) else it.get('url') for it in unique_items]
            existing_urls = self.db_manager.filter_existing_urls(urls_to_check, source=self.source_name)
            items_to_retry = [it for it in unique_items if (it if isinstance(it, str) else it.get('url')) not in existing_urls]
            
            if items_to_retry:
                self.log.info("%s 正在对 %s 条失败的资源页面进行并发补救重试...", cat_label, len(items_to_retry))
                indexed_items = [(idx + 1, item) for idx, item in enumerate(items_to_retry)]
                try:
                    r_dict, _, _, still_failed = self._process_items_concurrently(indexed_items, max_workers, consecutive_subpage_count=0)
                    results = [r_dict[idx] for idx in sorted(r_dict.keys()) if r_dict.get(idx)]
                    if results:
                        ins_cnt, db_sk, _, _ = self._write_results_to_db(results, consecutive_count=0)
                        self.log.info("%s ✅ 资源页面补救重试完成 → 成功补录 %s 条新记录", cat_label, ins_cnt)
                    if still_failed:
                        remaining_subpages = list(still_failed)
                        self.log.warning("%s ⚠️ 补救重试后仍有 %s 条资源页面抓取失败", cat_label, len(still_failed))
                except Exception as e:
                    remaining_subpages = list(items_to_retry)
                    self.log.error("%s 资源页面补救重试异常: %s", cat_label, e)
                    try:
                        self.db_manager.rollback()
                    except Exception:
                        pass
                    self._discard_pending_filtered_urls()
                else:
                    # 提交与提交后计数拆开：只有 commit 失败才回滚并标记整批失败，
                    # 避免 commit 成功后的收尾异常把已入库项重新判成失败。
                    try:
                        self.db_manager.commit()
                    except Exception as e:
                        remaining_subpages = list(items_to_retry)
                        self.log.error("%s 资源页面补救重试提交失败: %s", cat_label, e)
                        try:
                            self.db_manager.rollback()
                        except Exception:
                            pass
                        self._discard_pending_filtered_urls()
                    else:
                        self._flush_pending_filtered_urls()
                        if results:
                            self.total_inserted_count += ins_cnt
                            self.total_skipped_count += db_sk
        
        if is_gha:
            print("::endgroup::", flush=True)
        else:
            self.log.info("%s ================= 板块末尾补救重试结束 =================\n", cat_label)

        return failed_list_pages, remaining_subpages

    def _crawl_pages(self, start_page, end_page, max_workers, class_name=None):
        """
        爬虫页面循环核心逻辑（不含 on_start/on_finish），
        供 DatangCrawler 多板块循环复用。
        
        class_name: 可选，用于断点续爬时记录当前板块名称
        """
        consecutive_count = 0
        consecutive_subpage_count = 0
        consecutive_duplicate_pages = 0
        consecutive_failed_pages = 0
        fetch_fail_pages = 0  # 本次循环中"网络请求失败"页数累计
        empty_parse_pages = 0  # 本次循环中"解析为空"页数累计
        failed_list_pages = []  # 记录抓取/解析失败跳过的列表页
        failed_subpage_items = []  # 记录抓取失败的资源子页面项
        first_failed_page = None  # 最早出现详情页失败的列表页，用于安全断点
        successful_pages = 0  # 本板块成功解析出条目的页数
        from config import is_local_mode
        is_gha = not is_local_mode()
        # N6：early_break 变量在 M2 修复后已无读取者，初始化与全部赋值一并移除
        is_multi_category = bool(class_name and hasattr(self, 'get_categories') and len(self.get_categories()) > 1)

        if not hasattr(self, 'start_time') or self.start_time is None:
            self.start_time = time.time()

        for page_num in range(start_page, end_page + 1):
            elapsed_str = self.format_elapsed_time(time.time() - self.start_time)
            if is_gha:
                print(f"::group::正在抓取第 {page_num}/{end_page} 页 (已用时: {elapsed_str})", flush=True)
            else:
                self.log.info("\n================ 正在抓取第 %s/%s 页 (已用时: %s) ================", page_num, end_page, elapsed_str)

            try:
                list_content = self.fetch_list_page(page_num)
                if not list_content:
                    consecutive_failed_pages += 1
                    self.total_failed_pages += 1
                    fetch_fail_pages += 1
                    if page_num not in failed_list_pages:
                        failed_list_pages.append(page_num)
                    self.log.error("❌ 页面 %s 抓取失败或无内容 [网络/请求失败] (连续失败 %s/%s)。", page_num, consecutive_failed_pages, self.max_consecutive_failed_pages)
                    if self._check_circuit_breaker(consecutive_failed_pages, page_num, class_name, is_multi_category=is_multi_category, fail_type="network"):
                        break
                    continue

                raw_items = self.parse_list_page(list_content, page_num)
                if not raw_items:
                    consecutive_failed_pages += 1
                    self.total_failed_pages += 1
                    empty_parse_pages += 1
                    if page_num not in failed_list_pages:
                        failed_list_pages.append(page_num)
                    self.log.error("❌ 页面 %s 未提取到有效项 [解析为空] (连续失败 %s/%s)。", page_num, consecutive_failed_pages, self.max_consecutive_failed_pages)
                    if self._check_circuit_breaker(consecutive_failed_pages, page_num, class_name, is_multi_category=is_multi_category, fail_type="empty_parse"):
                        break
                    time.sleep(random.uniform(1.0, 2.0))
                    continue

                # 成功获取并提取到有效项，重置连续失败计数器
                consecutive_failed_pages = 0
                self.total_crawled_pages += 1
                successful_pages += 1

                self.log.info("本页共解析到 %s 条记录。", len(raw_items))

                # === 步骤 1: URL 级去重过滤 ===
                urls_to_check = [raw_item if isinstance(raw_item, str) else raw_item.get('url') for raw_item in raw_items]
                existing_urls = self.db_manager.filter_existing_urls(urls_to_check, source=self.source_name)
                items_to_process, skipped_count, consecutive_count, early_stop_triggered = self._filter_new_items(
                    raw_items, existing_urls, consecutive_count
                )

                # === 步骤 2: 整页重复检测 ===
                if not early_stop_triggered:
                    is_page_duplicate = (skipped_count == len(raw_items))
                    if is_page_duplicate:
                        if self.max_consecutive_duplicate_pages is not None:
                            consecutive_duplicate_pages += 1
                            if not self.quiet:
                                self.log.info("[*] 当前页所有数据均已重复。连续重复页数: %s/%s", consecutive_duplicate_pages, self.max_consecutive_duplicate_pages)
                            if consecutive_duplicate_pages >= self.max_consecutive_duplicate_pages:
                                early_stop_triggered = True
                    else:
                        consecutive_duplicate_pages = 0

                # === 步骤 3: 无待处理项（早停时仍需先处理完本页已收集的新数据） ===
                if not items_to_process:
                    self.log.info("页面 %s 所有项均已被跳过。", page_num)
                    self.total_skipped_count += skipped_count
                    # M2：本页全部被前置/后置规则过滤时同样要提交并 flush，
                    # 否则早停或最后一页的暂存 URL 会漏写去重库。
                    self._commit_and_flush_filtered_urls()
                    if class_name is not None:
                        # 与正常处理路径保持一致的保护逻辑：
                        # 断点不得越过本板块已记录的失败列表页或最早失败详情页，否则 --resume 会永久漏抓。
                        safe_next = page_num + 1
                        if failed_list_pages:
                            safe_next = min(safe_next, min(failed_list_pages))
                        if first_failed_page is not None:
                            safe_next = min(safe_next, first_failed_page)
                        # M12：非 resume 运行不写断点，尤其不能把 end_page+1 写成完成标记。
                        if getattr(self, "resume", False) and safe_next <= end_page:
                            self._save_page_state(class_name, safe_next)
                    if early_stop_triggered or self._check_early_stop_condition(consecutive_count, consecutive_subpage_count):
                        self.log.info("\n[任务结束] 爬虫已追溯到历史抓取位置，安全退出翻页循环。")
                        break
                    self._sleep_between_pages(self.no_pdf)
                    continue

                # === 步骤 4: 并发处理子页面 ===
                self.log.info("[*] 开始并发处理 %s 条新纪录 (并发线程数: %s)...", len(items_to_process), max_workers)
                results_dict, consecutive_subpage_count, subpage_early_stop, page_failed_items = self._process_items_concurrently(
                    items_to_process, max_workers, consecutive_subpage_count
                )
                if page_failed_items:
                    failed_subpage_items.extend(page_failed_items)
                    self.total_failed_items += len(page_failed_items)
                    if first_failed_page is None:
                        first_failed_page = page_num
                if subpage_early_stop:
                    early_stop_triggered = True

                # === 步骤 5: 写入数据库 ===
                results = [results_dict[idx] for idx in sorted(results_dict.keys())]
                if results:
                    inserted_count, db_skipped, consecutive_count, db_early_stop = self._write_results_to_db(results, consecutive_count)
                    if db_early_stop:
                        early_stop_triggered = True
                else:
                    inserted_count = 0
                    db_skipped = 0

                self.log.info("📄 页面 %s 完成 → ✅ 写入 %s 条 | ⏭️ 跳过 %s 条", page_num, inserted_count, skipped_count + db_skipped)
                # E4/M2: commit 成功后才把暂存的被过滤 URL 写入去重库
                self._commit_and_flush_filtered_urls()
                # 仅在事务提交成功后累计，避免 commit 失败回滚时摘要虚报入库数。
                self.total_inserted_count += inserted_count
                self.total_skipped_count += (skipped_count + db_skipped)

                if class_name is not None:
                    safe_next = page_num + 1
                    if failed_list_pages:
                        safe_next = min(safe_next, min(failed_list_pages))
                    if first_failed_page is not None:
                        safe_next = min(safe_next, first_failed_page)
                    # M12：非 resume 运行不写断点；resume 下也只写页内安全断点，
                    # end_page+1 完成断点交给循环末尾的最终校正统一处理。
                    if getattr(self, "resume", False) and safe_next <= end_page:
                        self._save_page_state(class_name, safe_next)

                if early_stop_triggered or self._check_early_stop_condition(consecutive_count, consecutive_subpage_count):
                    self.log.info("\n[任务结束] 爬虫已追溯到历史抓取位置，安全退出翻页循环。")
                    break

                self._sleep_between_pages(self.no_pdf)
            except Exception as e:
                self.log.error("页面 %s 处理异常，已回滚未提交事务: %s", page_num, e)
                consecutive_failed_pages += 1
                self.total_failed_pages += 1
                if page_num not in failed_list_pages:
                    failed_list_pages.append(page_num)
                try:
                    self.db_manager.rollback()
                except Exception as rb_e:
                    self.log.warning("回滚事务时出错: %s", rb_e)
                # E4: rollback 后丢弃暂存的被过滤 URL，确保下次可重新抓取
                self._discard_pending_filtered_urls()
                if self._check_circuit_breaker(
                    consecutive_failed_pages, page_num, class_name,
                    is_multi_category=is_multi_category, fail_type="exception"
                ):
                    break
            finally:
                if is_gha:
                    print("::endgroup::", flush=True)
        
        # 板块末尾补救重试：对跳过的列表页与抓取失败的资源页面进行再次重试
        remaining_list_pages, remaining_subpages = self._retry_category_failed_items(
            failed_list_pages, failed_subpage_items, max_workers, class_name=class_name
        )

        # 多板块爬虫：只要仍有失败页/失败详情残留，就必须加入 failed_categories，
        # 否则 run() 会把它误记为 completed_categories（部分成功时尤其明显），
        # 进而误写完成标记并让 --resume 跳过失败页。
        # E1: 列表页成功但详情页失败时 successful_pages>0，旧条件会漏判并误标 completed，
        # 导致 resume 永久漏抓。这里已去掉 successful_pages==0 与零入库限制。
        if (
            class_name is not None
            and is_multi_category
            and (remaining_list_pages or remaining_subpages)
            and class_name not in self.failed_categories
        ):
            self.failed_categories.append(class_name)
            if fetch_fail_pages:
                reason_type = "network"
            elif empty_parse_pages:
                reason_type = "empty_parse"
            else:
                reason_type = "unknown"
            self.failed_category_reasons[class_name] = reason_type

        # 早停/熔断时也必须执行最终校正：
        # 熔断 break 发生在页面级 _save_page_state 之前，若跳过校正，
        # 残留的旧断点可能越过失败页/失败详情，导致 --resume 永久漏抓。
        # M12：只有 resume 运行才写完成/安全断点；非 resume 不写 end_page+1。
        if class_name is not None and getattr(self, "resume", False):
            # E1: 断点不得越过最早未恢复的失败页/失败详情，否则 --resume 会永久漏抓。
            # 列表页失败与详情页失败并存时，必须同时纳入两类下限，不能只取其中一类。
            safe_next = end_page + 1
            has_remaining_failure = bool(remaining_list_pages or remaining_subpages)
            if has_remaining_failure:
                candidates = [start_page, safe_next]
                if remaining_list_pages:
                    candidates.append(min(remaining_list_pages))
                if remaining_subpages:
                    candidates.append(first_failed_page if first_failed_page is not None else start_page)
                safe_next = min(candidates)
            self._save_page_state(class_name, safe_next)

    def _sleep_between_pages(self, no_pdf):
        """页面间延迟等待，降低被反爬检测的风险"""
        if no_pdf:
            time.sleep(random.uniform(0.3, 0.8))
        else:
            time.sleep(random.uniform(1.5, 3.0))

    def get_categories(self):
        """钩子方法：返回要爬取的分类列表，子类可覆盖"""
        return []

    def before_category_crawl(self, category):
        """钩子方法：爬取分类前的准备工作，子类可覆盖"""
        pass

    def get_default_max_workers(self):
        """钩子方法：根据爬虫类型获取默认并发数，子类可覆盖"""
        # 检测 GitHub Actions CI 环境，自动降级并发数防止 OOM
        import os as _os
        if _os.environ.get("GITHUB_ACTIONS") == "true":
            if self.source_name in ("seju", "datang", "madou", "gcbt", "jingpin", "jingpin_toupai", "taose", "dashen", "tanhua", "mianfei_guochan"):
                return 4  # CI 环境 Playwright 爬虫降级到 4 workers，避免 7GB RAM OOM
            # CI 中 u3c3 等纯 HTTP 爬虫可保持较高并发
            return 30

        if self.no_pdf:
            # 无 PDF 模式无需浏览器进程，可大幅提升并发
            return 30
        elif self.source_name in ("seju", "datang", "madou", "gcbt", "jingpin", "jingpin_toupai", "taose", "dashen", "tanhua", "mianfei_guochan"):
            return 8
        else:
            return 50

    def _get_category_resume_page(self, category, start_page, end_page):
        """获取指定板块的断点页码（供板块级补救重试使用，避免重爬已入库数据触发早停）"""
        try:
            states = self.db_manager.load_crawl_state(self.source_name) or {}
            state = states.get(category)
            if state:
                saved_page = int(state.get("page_num", start_page))
                if start_page <= saved_page <= end_page:
                    return saved_page
        except Exception:
            pass
        return start_page

    def _retry_failed_categories(self, categories, start_page, end_page, max_workers):
        """板块级补救重试：对首轮因连续失败被跳过的板块再尝试一次

        重试前清空域名冷却并尝试从主站刷新最新镜像；每个板块从其已保存的断点页继续。
        重试成功则从 failed_categories 中移除并记入 completed_categories，失败则保留跳过标记。
        """
        retry_categories = list(self.failed_categories)
        cooldown = getattr(self, "category_retry_cooldown", 60)
        self.log.warning(
            "\n[补救重试] 检测到 %s 个板块首轮抓取失败被跳过: %s，冷却 %s 秒后进行一次补救重试...",
            len(retry_categories), ", ".join(retry_categories), cooldown
        )
        time.sleep(cooldown)

        # 重试前重置域名冷却，并尝试从主站拉取最新可用镜像域名
        if hasattr(self, "_domain_cooldown"):
            self._domain_cooldown.clear()
        if getattr(self, "main_domain", None) and hasattr(self, "_fetch_domains_from_main_station"):
            try:
                self._fetch_domains_from_main_station()
            except Exception as e:
                self.log.warning("[补救重试] 从主站刷新域名列表失败: %s", e)

        for category in retry_categories:
            if self.circuit_breaker_tripped:
                self.log.warning("[补救重试] 熔断已触发，终止剩余板块重试")
                break

            retry_start = self._get_category_resume_page(category, start_page, end_page)
            self.log.info("\n[补救重试] ================= 重试板块: %s (起始页码: %s) =================", category, retry_start)

            # 先移除失败标记：重试成功则保持移除，若再次失败会被重新加入
            if category in self.failed_categories:
                self.failed_categories.remove(category)
            self.failed_category_reasons.pop(category, None)

            self.before_category_crawl(category)
            self._crawl_pages(retry_start, end_page, max_workers, class_name=category)

            if category not in self.failed_categories:
                if category not in self.completed_categories:
                    self.completed_categories.append(category)
                self.log.info("[补救重试] 板块 %s 重试成功", category)
            else:
                self.log.warning("[补救重试] 板块 %s 重试仍失败，保持跳过标记 (原因: %s)",
                                 category, self.failed_category_reasons.get(category, "未知"))

    def run(self, is_test=False, start_page=1, end_page=1, max_workers=None, **kwargs):
        """
        统一的爬虫执行骨架，支持多板块爬取
        """
        self.start_time = time.time()
        self.is_test = is_test
        self.quiet = kwargs.get('quiet', False)
        resume = kwargs.get('resume', False)
        self.resume = resume
        self.no_pdf = kwargs.get('no_pdf', False)
        
        if resume:
            self.log.info("[*] 启用断点续爬模式，将自动跳过已完成的板块/页面")
        if self.no_pdf:
            self.log.info("[*] 启用无 PDF 渲染模式，将跳过 PDF 生成与图片下载")

        self.log.info("[*] 启动 %s 爬虫流程...", self.source_name)

        no_early_stop = kwargs.get('no_early_stop', False)
        if no_early_stop:
            self.log.info("[*] 禁用早停机制，将强制爬取指定范围内所有页面。")
            self.max_consecutive_existing = None
            self.max_consecutive_duplicate_pages = None
        else:
            self.log.info("[*] 早停机制已启用 (连续已存在阈值: %s, 连续重复页阈值: %s)", self.max_consecutive_existing, self.max_consecutive_duplicate_pages)

        if max_workers is None:
            max_workers = self.get_default_max_workers()

        try:
            # E2: on_start 移入 try 内，初始化失败时 finally 仍会调用 on_finish，
            # 释放已创建的资源并生成摘要，然后重新抛出异常。
            self.on_start()
            if is_test:
                self._run_test_mode(start_page)
                return

            categories = self.get_categories()
            if categories:
                # 多板块爬取模式：断点状态按板块独立保存，因此必须逐个板块读取，
                # 不能只在「第一个未完成板块」处决定续爬位置——否则位于断点板块
                # 之后、但上一轮已完成的板块会被从 start_page 重新爬一遍。
                all_states = {}
                if resume:
                    all_states = self.db_manager.load_crawl_state(self.source_name) or {}
                    # H8：数据层会把完成标记以 __all__ 键返回；兼容空值或非字典值，
                    # 板块循环仍只按 category 取值，天然不会被该键干扰。
                    all_state = all_states.get("__all__") or {}
                    if not isinstance(all_state, dict):
                        all_state = {}
                    if all_state.get("completed", False):
                        try:
                            completed_until = int(all_state.get("page_num") or 0)
                        except (TypeError, ValueError):
                            completed_until = 0
                        if completed_until > end_page:
                            self.log.info("[*] 检测到 %s 已完成全部爬取 (至第 %s 页)，跳过所有板块",
                                          self.source_name, completed_until - 1)
                            self.db_manager.clear_crawl_state(self.source_name)
                            self.log.info("[+] 已清除完成标记，下次运行将重新爬取")
                            return
                        # 本次请求的结束页更大，不能因为旧的完成标记直接跳过新页；
                        # 各板块自身的断点状态会从上次结束页继续。
                        self.log.info(
                            "[*] %s 上次完成至第 %s 页，本次结束页 %s 更大，继续爬取新增页",
                            self.source_name, max(completed_until - 1, 0), end_page
                        )

                skipped_completed = 0
                crawled_any = False
                for category in categories:
                    if self.circuit_breaker_tripped:
                        self.log.warning("[*] 熔断机制已触发，跳过后续板块: %s", category)
                        break

                    actual_start = start_page
                    if resume:
                        state = all_states.get(category)
                        if state:
                            try:
                                saved_page = int(state.get("page_num") or start_page)
                            except (TypeError, ValueError):
                                saved_page = start_page
                            if saved_page > end_page:
                                self.log.info("\n[断点续爬] 板块 %s 已完成，跳过", category)
                                if category not in self.completed_categories:
                                    self.completed_categories.append(category)
                                skipped_completed += 1
                                continue
                            actual_start = max(start_page, saved_page)
                            self.log.info("[*] 检测到板块 %s 爬取断点，从第 %s 页继续", category, actual_start)
                        else:
                            self.log.info("[*] 板块 %s 无历史记录，从头开始爬取", category)

                    # 板块间冷却等待（仅在本轮确实爬过上一个板块时执行）
                    if crawled_any:
                        cooldown_secs = random.uniform(10.0, 15.0)
                        self.log.info("\n[*] 上一板块已结束，执行板块间平滑冷却等待 %.1f 秒...", cooldown_secs)
                        time.sleep(cooldown_secs)

                    self.before_category_crawl(category)
                    self.log.info("\n[*] ================= 开始爬取板块: %s (起始页码: %s) =================", category, actual_start)
                    self._crawl_pages(actual_start, end_page, max_workers, class_name=category)
                    crawled_any = True
                    
                    if category not in self.failed_categories:
                        if category not in self.completed_categories:
                            self.completed_categories.append(category)

                    if self.circuit_breaker_tripped:
                        self.log.warning("[*] 触发全局熔断，中止全部后续板块爬取")
                        break

                if resume and skipped_completed == len(categories):
                    self.log.info("[*] 所有板块已完成，无需爬取")
                    # 兼容旧版未记录完成页码的 __all__ 状态：本次请求范围
                    # 已被各板块断点完全覆盖，补写 page_num 避免下次重复判断。
                    self.db_manager.mark_source_completed(self.source_name, page_num=end_page + 1)
                    return

                # ========== 板块级补救重试：对首轮被跳过的板块再尝试一次 ==========
                if self.failed_categories and not self.circuit_breaker_tripped:
                    try:
                        self._retry_failed_categories(categories, start_page, end_page, max_workers)
                    except Exception as e:
                        self.log.error("[补救重试] 重试流程发生异常: %s", e)

                # 如果所有尝试过的板块全部失败且没有任何数据入库，则标记全局熔断
                if self.failed_categories and not self.completed_categories and self.total_inserted_count == 0:
                    self.circuit_breaker_tripped = True
                    self.circuit_breaker_reason = f"所有板块抓取均失败 ({', '.join(self.failed_categories)})"

                if not is_test and resume and not self.circuit_breaker_tripped and not self.failed_categories:
                    self.db_manager.mark_source_completed(self.source_name, page_num=end_page + 1)
                    self.log.info("[+] %s 所有板块爬取完成，已标记完成状态 (至第 %s 页)",
                                  self.source_name, end_page)
            else:
                # 单板块爬取模式：同样支持断点续爬（使用独立状态键，避免与多板块的板块名冲突）
                single_state_key = "__single__"
                actual_start = start_page
                if resume:
                    all_states = self.db_manager.load_crawl_state(self.source_name) or {}
                    state = all_states.get(single_state_key)
                    if state:
                        try:
                            saved_page = int(state.get("page_num") or start_page)
                        except (TypeError, ValueError):
                            saved_page = start_page
                        if saved_page > end_page:
                            self.log.info(
                                "[断点续爬] %s 已抓取至第 %s 页（本次结束页 %s），无需重复爬取",
                                self.source_name, saved_page - 1, end_page
                            )
                            return
                        actual_start = max(start_page, saved_page)
                        self.log.info("[*] 检测到 %s 爬取断点，从第 %s 页继续", self.source_name, actual_start)
                    else:
                        self.log.info("[*] 未检测到 %s 的历史断点，从第 %s 页开始", self.source_name, actual_start)

                self._crawl_pages(actual_start, end_page, max_workers, class_name=single_state_key)

        except KeyboardInterrupt:
            self.log.warning("\n[中断] 检测到用户手动停止运行 (Ctrl+C)")
            raise
        except Exception:
            self.log.exception("\n[致命错误] 运行中发生未捕获的异常")
            raise
        finally:
            self.on_finish()


from utils.browser_factory import browser_factory

class PlaywrightBaseCrawler(BaseCrawler):
    def __init__(self, db_manager, source_name):
        super().__init__(db_manager, source_name)
        self.r2_uploader = None
        self.pdf_generator = None
        self.use_persistent_context = False
        # Perf 1: 是否跨页面复用浏览器，避免每页销毁重建
        self._reuse_browser = True
        # ========== Anti-detection 配置 ==========
        from config import is_headless_forced, HEADFUL_LOCAL, HEADFUL_CLOUD, is_stealth_enabled
        # 浏览器类型固定为 chromium
        self.browser_type = "chromium"
        # 本地模式是否使用 headful（有头）模式，默认 True 便于调试且更难被检测
        self.headful_local = HEADFUL_LOCAL
        # 云端模式是否使用 headful（默认 false 因为无图形界面）
        self.headful_cloud = HEADFUL_CLOUD
        # 是否启用 stealth 高级注入（默认启用）
        self.enable_stealth = is_stealth_enabled()
        # 是否强制 headless（通过 CLI --headless 覆盖）
        self._force_headless = is_headless_forced()

    def on_start(self):
        """初始化 R2 上传器和代理管理器"""
        from utils.r2_uploader import get_r2_uploader
        from config import is_local_mode
        self.r2_uploader = get_r2_uploader()
        self.pdf_generator = PDFGenerator(self.r2_uploader)
        if not self.quiet:
            if self.r2_uploader:
                self.log.info("[*] Cloudflare R2 上传器已启用 (%s)", self.source_name)
            else:
                if is_local_mode():
                    self.log.info("[*] 本地模式已激活，PDF 将保存到本地目录 (%s)", self.source_name)
                else:
                    self.log.info("[*] 未配置 R2 环境变量，PDF 将保存到本地目录 (%s)", self.source_name)
        
        # 初始化代理管理器
        from config import is_proxy_manager_enabled
        if is_proxy_manager_enabled():
            if not self.quiet:
                self.log.info("[*] 代理管理器已启用，正在获取和验证代理IP...")
            from utils.proxy_manager import get_proxy_manager
            from config import get_proxy_verify_workers
            try:
                manager = get_proxy_manager()
                if manager:
                    manager.fetch_proxies(force=False)
                    test_url = getattr(self, 'proxy_test_url', None) or getattr(self, 'base_domain', None) or getattr(self, 'base_url', None)
                    expected_content = getattr(self, 'proxy_expected_content', None)
                    manager.verify_proxies(
                        force=False, 
                        max_workers=get_proxy_verify_workers(), 
                        target_count=1000,
                        start_threshold=100,
                        test_url=test_url, 
                        expected_content=expected_content,
                        source=self.source_name
                    )
                    stats = manager.get_stats()
                    if not self.quiet:
                        self.log.info("[*] 代理管理器就绪: 总计 %s 个，可用 %s 个", stats['total'], stats['working'])
            except Exception as e:
                if not self.quiet:
                    self.log.error("初始化代理管理器时发生异常: %s", e)

    def release_thread_resources(self):
        """
        生命周期钩子：释放当前工作线程持有的 Playwright 资源
        
        当 _reuse_browser=True 时（默认），页面间只清理页面级资源，不销毁浏览器，
        由 on_finish 统一清理，避免每页销毁重建的开销。
        """
        if not self._reuse_browser:
            # 旧行为：每页销毁并重建浏览器
            self._destroy_thread_resources()
        else:
            # Perf 1: 仅清理页面级资源，保留浏览器供下一页复用
            try:
                from utils.browser_factory import browser_factory
                # 使用 browser_factory 的线程本地存储，确保正确访问当前线程的 page 对象
                thread_local = browser_factory._thread_local
                page = getattr(thread_local, "page", None)
                if page:
                    # 先移除所有路由处理器，避免异步路由任务在 close 时被取消导致 CancelledError
                    try:
                        try:
                            page.unroute("**/*")
                        except Exception:
                            pass
                        page.close()
                    finally:
                        # close 抛异常时也必须清除线程本地引用，避免后续继续复用已失效 Page。
                        try:
                            del thread_local.page
                        except AttributeError:
                            pass
                    self.log.info("[+] 已关闭页面资源，保留浏览器供复用")
            except Exception as e:
                self.log.warning("关闭页面资源失败: %s", e)

    def on_finish(self):
        """释放 Playwright 渲染资源"""
        self.log.info("[*] 正在释放主线程 Playwright 资源 (%s)...", self.source_name)
        # 1. 优先清理主线程自身的资源
        self.release_thread_resources()
        
        # 2. 强制销毁所有线程的所有浏览器和 Playwright 实例，避免退出时引发事件循环已关闭报错
        try:
            from utils.browser_factory import browser_factory
            browser_factory.destroy_all_resources()
            self.log.info("[+] 已成功释放所有线程的 Playwright 资源")
        except Exception as e:
            self.log.warning("释放 Playwright 全局资源失败: %s", e)
        
        try:
            self.db_manager.commit()
            # M2：收尾提交成功后也刷新暂存过滤 URL，覆盖最后一页早停路径。
            self._flush_pending_filtered_urls()
        except Exception as e:
            self.log.warning("收尾提交数据库失败: %s", e)
        super().on_finish()

    def _get_thread_resources(self, no_proxy=False):
        """获取当前线程特有的 Playwright 实例
        
        Args:
            no_proxy: 若为 True，则 Playwright 启动时跳过代理配置（直连）
        """
        from config import is_local_mode
        local_mode = is_local_mode()
        
        # 根据配置决定 headless/headful
        if self._force_headless:
            headless = True
        elif local_mode and self.headful_local:
            headless = False
        elif not local_mode and self.headful_cloud:
            # 云端模式启用 headful（需要图形界面支持如 xvfb）
            headless = False
        else:
            headless = True
            
        return browser_factory.create_browser_context(
            headless=headless,
            browser_type=self.browser_type,
            enable_stealth=self.enable_stealth,
            use_persistent_context=self.use_persistent_context,
            no_proxy=no_proxy,
            source=self.source_name
        )

    def _destroy_thread_resources(self):
        """清理当前线程的 Playwright 资源，以便下一次重新创建"""
        browser_factory.destroy_thread_resources()

    def _save_pdf(self, page_or_url, publish_date, title, no_proxy=False):
        """Playwright 统一保存 PDF 的向后兼容包装方法
        
        Args:
            no_proxy: 若为 True，则 Playwright 启动时跳过代理配置（直连）
        """
        if getattr(self, 'no_pdf', False):
            return ""
        if not self.pdf_generator:
            self.pdf_generator = PDFGenerator(self.r2_uploader)
        
        config = getattr(self, "pdf_config", None)
        if not config:
            config = PDFRenderConfig()
            
        _, _, context = self._get_thread_resources(no_proxy=no_proxy)
        return self.pdf_generator.generate_pdf(
            page_or_context=context,
            target_url_or_page=page_or_url,
            publish_date=publish_date,
            title=title,
            source_name=self.source_name,
            config=config
        )

    @staticmethod
    def _is_page_like_target(target):
        """判断 PDF 目标是否为 Playwright Page 等会被 destroy 破坏的对象。"""
        return target is not None and not isinstance(target, str) and (
            hasattr(target, "pdf") or hasattr(target, "goto")
        )

    def retry_generate_pdf(self, url_or_page, publish_date, title, max_retries=None,
                           destroy_on_retry=True, no_proxy_last=True, after_destroy_cb=None):
        """统一的 PDF 生成重试逻辑

        Args:
            url_or_page: 详情页 URL、Playwright Page 对象，或每轮返回新目标的可调用工厂
            publish_date: 发布日期
            title: 标题
            max_retries: 最大重试次数 (默认从 self.max_pdf_retries 读取)
            destroy_on_retry: 重试前是否销毁 Playwright 资源 (默认 True)
            no_proxy_last: 最后一次重试是否使用直连 (默认 False)
            after_destroy_cb: 资源销毁后的回调，可返回新的 Page/URL 目标 (用于 seju 等需要重建页面的场景)

        Returns:
            PDF 路径 (成功) 或空字符串 (全部失败)
        """
        if getattr(self, 'no_pdf', False):
            return ""
        if getattr(self, 'is_test', False):
            return ""

        if max_retries is None:
            max_retries = getattr(self, 'max_pdf_retries', 3)

        try:
            initial_target = url_or_page() if callable(url_or_page) else url_or_page
        except Exception:
            initial_target = None
        target_url = initial_target if isinstance(initial_target, str) else (getattr(initial_target, 'url', '') or '')
        last_error = None
        title_text = str(title or '')

        # 标题只打印一次（截断避免过长），后续重试日志用缩进归属显示
        title_short = (title_text[:32] + '…') if len(title_text) > 33 else title_text
        self.log.info("[PDF-SAVE] 📄 开始生成: 《%s》 (最多%s次)", title_short, max_retries)

        # M10：可调用目标只在首轮复用 initial_target；只有重试时才重新求值。
        current_target = initial_target
        target_invalidated = False
        is_target_factory = callable(url_or_page)

        def _close_old_target(target):
            """重试前关闭旧 Page 目标，避免销毁资源后仍持有失效引用。"""
            if not self._is_page_like_target(target):
                return
            try:
                close = getattr(target, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass

        def _refresh_target_for_retry():
            """清理旧目标并为重试求值一次新目标；工厂优先，回调兜底。"""
            nonlocal current_target, target_url, target_invalidated
            _close_old_target(current_target)
            rebuilt = None
            if is_target_factory:
                try:
                    rebuilt = url_or_page()
                except Exception as cb_e:
                    self.log.warning("[PDF-SAVE]   [!] 重建目标工厂失败: %s", cb_e)
            if rebuilt is None and after_destroy_cb:
                try:
                    rebuilt = after_destroy_cb()
                except Exception as cb_e:
                    self.log.warning("[PDF-SAVE]   [!] 重建页面回调失败: %s", cb_e)
            if rebuilt is not None:
                current_target = rebuilt
                target_invalidated = False
                if isinstance(rebuilt, str):
                    new_url = rebuilt
                else:
                    try:
                        new_url = getattr(rebuilt, "url", "") or ""
                    except Exception:
                        new_url = ""
                if new_url:
                    target_url = new_url
            elif self._is_page_like_target(current_target):
                current_target = target_url
                target_invalidated = False

        for attempt in range(1, max_retries + 1):
            try:
                if target_invalidated and self._is_page_like_target(current_target):
                    rebuilt = after_destroy_cb() if after_destroy_cb else None
                    current_target = rebuilt if rebuilt is not None else target_url
                    target_invalidated = False

                no_proxy = no_proxy_last and (attempt == max_retries)
                if no_proxy:
                    self.log.warning("[PDF-SAVE]   ⚠️ 第%s次: 前%s次代理均失败，切换直连...", attempt, max_retries - 1)
                    try:
                        self._destroy_thread_resources()
                    except Exception:
                        pass
                    target_invalidated = True
                    _refresh_target_for_retry()
                    time.sleep(random.uniform(1.0, 2.0))

                saved_path = self._save_pdf(current_target, publish_date, title_text, no_proxy=no_proxy)
                if saved_path:
                    retry_count = attempt - 1
                    if retry_count == 0:
                        self.log.info("[PDF-SAVE]   ✅ 生成成功 (第%s次即成功)", attempt)
                    else:
                        self.log.info("[PDF-SAVE]   ✅ 生成成功 (第%s次, 已重试%s次)", attempt, retry_count)
                    record_resource_retry(
                        source_name=getattr(self, 'source_name', 'unknown'),
                        title=title_text,
                        url=target_url,
                        attempts=attempt,
                        retry_count=retry_count,
                        status="SUCCESS",
                        saved_path=saved_path
                    )
                    return saved_path
                else:
                    last_error = f"第 {attempt}/{max_retries} 次尝试返回空"
                    self.log.error("[PDF-SAVE]   ❌ 第%s/%s次: 返回空，继续重试...", attempt, max_retries)
            except Exception as e:
                last_error = f"第 {attempt}/{max_retries} 次尝试异常: {e}"
                self.log.error("[PDF-SAVE]   ❌ 第%s/%s次: 异常 → %s", attempt, max_retries, e)

            if attempt < max_retries:
                if destroy_on_retry and not no_proxy:
                    try:
                        self._destroy_thread_resources()
                    except Exception as recreate_err:
                        self.log.warning("[PDF-SAVE]   [!] 重构 Playwright 资源失败: %s", recreate_err)
                    target_invalidated = True
                if is_target_factory or target_invalidated:
                    _refresh_target_for_retry()
                time.sleep(random.uniform(1.5, 3.0))

        self.log.error("[PDF-SAVE]   ❌❌ 彻底失败 (共%s次均失败): %s", max_retries, last_error)
        record_resource_retry(
            source_name=getattr(self, 'source_name', 'unknown'),
            title=title_text,
            url=target_url,
            attempts=max_retries,
            retry_count=max_retries - 1,
            status="FAILED",
            saved_path=""
        )
        return ""


class DomainRotationMixin:
    def __init_subclass__(cls, **kwargs):
        """确保子类实例化时 _domain_lock 被初始化"""
        super().__init_subclass__(**kwargs)
        # 保存原始 __init__，以便在子类中注入锁初始化
        original_init = cls.__init__

        def wrapped_init(self, *args, **kwargs):
            # 确保 _domain_lock 存在（子类可能已初始化，此处作为兜底）
            if not hasattr(self, '_domain_lock'):
                self._domain_lock = threading.Lock()
            original_init(self, *args, **kwargs)

        cls.__init__ = wrapped_init

    def _get_domain_cache_path(self):
        """获取域名缓存文件路径（按 source_name 区分）"""
        cache_dir = os.path.join(os.path.dirname(__file__), "..", "cache")
        os.makedirs(cache_dir, exist_ok=True)
        return os.path.join(cache_dir, f"{self.source_name}_domains.json")

    def _extract_domains_from_text(self, content: str) -> List[str]:
        """从 HTML 或文本内容中提取镜像域名，支持明文正则与 Base64 编码 (例如 d("...") 包装)"""
        if not content:
            return []
        
        import re
        import base64
        pattern = getattr(self, "domain_pattern", r'([a-z0-9]{2,10}\.\d{5,7}\.[a-z]{2,4})')
        found_domains = set()

        # 1. 直接明文正则匹配
        for d in re.findall(pattern, content):
            found_domains.add(d)

        # 2. 匹配 d("...") 中的 Base64 编码字符串并解码
        b64_d_matches = re.findall(r'd\(["\']([A-Za-z0-9+/=]{4,})["\']\)', content)
        for b64_str in b64_d_matches:
            try:
                decoded = base64.b64decode(b64_str).decode('utf-8', errors='ignore')
                for d in re.findall(pattern, decoded):
                    found_domains.add(d)
            except Exception:
                pass

        # 3. 匹配页面中可能的通用 Base64 引号字符串（兜底）
        general_b64 = re.findall(r'["\']([A-Za-z0-9+/=]{12,})["\']', content)
        for b64_str in general_b64:
            try:
                decoded = base64.b64decode(b64_str).decode('utf-8', errors='ignore')
                for d in re.findall(pattern, decoded):
                    found_domains.add(d)
            except Exception:
                pass

        # 排除主站域名本身（如果存在）
        main_dom = getattr(self, "main_domain", "")
        result = []
        for d in found_domains:
            if main_dom and d in main_dom:
                continue
            result.append(d)

        return result

    def _update_base_domain(self, domain_idx=0):
        """根据当前域名索引更新 self.base_domain 和 self.base_list_url，线程安全由外部调用者保证"""
        if not self.domains:
            return
        self.current_domain_idx = domain_idx % len(self.domains)
        self.base_domain = f"https://{self.domains[self.current_domain_idx]}"
        
        template = getattr(self, "list_url_template", None)
        if template and "{base}" in template:
            self.base_list_url = _safe_format_url_template(
                template, self.base_domain, "{cat}", "{page}"
            )
        elif getattr(self, "base_list_url", None):
            import re
            pattern = getattr(self, "domain_pattern", r'([a-z0-9]{2,10}\.\d{5,7}\.[a-z]{2,4})')
            if re.search(pattern, self.base_list_url):
                self.base_list_url = re.sub(pattern, self.domains[self.current_domain_idx], self.base_list_url)
            else:
                self.base_list_url = f"{self.base_domain}/list.php?class={{cat}}&page={{page}}"
        else:
            self.base_list_url = f"{self.base_domain}/list.php?class={{cat}}&page={{page}}"

    def _load_domains_from_cache(self):
        """从本地缓存加载之前发现的最新域名，如果有则替换 self.domains"""
        cache_path = self._get_domain_cache_path()
        try:
            if os.path.exists(cache_path):
                with open(cache_path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if isinstance(cached, list) and len(cached) > 0:
                    # 验证缓存中的域名格式
                    import re
                    pattern = getattr(self, "domain_pattern", r'([a-z0-9]{2,10}\.\d{5,7}\.[a-z]{2,4})')
                    valid = [d for d in cached if re.search(pattern, d)]
                    # 子类可定义 _is_domain_allowed 过滤已失效的旧域名，
                    # 避免历史缓存把站点改版前的线路重新带回可用列表。
                    if hasattr(self, "_is_domain_allowed"):
                        valid = [d for d in valid if self._is_domain_allowed(d)]
                    if valid:
                        with self._domain_lock:
                            # 去重并保留顺序
                            seen = set()
                            unique_domains = []
                            for d in valid:
                                if d not in seen:
                                    seen.add(d)
                                    unique_domains.append(d)
                            self.domains = unique_domains
                            self._update_base_domain(0)
                            self._domain_cooldown.clear()
                        self.log.info("[+] %s 从缓存加载 %s 个域名:", self.source_name.upper(), len(unique_domains))
                        for d in unique_domains:
                            self.log.info("    - %s", d)
                        return True
        except Exception as e:
            self.log.warning("[!] %s 读取域名缓存失败: %s", self.source_name.upper(), e)
        return False

    def _save_domains_to_cache(self):
        """将当前域名列表保存到本地缓存（临时文件 + os.replace，替换在锁内完成）"""
        cache_path = self._get_domain_cache_path()
        try:
            with self._domain_lock:
                to_save = list(dict.fromkeys(self.domains))  # 去重保序
                tmp_path = f"{cache_path}.tmp.{os.getpid()}.{threading.get_ident()}"
                try:
                    with open(tmp_path, "w", encoding="utf-8") as f:
                        json.dump(to_save, f, ensure_ascii=False, indent=2)
                    # L13: 原子替换必须在 _domain_lock 内完成，避免并发刷新互相截断/覆盖
                    os.replace(tmp_path, cache_path)
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except Exception:
                            pass
            self.log.info("[+] %s 域名已缓存至: %s", self.source_name.upper(), cache_path)
        except Exception as e:
            self.log.warning("[!] %s 保存域名缓存失败: %s", self.source_name.upper(), e)

    def _rotate_domain(self):
        """轮换至下一个可用域名（带冷却机制），线程安全"""
        next_idx = None
        failed_idx = None
        wait_time = 0.0

        with self._domain_lock:
            failed_idx = self.current_domain_idx
            failed_domain = self.domains[failed_idx]
            self._domain_cooldown[failed_domain] = time.time()

            now = time.time()
            for i in range(1, len(self.domains) + 1):
                candidate_idx = (failed_idx + i) % len(self.domains)
                candidate = self.domains[candidate_idx]
                last_fail = self._domain_cooldown.get(candidate, 0)
                if now - last_fail >= self._cooldown_seconds:
                    next_idx = candidate_idx
                    break

            if next_idx is None:
                if len(self.domains) > 1:
                    min_wait = max(0, min(
                        self._cooldown_seconds - (now - self._domain_cooldown.get(d, 0))
                        for d in self.domains
                    ))
                    wait_time = max(min_wait, 10) + random.uniform(2, 5)
                else:
                    wait_time = random.uniform(2, 5)

        if next_idx is None:
            self.log.warning("[!] 所有域名均在冷却中，等待 %.1f 秒...", wait_time)
            time.sleep(wait_time)
            with self._domain_lock:
                failed_idx = self.current_domain_idx
                next_idx = (failed_idx + 1) % len(self.domains)

        with self._domain_lock:
            self._update_base_domain(next_idx)
            # 注意：这里不能清除失败域名的冷却记录。原实现刚在 1602 行记录
            # cooldown[failed_domain]=now，随后又 pop 掉，等于冷却机制完全失效，
            # 轮换会立刻再次选中刚失败的域名。
            self.log.warning("[!] %s 域名切换至: %s", self.source_name.upper(), self.base_domain)

    def _update_domains_from_redirect(self, content):
        """从'正在检测'跳转页面中提取最新域名并更新域名列表
        
        当旧域名失效时，服务器会返回一个包含新域名列表的跳转页面。
        此方法解析该页面，提取新域名并动态更新 self.domains。
        
        Args:
            content: 跳转页面的 HTML 内容（可以是原始或解密后的）
            
        Returns:
            True 如果域名列表已更新，False 如果无变化或未检测到跳转页
        """
        if not content or not any(
            marker in content
            for marker in ("正在检测", "available_domain", "available_domain_html", "403 Forbidden", "js.php?jump")
        ):
            return False
        
        new_domains = self._extract_domains_from_text(content)
        if not new_domains:
            self.log.warning("[!] 检测到跳转页面但未能提取到域名")
            return False
        
        # 去重并保留顺序
        seen = set()
        unique_domains = []
        for d in new_domains:
            if d not in seen:
                seen.add(d)
                unique_domains.append(d)
        
        with self._domain_lock:
            old_set = set(self.domains)
            new_set = set(unique_domains)
            
            if new_set == old_set:
                return False  # 域名没有变化，无需更新
            
            self.domains = unique_domains
            self._update_base_domain(0)
            self._domain_cooldown.clear()
            
            added = new_set - old_set
            removed = old_set - new_set
            self.log.info("[+] %s 检测到域名变更！提取到 %s 个最新域名:", self.source_name.upper(), len(unique_domains))
            for i, d in enumerate(unique_domains, 1):
                tag = " [新]" if d in added else ""
                self.log.info("    域名%s: %s%s", i, d, tag)
            if removed:
                self.log.info("    已失效: %s", ', '.join(removed))
        
        # 自动持久化到本地缓存
        self._save_domains_to_cache()
        
        return True

    def _decode_main_station_html(self, raw_html: str) -> str:
        """解密主站可能返回的动态混淆/反爬包装 HTML"""
        if not raw_html:
            return ""
        import re
        import base64
        # 匹配 <script> ... var x = fn('...'.split('').reverse().join('')); document.write(x)
        m = re.search(r"var\s+\w+\s*=\s*\w+\(\s*'([^']+)'\.split\(''\)\.reverse\(\)\.join\(''\)\)", raw_html)
        if m:
            try:
                b64_str = m.group(1)[::-1]
                raw_bytes = base64.b64decode(b64_str)
                return raw_bytes.decode('utf-8', errors='replace')
            except Exception:
                pass
        return raw_html

    def _fetch_domains_from_main_station(self):
        """从主站域名动态获取最新可用镜像域名列表"""
        if not getattr(self, "main_domain", None):
            return False
        
        self.log.info("[*] %s 开始从主站 %s 动态获取最新域名列表...", self.source_name.upper(), self.main_domain)
        headers = self._build_headers(referer=self.main_domain)
        
        # 1. 优先获取代理
        from config import get_effective_proxy, is_proxy_manager_enabled
        proxies = get_effective_proxy(source=self.source_name)
            
        html = None
        # Perf 4: curl_cffi 与 Playwright 并发请求，谁先完成用谁
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import threading
        
        html_lock = threading.Lock()
        
        def _curl_fetch():
            try:
                from curl_cffi import requests as curl_requests
                resp = curl_requests.get(self.main_domain, headers=headers, timeout=(4.0, 15), proxies=proxies, impersonate="chrome120")
                if resp.status_code == 200:
                    return resp.text
            except Exception as e:
                self.log.error("[-] curl_cffi 请求主站 %s 失败: %s", self.main_domain, e)
                if proxies and is_proxy_manager_enabled():
                    from utils.proxy_manager import get_proxy_manager
                    manager = get_proxy_manager()
                    if manager:
                        self._report_proxy_failure(proxies, manager)
            return None
        
        def _pw_fetch():
            if not hasattr(self, "_get_thread_resources"):
                return None
            self.log.info("[*] Playwright 并发访问主站: %s", self.main_domain)
            page = None
            try:
                _, _, context = self._get_thread_resources()
                page = context.new_page()
                page.goto(self.main_domain, timeout=15000, wait_until="domcontentloaded")
                import time
                time.sleep(3.0)
                return page.content()
            except Exception as e:
                self.log.error("[-] Playwright 访问主站 %s 异常: %s", self.main_domain, e)
                return None
            finally:
                if page:
                    try:
                        page.close()
                    except Exception:
                        pass
                # N2 残留修复：此线程池为一次性创建，worker 线程不跨调用复用，
                # 必须在该 worker 自身 finally 中清理浏览器资源。原实现向线程池
                # 批量提交 4 个 destroy_thread_resources，领取线程不确定，导致
                # 部分 worker 的 Chromium / 临时 profile 残留。
                try:
                    from utils.browser_factory import browser_factory
                    browser_factory.destroy_thread_resources()
                except Exception as e:
                    self.log.warning("域名解析工作线程清理浏览器资源失败: %s", e)
 
        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                fut_curl = executor.submit(_curl_fetch)
                fut_pw = executor.submit(_pw_fetch)
                try:
                    for fut in as_completed([fut_curl, fut_pw]):
                        result = fut.result()
                        if result:
                            with html_lock:
                                if html is None:
                                    html = result
                                    # 取消另一个还在跑的请求（如果有必要）
                                    # 注意：as_completed 不会取消其它 future，我们只是优先使用先到的结果
                                    break
                finally:
                    # N2 残留修复：浏览器资源已由 _pw_fetch 在自身 finally 中清理，
                    # 不再向线程池批量提交 destroy_thread_resources（领取线程不确定、
                    # 部分 worker 资源残留）。
                    pass
        finally:
            # 工作线程已在自己的上下文中完成清理，主线程无需也无法跨线程清理
            pass
        
        if not html:
            self.log.warning("[!] 无法从主站 %s 获取到页面内容", self.main_domain)
            return False
            
        # 4. 尝试解密 HTML（优先解密混淆 landing 脚本，再尝试常规 decrypt_html）
        decoded_html = self._decode_main_station_html(html)
        content_to_parse = decoded_html if decoded_html else html
        if hasattr(self, "decrypt_html"):
            decrypted = self.decrypt_html(content_to_parse)
            if decrypted:
                content_to_parse = decrypted
        
        # 5. 提取域名（支持明文与 Base64 编码）
        new_domains = self._extract_domains_from_text(content_to_parse)
        if not new_domains:
            self.log.warning("[!] 未能在主站内容中匹配提取到镜像域名")
            return False
            
        # 去重并保留顺序，排除主站本身
        seen = set()
        unique_domains = []
        for d in new_domains:
            if d in self.main_domain:
                continue
            if d not in seen:
                seen.add(d)
                unique_domains.append(d)
                
        if not unique_domains:
            self.log.warning("[!] 解析出的镜像域名列表为空")
            return False
            
        with self._domain_lock:
            self.domains = unique_domains
            self._update_base_domain(0)
            self._domain_cooldown.clear()
            
        self.log.info("[+] 成功从主站拉取并更新了 %s 个最新域名:", len(unique_domains))
        for i, d in enumerate(unique_domains, 1):
            self.log.info("    域名%s: %s", i, d)
            
        # 持久化到缓存
        self._save_domains_to_cache()
        return True


class DecryptMixin:
    @staticmethod
    def _decode_base64_utf8(candidate):
        """严格校验 Base64 并以 strict UTF-8 解码，失败返回 None。"""
        import base64
        if not isinstance(candidate, str):
            return None
        compact = ''.join(candidate.split())
        if not compact:
            return None
        try:
            return base64.b64decode(compact, validate=True).decode('utf-8')
        except Exception:
            return None

    @staticmethod
    def _decoded_title_score(text):
        """给解码候选打分：中文/假名优先，其次纯可打印 ASCII；控制字符重罚。"""
        if not text:
            return -1000000
        bad = sum(1 for ch in text if ord(ch) < 32 and ch not in '\r\n\t')
        if bad:
            return -1000000 + bad * -1000
        cjk = sum(1 for ch in text if '\u4e00' <= ch <= '\u9fff')
        # M7：日文假名是合法的解码结果，旧逻辑只给中文加分，纯假名会被判负分。
        kana = sum(
            1 for ch in text
            if '\u3040' <= ch <= '\u30ff'
            or '\u31f0' <= ch <= '\u31ff'
            or '\uff66' <= ch <= '\uff9d'
        )
        printable = sum(1 for ch in text if ch.isprintable() or ch in '\r\n\t')
        ratio = printable / len(text)
        if cjk or kana:
            return cjk * 1000 + kana * 800 + ratio * 100
        if text.isascii():
            return 500 + ratio * 100 + min(len(text), 200) * 0.1
        return ratio * 100 - 1000

    def decrypt_title(self, encrypted_title_b64: str) -> str:
        """解密详情页或列表页的加密标题：严格校验 Base64，并在倒序/正序候选中择优。"""
        if not encrypted_title_b64 or not isinstance(encrypted_title_b64, str):
            return ""
        raw = encrypted_title_b64.strip()
        if not raw:
            return ""

        candidates = []
        # 1. 新版倒序 Base64；同分时优先新版
        for decoded, priority in ((self._decode_base64_utf8(raw[::-1]), 0),
                                  (self._decode_base64_utf8(raw), 1)):
            if decoded is None:
                continue
            cleaned = self._clean_text_with_spans(decoded)
            if cleaned:
                candidates.append((self._decoded_title_score(cleaned), -priority, cleaned))

        if candidates:
            # M7：候选都来自严格 Base64 + UTF-8 解码，合法候选即使得分低也应保留，
            # 不能回退成原始 Base64 字符串。
            return max(candidates)[2]
        return raw

    def _clean_text_with_spans(self, text_html: str) -> str:
        """清除带有 display:none 的混淆 span 标签"""
        if not text_html:
            return ""
        if "<span" not in text_html:
            return text_html
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(text_html, "lxml")
            for span in soup.find_all("span"):
                style = span.get("style", "")
                if "display:none" in style.replace(" ", "").lower():
                    span.decompose()
            return soup.get_text().strip()
        except Exception:
            return text_html

    def extract_spa_data(self, html: str) -> Optional[dict]:
        """从页面 HTML 中提取 var __data__ = Object.assign(...) 内嵌的 JSON 数据字典"""
        if not html:
            return None
        pos = html.find('var __data__')
        if pos == -1:
            return None

        candidates = ['{"current_page"', '{"title_enc"', '{"title"']
        start_pos = -1
        for cand in candidates:
            idx = html.find(cand, pos)
            if idx != -1 and (start_pos == -1 or idx < start_pos):
                start_pos = idx

        if start_pos == -1:
            assign_pos = html.find('Object.assign(', pos)
            if assign_pos != -1:
                # E5: 原实现靠数逗号定位第二个参数，一旦第一个参数内部含逗号
                # （如 Object.assign({a:1,b:2}, {...})）就会定位失败，返回 None
                # 触发空解析熔断。改为括号深度扫描：在 Object.assign 括号内
                # （depth==1）遇到第一个顶层逗号后，定位第二个参数起始的 '{'。
                open_paren = html.find('(', assign_pos)
                if open_paren != -1:
                    depth = 0
                    in_string = False
                    quote_char = None
                    escape = False
                    in_line_comment = False
                    in_block_comment = False
                    seen_top_comma = False
                    p = open_paren
                    while p < len(html):
                        c = html[p]
                        nxt = html[p + 1] if p + 1 < len(html) else ''
                        # JS 注释里的括号/逗号不参与深度与顶层逗号判断，
                        # 否则注释中的 "}" 会让扫描提前结束、定位不到第二参数。
                        if in_line_comment:
                            if c in ('\n', '\r'):
                                in_line_comment = False
                            p += 1
                            continue
                        if in_block_comment:
                            if c == '*' and nxt == '/':
                                in_block_comment = False
                                p += 2
                            else:
                                p += 1
                            continue
                        if in_string:
                            if escape:
                                escape = False
                            elif c == '\\':
                                escape = True
                            elif c == quote_char:
                                in_string = False
                            p += 1
                            continue
                        if c == '/' and nxt == '/':
                            in_line_comment = True
                            p += 2
                            continue
                        if c == '/' and nxt == '*':
                            in_block_comment = True
                            p += 2
                            continue
                        # 正则字面量中的 "//"、"/*"、逗号、括号同样不能干扰扫描；
                        # 仅在表达式起始上下文（=, (, [, {, 逗号, 冒号等之后）才
                        # 当作正则，避免把普通除号误判为正则。
                        if c == '/':
                            q = p - 1
                            while q >= 0 and html[q].isspace():
                                q -= 1
                            prev = html[q] if q >= 0 else ''
                            if prev in ('=', '(', '[', '{', ',', ':', ';', '!', '&', '|', '?'):
                                rp = p + 1
                                in_class = False
                                r_escape = False
                                closed = False
                                while rp < len(html):
                                    rc = html[rp]
                                    if rc in ('\n', '\r'):
                                        break
                                    if r_escape:
                                        r_escape = False
                                    elif rc == '\\':
                                        r_escape = True
                                    elif rc == '[':
                                        in_class = True
                                    elif rc == ']':
                                        in_class = False
                                    elif rc == '/' and not in_class:
                                        closed = True
                                        break
                                    rp += 1
                                if closed:
                                    p = rp + 1
                                    while p < len(html) and html[p].isalpha():
                                        p += 1
                                    continue
                        if c in ('"', "'", '`'):
                            in_string = True
                            quote_char = c
                        elif c == '{' and seen_top_comma and depth == 1:
                            start_pos = p
                            break
                        elif c in '([{':
                            depth += 1
                        elif c in ')]}':
                            depth -= 1
                            if depth <= 0:
                                break
                        elif c == ',' and depth == 1:
                            seen_top_comma = True
                        p += 1

        if start_pos == -1:
            return None

        depth = 0
        end_pos = -1
        in_string = False
        escape = False
        quote_char = None

        for i in range(start_pos, len(html)):
            c = html[i]
            if in_string:
                if escape:
                    escape = False
                elif c == '\\':
                    escape = True
                elif c == quote_char:
                    in_string = False
            else:
                if c in ('"', "'"):
                    in_string = True
                    quote_char = c
                elif c == '{':
                    depth += 1
                elif c == '}':
                    depth -= 1
                    if depth == 0:
                        end_pos = i + 1
                        break

        if end_pos != -1:
            raw_json = html[start_pos:end_pos]
            try:
                import json
                return json.loads(raw_json)
            except Exception:
                return None
        return None

    def decrypt_html(self, raw_html):
        """解密目标网站动态混淆的 HTML，支持新版 SPA 页面直通"""
        if not raw_html:
            return ""
        if "var __data__" in raw_html or "__shared_data__" in raw_html or "list_items" in raw_html:
            return raw_html

        import base64
        import re
        candidates = re.findall(r'''['""]([A-Za-z0-9+/=]{1000,})['"]''', raw_html)
        if not candidates:
            return None
        
        longest_b64 = max(candidates, key=len)
        normal_b64 = longest_b64[::-1]
        
        try:
            return base64.b64decode(normal_b64).decode('utf-8')
        except Exception as e:
            self.log.error("[-] HTML 解密失败: %s", e)
            return None


class DecryptSiteBaseCrawler(PlaywrightBaseCrawler, DomainRotationMixin, DecryptMixin):
    """
    支持域名轮换、HTML 解密的站点爬虫抽象基类

    提取 DatangCrawler / MadouCrawler 的公共逻辑：
    - 多分类板块遍历 (guochan/wuma/oumei)
    - 域名轮换 fetch_list_page
    - 域名轮换 process_sub_page_if_needed
    - 断点续爬
    - PDF 重试
    """
    CATEGORIES = []  # 子类定义分类列表，如 ["guochan", "wuma", "oumei"]

    def __init__(self, db_manager, source_name, config: Optional[CrawlConfig] = None):
        super().__init__(db_manager, source_name)
        self.current_domain_idx = 0
        self.current_class = ""
        self._domain_cooldown = {}
        self._cooldown_seconds = 60
        self._domain_lock = threading.Lock()

        if config is not None:
            # 从 CrawlConfig 统一初始化
            self.check_resource_link = config.check_resource_link
            self.max_consecutive_existing = config.max_consecutive_existing
            self.domain_pattern = config.domain_pattern
            self.main_domain = config.main_domain
            self.domains = list(config.domains)
            self.base_domain = config.base_domain
            self.base_list_url = config.base_list_url
            if config.categories:
                self.CATEGORIES = config.categories
        else:
            # 向后兼容：子类手动设置各属性
            self.check_resource_link = True
            self.domains = []
            self.base_domain = ""
            self.base_list_url = ""
            self.max_consecutive_existing = 15

    def _get_full_list_url(self, page_num):
        """子类可覆盖，默认格式 base_list_url.format(class, page)"""
        return _safe_format_url_template(
            self.base_list_url, getattr(self, "base_domain", ""),
            self.current_class, page_num, positional_order=("cat", "page")
        )

    @staticmethod
    def _find_detail_list_ul(soup, preferred_classes=(), container_classes=()):
        """统一筛选列表 ul：排除分页控件，并要求包含详情链接。"""
        candidates = []
        seen_ids = set()

        def _add(ul):
            if ul is not None and id(ul) not in seen_ids:
                seen_ids.add(id(ul))
                candidates.append(ul)

        for class_name in preferred_classes:
            for ul in soup.find_all('ul', class_=class_name):
                _add(ul)
        for class_name in container_classes:
            for container in soup.find_all('div', class_=class_name):
                _add(container.find('ul'))
        for ul in soup.find_all('ul'):
            _add(ul)

        detail_link_pattern = re.compile(r'(/html/|movie\.php\?)', re.IGNORECASE)
        for ul in candidates:
            classes = ul.get('class') or []
            if any('pagination' in str(cls).lower() for cls in classes):
                continue
            if ul.find('a', href=detail_link_pattern):
                return ul
        return None

    def fetch_list_page(self, page_num, retry_with_main=True):
        """请求列表页并解密 HTML，支持域名轮换重试和自动域名发现"""
        if not self.domains:
            if not getattr(self, '_fetch_domains_from_main_station', None) or not self._fetch_domains_from_main_station():
                self.log.warning("[!] 域名列表为空且从主站获取失败，无法继续抓取")
                return None

        consecutive_ssl_or_403_domains = 0

        for _ in range(len(self.domains)):
            url = self._get_full_list_url(page_num)
            headers = self._build_headers()
            redirect_content = None
            domain_hit_anti_bot = False

            for attempt in range(3):
                proxies = None
                if attempt < 2:
                    from config import get_effective_proxy, is_proxy_manager_enabled
                    proxies = get_effective_proxy(source=self.source_name)

                try:
                    response = requests.get(url, headers=headers, timeout=(4.0, 15), proxies=proxies, impersonate="chrome120")
                    if response.status_code == 200:
                        if "var __data__" in response.text or "list_items" in response.text:
                            return response.text
                        decrypted = self.decrypt_html(response.text)
                        if decrypted and "正在检测" not in decrypted and "403 Forbidden" not in decrypted:
                            return decrypted
                        if decrypted and ("正在检测" in decrypted or "403 Forbidden" in decrypted or "js.php?jump" in decrypted or "available_domain" in decrypted):
                            redirect_content = decrypted
                        elif "正在检测" in response.text or "403 Forbidden" in response.text or "js.php?jump" in response.text or "available_domain" in response.text:
                            redirect_content = response.text
                    elif response.status_code == 403:
                        self.log.warning("[!] 列表页返回 403，疑似触发反爬: %s", url)
                        if response.text and ("js.php?jump" in response.text or "atob" in response.text):
                            redirect_content = response.text
                        domain_hit_anti_bot = True
                        if proxies and is_proxy_manager_enabled():
                            from utils.proxy_manager import get_proxy_manager
                            manager = get_proxy_manager()
                            if manager:
                                self._report_proxy_failure(proxies, manager)
                        break
                except Exception as e:
                    err_msg = str(e).lower()
                    if "ssl" in err_msg or "tls" in err_msg or "certificate" in err_msg or "handshake" in err_msg or "403" in err_msg:
                        self.log.warning("[!] 请求列表页发生 TLS/SSL 连接异常或反爬 (%s): %s", url, e)
                        domain_hit_anti_bot = True
                    if proxies and is_proxy_manager_enabled():
                        from utils.proxy_manager import get_proxy_manager
                        manager = get_proxy_manager()
                        if manager:
                            self._report_proxy_failure(proxies, manager)
                time.sleep(random.uniform(1.5, 3.0))

            if domain_hit_anti_bot:
                consecutive_ssl_or_403_domains += 1
                # 如果连续 2 个域名都遇到 403/SSL 握手重置，提前尝试从主站拉取最新可用镜像
                if consecutive_ssl_or_403_domains >= 2 and getattr(self, 'main_domain', None) and retry_with_main:
                    self.log.warning("[!] 连续多个镜像域名触发 403/TLS 异常，提前尝试从主站拉取最新域名列表...")
                    if self._fetch_domains_from_main_station():
                        self.log.info("[+] 成功从主站拉取到新域名，开始重新尝试请求列表页...")
                        return self.fetch_list_page(page_num, retry_with_main=False)

            # Playwright 兜底
            self.log.info("[*] 使用 Playwright 兜底访问列表页: %s", url)
            page = None
            try:
                _, _, context = self._get_thread_resources()
                page = context.new_page()
                page.goto(url, timeout=15000, wait_until="domcontentloaded")
                time.sleep(random.uniform(2.0, 4.0))
                html = page.content()
                if "var __data__" in html or "list_items" in html or self._is_valid_list_page(html):
                    return html
                decrypted = self.decrypt_html(html)
                if decrypted and "正在检测" not in decrypted and "403 Forbidden" not in decrypted:
                    return decrypted
                if decrypted and ("正在检测" in decrypted or "403 Forbidden" in decrypted or "js.php?jump" in decrypted or "available_domain" in decrypted):
                    redirect_content = decrypted
                elif "正在检测" in html or "403 Forbidden" in html or "js.php?jump" in html or "available_domain" in html:
                    redirect_content = html
            except Exception as e:
                self.log.error("[-] Playwright 兜底抓取列表页异常: %s", e)
                if is_proxy_manager_enabled():
                    from utils.proxy_manager import get_proxy_manager
                    manager = get_proxy_manager()
                    if manager:
                        proxy_url = manager._thread_proxy_map.get(threading.get_ident())
                        if proxy_url:
                            manager.report_failure(proxy_url, source=self.source_name)
                self._destroy_thread_resources()
            finally:
                # M9：异常、早停和正常返回前都关闭列表页，避免长跑累积 Page 资源。
                if page is not None:
                    try:
                        page.close()
                    except Exception:
                        pass

            if redirect_content and self._update_domains_from_redirect(redirect_content):
                self.log.info("[+] 域名列表已更新，使用新域名重试...")
                continue

            self.log.warning("[!] 当前域名疑似被封，冷却等待后切换...")
            time.sleep(random.uniform(4.0, 8.0))
            self._rotate_domain()

        if getattr(self, 'main_domain', None) and retry_with_main:
            self.log.warning("[!] %s 所有现有镜像域名均尝试失败，尝试从主站更新域名列表...", self.source_name.upper())
            if self._fetch_domains_from_main_station():
                self.log.info("[+] 成功从主站拉取到新域名，开始重新尝试请求列表页...")
                return self.fetch_list_page(page_num, retry_with_main=False)
        return None

    def _is_valid_list_page(self, html):
        """子类覆盖：判断 Playwright 兜底时页面是否有效"""
        if not html:
            return False
        return "var __data__" in html or "list_items" in html or 'class="movie_list"' in html or 'class="videos-list"' in html or 'class="list"' in html or "class='list'" in html or 'class="bt_ul"' in html or "list.php" in html

    def parse_spa_list_items(self, list_page_content: str) -> Optional[List[dict]]:
        """从新版 SPA 列表页中解析条目，若非 SPA 页面返回 None"""
        spa_data = self.extract_spa_data(list_page_content)
        if not spa_data or "list_items" not in spa_data:
            return None
        items = spa_data.get("list_items", [])
        parsed_items = []
        from urllib.parse import urljoin
        for item in items:
            # H9: SPA 列表可能混入 null/字符串等脏元素，非 dict 直接跳过
            if not isinstance(item, dict):
                continue
            link = item.get("link", "")
            if not link or "open.php" in link:
                continue
            url = urljoin(self.base_domain, link)
            # M8：decrypt_title 解码失败会返回原始密文，只有返回值不同于输入时才采用，
            # 否则回退明文 title，避免把 Base64 当标题写库。
            encrypted_title = str(item.get("title_enc", "") or "").strip()
            decoded_title = self.decrypt_title(encrypted_title)
            title = decoded_title if decoded_title and decoded_title != encrypted_title else str(item.get("title", "") or "")
            if not title:
                continue
            date_str = item.get("date", "")
            parsed_items.append({
                'title': title,
                'url': url,
                'date_str': date_str,
                'class_name': self.current_class
            })
        return parsed_items

    def parse_list_page(self, list_page_content, page_num):
        """通用列表页解析：优先解析新版 SPA JSON 数据"""
        items = self.parse_spa_list_items(list_page_content)
        if items is not None:
            return items
        return []

    def get_categories(self):
        """返回要爬取的分类列表，覆盖父类"""
        return self.CATEGORIES or ["guochan"]

    def before_category_crawl(self, category):
        """爬取分类前的准备工作，覆盖父类"""
        self.current_class = category
        # 切换板块时重置并主动轮换到未冷却的活跃镜像域名，释放旧连接
        if hasattr(self, "domains") and len(self.domains) > 1:
            self._rotate_domain()
            self.log.info("[*] 切换至板块 [%s]，已主动轮换基准域名为: %s", category, self.base_domain)
        if hasattr(self, "_destroy_thread_resources"):
            self._destroy_thread_resources()

    def get_default_max_workers(self):
        """根据爬虫类型获取默认并发数，覆盖父类"""
        import os as _os
        if _os.environ.get("GITHUB_ACTIONS") == "true":
            return 4  # CI 环境降级到 4 workers，避免 OOM
        if self.no_pdf:
            return 30
        return 8

    # ------------------------------------------------------------------ #
    #  以下为子类可覆盖的钩子方法，用于 process_sub_page_if_needed() 中的差异化逻辑
    # ------------------------------------------------------------------ #

    def _fetch_magnet_from_download_page(self, download_url, referer_url):
        """请求下载页并解密提取磁力链接（通用兜底实现）"""
        headers = self._build_headers(referer=referer_url)
        max_retries = self.max_retries
        for attempt in range(max_retries):
            proxies = None
            if attempt < max_retries - 1:
                from config import get_effective_proxy
                proxies = get_effective_proxy(source=self.source_name)
            try:
                response = requests.get(download_url, headers=headers, timeout=(4.0, 15), proxies=proxies, impersonate="chrome120")
                if response.status_code == 200:
                    # decrypt_html 在页面不含超长 Base64 密文时返回 None（如明文下载页），
                    # 直接交给 re.search 会抛 TypeError 导致磁力永远提取不到，这里回退到原始响应。
                    clean_html = self.decrypt_html(response.text) or response.text
                    magnet_match = re.search(r"magnet:\?xt=urn:btih:[A-Za-z0-9]+", clean_html)
                    if magnet_match:
                        return magnet_match.group(0)
                    magnet_match = re.search(r"magnet:\?[^\s'\"<>\)]+", clean_html)
                    if magnet_match:
                        return magnet_match.group(0)
            except Exception as e:
                self.log.warning("[!] 请求下载页面异常 (尝试 %s/%s): %s", attempt + 1, max_retries, e)
                from config import is_proxy_manager_enabled
                if proxies and is_proxy_manager_enabled():
                    from utils.proxy_manager import get_proxy_manager
                    manager = get_proxy_manager()
                    if manager:
                        self._report_proxy_failure(proxies, manager)
            time.sleep(random.uniform(1.0, 2.5))
        return ""

    def _is_valid_detail_page(self, html):
        """子类覆盖：判断 Playwright 兜底时详情页是否有效"""
        if not html:
            return False
        return "var __data__" in html or "magnet:?" in html or "【发布时间】" in html or "【影片格式】" in html or "torrent-description" in html or "panel-title" in html or "download.php" in html

    def _should_rewrite_url(self, netloc):
        """子类覆盖：判断是否应使用当前域名重写 URL（用于域名轮换）"""
        return any(d in netloc for d in self.domains)

    def _get_category_map(self):
        """子类覆盖：返回分类名称映射字典 e.g. {'guochan': '国产', ...}"""
        return {}

    def _extract_detail_metadata(self, detail_html, raw_item):
        """从详情页提取发布时间、大小、格式

        子类可覆盖以支持自定义提取逻辑（如不同的 HTML 结构）。
        默认尝试匹配通用格式 【发布时间】/【影片大小】/【影片格式】

        Returns:
            (date_str, size_val, res_format) 三元组
        """
        date_str = str((raw_item.get('date_str') if isinstance(raw_item, dict) else None) or '')
        size_val = ""
        res_format = ""

        # M11：兼容详情页元数据使用全角或半角冒号。
        date_match = re.search(r"【发布时间】[:：]\s*(\d{4}-\d{2}-\d{2})", detail_html)
        if date_match:
            date_str = date_match.group(1)
        size_match = re.search(r"【影片大小】[:：]\s*([^<]+)", detail_html)
        if size_match:
            size_val = size_match.group(1).strip()
        format_match = re.search(r"【影片格式】[:：]\s*([^<]+)", detail_html)
        if format_match:
            res_format = format_match.group(1).strip()

        return date_str, size_val, res_format

    # ------------------------------------------------------------------ #
    #  统一的详情页处理流程（替代子类中的重复实现）
    # ------------------------------------------------------------------ #

    def process_sub_page_if_needed(self, raw_item, idx):
        """请求详情页，解析资源元数据并生成 PDF，支持域名轮换重试

        通过调用 _is_valid_detail_page / _should_rewrite_url / _get_category_map
        / _extract_detail_metadata 等钩子方法处理站点差异。
        """
        original_url = raw_item['url']
        is_existing = False

        # 每个详情页请求前随机延迟，模拟人类浏览行为
        if getattr(self, 'no_pdf', False):
            time.sleep(random.uniform(0.3, 0.8))
        else:
            time.sleep(random.uniform(2.0, 5.0))

        detail_html = None
        url = original_url

        # 最多尝试轮换所有域名的次数
        for _ in range(len(self.domains)):
            from urllib.parse import urlparse, urlunparse
            parsed_url = urlparse(original_url)
            with self._domain_lock:
                current_base = self.base_domain
            parsed_base = urlparse(current_base)
            if self._should_rewrite_url(parsed_url.netloc):
                parsed_url = parsed_url._replace(netloc=parsed_base.netloc, scheme=parsed_base.scheme)
                url = urlunparse(parsed_url)
            else:
                url = original_url

            try:
                list_url = self.base_list_url.format(cat=self.current_class, page=1)
            except (KeyError, ValueError, IndexError):
                try:
                    list_url = self.base_list_url.format(self.current_class, 1)
                except Exception:
                    list_url = self.base_list_url
                    if "{cat}" in list_url:
                        list_url = list_url.replace("{cat}", str(self.current_class))
                    elif "{}" in list_url:
                        list_url = list_url.replace("{}", str(self.current_class), 1)
                    if "{page}" in list_url:
                        list_url = list_url.replace("{page}", "1")
                    elif "{}" in list_url:
                        list_url = list_url.replace("{}", "1", 1)
            headers = self._build_headers(referer=list_url)
            redirect_content = None

            # 1. 优先使用 requests
            max_retries = self.max_retries
            for attempt in range(max_retries):
                proxies = None
                if attempt < max_retries - 1:
                    from config import get_effective_proxy
                    proxies = get_effective_proxy(source=self.source_name)

                try:
                    response = requests.get(url, headers=headers, timeout=(4.0, 15), proxies=proxies, impersonate="chrome120")
                    if response.status_code == 200:
                        if "var __data__" in response.text or "magnet:?" in response.text:
                            detail_html = response.text
                            break
                        decrypted = self.decrypt_html(response.text)
                        if decrypted and "正在检测" not in decrypted and "403 Forbidden" not in decrypted:
                            detail_html = decrypted
                            break
                        if decrypted and ("正在检测" in decrypted or "403 Forbidden" in decrypted or "js.php?jump" in decrypted or "available_domain" in decrypted):
                            redirect_content = decrypted
                        elif "正在检测" in response.text or "403 Forbidden" in response.text or "js.php?jump" in response.text or "available_domain" in response.text:
                            redirect_content = response.text
                    elif response.status_code == 403:
                        self.log.warning("[!] 详情页返回 403，疑似触发反爬: %s", url)
                        if response.text and ("js.php?jump" in response.text or "atob" in response.text):
                            redirect_content = response.text
                        break
                except Exception as e:
                    # E3: 与 fetch_list_page 保持一致，异常必须记录并上报失效代理，
                    # 否则坏代理会一直留在池中被反复抽中，详情页持续失败却无任何信号。
                    self.log.warning("[!] 请求详情页发生异常 (%s): %s", url, e)
                    from config import is_proxy_manager_enabled
                    if proxies and is_proxy_manager_enabled():
                        from utils.proxy_manager import get_proxy_manager
                        manager = get_proxy_manager()
                        if manager:
                            self._report_proxy_failure(proxies, manager)
                if attempt < max_retries - 1:
                    time.sleep(random.uniform(2.0, 4.0))

            if detail_html:
                break

            # 2. 兜底使用 Playwright
            if not detail_html:
                page = None
                try:
                    _, _, context = self._get_thread_resources()
                    page = context.new_page()
                    page.goto(url, timeout=15000, wait_until="domcontentloaded")
                    time.sleep(random.uniform(2.0, 4.0))
                    html = page.content()
                    if "var __data__" in html or "magnet:?" in html or self._is_valid_detail_page(html):
                        detail_html = html
                        break
                    else:
                        decrypted = self.decrypt_html(html)
                        if decrypted and "正在检测" not in decrypted and "403 Forbidden" not in decrypted:
                            detail_html = decrypted
                            break
                        if decrypted and ("正在检测" in decrypted or "403 Forbidden" in decrypted or "js.php?jump" in decrypted or "available_domain" in decrypted):
                            redirect_content = decrypted
                        elif "正在检测" in html or "403 Forbidden" in html or "js.php?jump" in html or "available_domain" in html:
                            redirect_content = html
                except Exception as e:
                    self.log.error("[-] Playwright 兜底抓取详情页异常 (%s): %s", url, e)
                finally:
                    if page is not None:
                        try:
                            page.close()
                        except Exception:
                            pass

            if detail_html:
                break

            # 尝试从跳转页面提取最新域名
            if redirect_content and self._update_domains_from_redirect(redirect_content):
                continue

            # 当前域名请求失败，冷却等待后轮换域名重试
            time.sleep(random.uniform(5.0, 10.0))
            self._rotate_domain()

        if not detail_html:
            self.log.error("[%s] ❌ 详情页抓取失败 (最终 URL: %s)", idx, url)
            return False, None

        # 提取磁力链接与元数据
        spa_data = self.extract_spa_data(detail_html)
        magnet_link = ""
        date_str = str(raw_item.get('date_str', '') or '') if isinstance(raw_item, dict) else ''
        size_val = ""
        res_format = ""

        if spa_data:
            magnet_link = spa_data.get("magnet", "")
            date_val = spa_data.get("date", "")
            if date_val:
                date_str = date_val
            size_val = spa_data.get("size", "")
            res_format = spa_data.get("resolution", "")
            enc_title = str(spa_data.get("title_enc", "") or "").strip()
            dec_title = self.decrypt_title(enc_title)
            if dec_title and dec_title != enc_title:
                raw_item['title'] = dec_title

        if not magnet_link:
            magnet_match = re.search(r"magnet:\?xt=urn:btih:[A-Za-z0-9]+", detail_html)
            if magnet_match:
                magnet_link = magnet_match.group(0)
            else:
                magnet_match = re.search(r"magnet:\?[^\s'\"<>\)]+", detail_html)
                if magnet_match:
                    magnet_link = magnet_match.group(0)

        if not magnet_link:
            # 兼容 download.php 跳转提取磁力
            download_match = re.search(r'href=["\'](/download\.php\?[^"\']+)["\']', detail_html)
            if download_match and hasattr(self, '_fetch_magnet_from_download_page'):
                from urllib.parse import urljoin
                download_url = urljoin(url, download_match.group(1))
                magnet_link = self._fetch_magnet_from_download_page(download_url, url)

        if not magnet_link:
            self.log.error("[%s] ❌ 详情页未找到磁力链接: %s", idx, original_url)
            return False, None

        if (
            not size_val
            or not res_format
            or not re.match(r'^\d{4}-\d{2}-\d{2}', str(date_str or "").strip())
        ):
            d_str, s_val, r_fmt = self._extract_detail_metadata(detail_html, raw_item)
            # 列表页日期常只有 MM-DD，详情页若解析出完整 YYYY-MM-DD，
            # 应优先采用完整日期，避免跨年抓取时年份推断错误。
            if d_str:
                d_full = str(d_str).strip()
                d_current = str(date_str or "").strip()
                if d_full and (
                    not re.match(r'^\d{4}-\d{2}-\d{2}', d_current)
                    and re.match(r'^\d{4}-\d{2}-\d{2}', d_full)
                ):
                    date_str = d_full
            if not size_val and s_val:
                size_val = s_val
            if not res_format and r_fmt:
                res_format = r_fmt

        item_title = str((raw_item.get('title') if isinstance(raw_item, dict) else '') or '')
        category_map = self._get_category_map()
        category_value = raw_item.get('class_name', '') if isinstance(raw_item, dict) else ''
        category = category_map.get(category_value, category_value)

        data = self.clean_common_metadata(
            title=item_title,
            date_str=date_str,
            resource_link=magnet_link,
            category=category,
            # 域名轮换只用于本次请求/PDF 渲染；落库必须保留列表页给出的原始 URL，
            # 否则同一资源在不同镜像域名下会被写成新 URL 重复入库。
            url=original_url,
            pikpak_link='',
            pdf_path=''
        )

        if size_val:
            data['size'] = size_val
        if res_format:
            data['resource_format'] = res_format

        # === 提前去重：在 PDF 生成前检查磁力链接是否已存在 ===
        if self.check_resource_link and magnet_link:
            existing_links = self.db_manager.filter_existing_resource_links([magnet_link])
            if magnet_link in existing_links:
                self.log.info("[%s] 磁力链接已存在，跳过 PDF 生成: %s...", idx, magnet_link[:60])
                data['source'] = self.source_name
                return True, data

        # 处理 PDF 文件生成（测试模式跳过，番号/日语过滤跳过）
        if (self.skip_fanhao and has_fanhao(item_title)) or (self.skip_japanese and is_japanese(item_title)):
            self.log.info("[%s] 详情页标题命中番号/日语过滤，跳过 PDF 生成: %s", idx, item_title[:40])
        elif self.is_test:
            self.log.info("-> 测试模式下跳过保存 PDF 以节省时间")
        else:
            data['pdf_path'] = self.retry_generate_pdf(
                url, date_str, item_title,
                no_proxy_last=True
            )

        self.log.info("[%s] ✅ 抓取成功: %s", idx, data.get('title', '')[:60])
        return is_existing, data
