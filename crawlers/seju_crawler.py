import re
import threading
import time
import random
from urllib.parse import urlparse, urljoin
from bs4 import BeautifulSoup
from crawlers.base_crawler import PlaywrightBaseCrawler
from utils.date_parser import parse_date
from utils.fanhao_filter import has_fanhao
from utils.lang_filter import is_japanese
from utils.proxy_manager import get_proxy_manager
from utils.logger import get_logger
from utils.resource_link_cleaner import clean_resource_lines

logger = get_logger(__name__)


class SejuCrawler(PlaywrightBaseCrawler):
    default_end_page = 4
    default_workers = 8

    def __init__(self, db_manager):
        super().__init__(db_manager, "seju")
        self.base_url = "https://seju.life/page/{}/"
        self.target_domain = "seju.life"
        self.use_persistent_context = True
        self.proxy_test_url = "https://seju.life/"
        self.thread_local = threading.local()
        
        from utils.pdf_generator import build_pdf_render_config
        self.pdf_config = build_pdf_render_config("seju")

    def get_list_url(self, page_num):
        """获取指定页码的列表页 URL，针对第一页避免 301 重定向"""
        if page_num == 1:
            return "https://seju.life/"
        return self.base_url.format(page_num)

    def _wait_for_cloudflare_bypass(self, page, timeout_sec=60):
        """检测并等待 Cloudflare Challenge (Just a moment...) 页面自动通过。

        Challenge 页面通常直接托管在站点自身域名下，URL 里并不包含
        "cloudflare"，因此不能先等「URL 不含 cloudflare」——那样在页面刚加载时
        条件立即成立，会直接判定已放行，真正用于检查标题的轮询分支永远不会执行，
        后续拿到的仍是验证页面 HTML。
        正确做法：先检查标题/URL 判断是否处于验证页，确认处于验证页后再轮询等待。
        """
        from config import is_local_mode

        def _is_challenge() -> bool:
            try:
                title = page.title() or ""
                if "Just a moment" in title or "Attention Required" in title:
                    return True
                url = (page.url or "").lower()
                return "challenges.cloudflare.com" in url
            except Exception:
                return False

        if not _is_challenge():
            return True

        if is_local_mode():
            self.log.warning("[!] 【有头辅助提示】检测到 Cloudflare 验证页，若长时间未通过，请在浏览器窗口中手动完成验证。")

        start_time = time.time()
        while time.time() - start_time < timeout_sec:
            try:
                page.wait_for_load_state("domcontentloaded", timeout=5000)
            except Exception:
                pass
            time.sleep(2.0)
            if not _is_challenge():
                self.log.info("[+] 已通过 Cloudflare 验证。当前 Title: '%s', URL: %s", page.title(), page.url)
                return True
        return False

    def _destroy_thread_resources(self):
        super()._destroy_thread_resources()
        if hasattr(self.thread_local, "list_page"):
            del self.thread_local.list_page

    def fetch_list_page(self, page_num):
        """使用 Playwright 加载列表页并返回当前 HTML 文本"""
        list_url = self.get_list_url(page_num)
        self.log.info("[*] 正在访问列表页: %s", list_url)
        try:
            _, _, context = self._get_thread_resources()
            if not hasattr(self.thread_local, "list_page") or self.thread_local.list_page.is_closed():
                self.thread_local.list_page = context.new_page()
            
            page = self.thread_local.list_page
            page.goto(list_url, timeout=60000, wait_until="domcontentloaded")
            
            # 检测并等待 Cloudflare 盾通过
            bypassed = self._wait_for_cloudflare_bypass(page)
            if not bypassed:
                self.log.warning("[!] Cloudflare 解盾超时，放弃本次列表页抓取: %s", list_url)
                return None
            
            time.sleep(random.uniform(2, 4))
            return page.content()
        except Exception as e:
            self.log.error("[-] Playwright 列表页 %s 抓取异常: %s", list_url, e)
            from config import is_proxy_manager_enabled
            if is_proxy_manager_enabled():
                manager = get_proxy_manager()
                if manager:
                    proxy_url = manager._thread_proxy_map.get(threading.get_ident())
                    if proxy_url:
                        manager.report_failure(proxy_url, source=self.source_name)
            self._destroy_thread_resources()
            return None

    def parse_list_page(self, list_page_html, page_num):
        """解析列表页卡片，提取条目信息（包含标题与详情页 URL）"""
        if not list_page_html:
            return []
        
        soup = BeautifulSoup(list_page_html, 'html.parser')
        articles = soup.select('div.content article')
        card_count = len(articles)
        
        if card_count == 0:
            self.log.warning("[!] 警告：页面 %s 未找到任何卡片。", page_num)
            preview = list_page_html[:300].replace('\n', ' ')
            self.log.warning("[!] 页面 HTML 预览: %s", preview)

        parsed_items = []
        list_url = self.get_list_url(page_num)
        for i, card in enumerate(articles):
            try:
                card_title_node = card.select_one('header h2 a')
                if not card_title_node:
                    continue
                sub_url_path = card_title_node.get('href')
                if not sub_url_path:
                    continue
                full_url = urljoin(list_url, sub_url_path)
                title = card_title_node.get_text().strip() or card_title_node.get('title', '').strip()
                parsed_items.append({
                    'url': full_url,
                    'title': title
                })
            except Exception as e:
                self.log.error("[-] 解析第 %s 个卡片链接时出错: %s", i + 1, e)
        return parsed_items

    # _save_pdf 逻辑已抽象到 base_crawler.py 和 utils/pdf_generator.py 中

    def _fetch_sub_page(self, sub_url):
        """获取子页面内容，支持自定义重试次数"""
        html_text = None
        current_url = sub_url
        sub_page = None
        last_err = None
        success = False  # L14: 成功时保留 page 给调用方复用，失败路径统一关闭
        max_retries = getattr(self, 'max_retries', 3)
        try:
            for attempt in range(1, max_retries + 1):
                if attempt > 1:
                    self.log.info("[*] 第 %s/%s 次重试抓取子页面: %s", attempt, max_retries, sub_url)
                    if sub_page:
                        try:
                            if hasattr(sub_page, 'is_closed') and not sub_page.is_closed():
                                sub_page.close()
                        except Exception:
                            pass
                        sub_page = None
                    self._destroy_thread_resources()
                    time.sleep(random.uniform(2.0, 4.0))
                try:
                    no_proxy = (attempt == max_retries)
                    _, _, context = self._get_thread_resources(no_proxy=no_proxy)
                    sub_page = context.new_page()
                    sub_page.goto(sub_url, timeout=60000, wait_until="domcontentloaded")
                    
                    # 检测并等待 Cloudflare 盾通过
                    bypassed = self._wait_for_cloudflare_bypass(sub_page)
                    if not bypassed:
                        self.log.warning("[!] Cloudflare 解盾超时，丢弃本次子页面内容并重试: %s", sub_url)
                        try:
                            if sub_page and hasattr(sub_page, 'is_closed') and not sub_page.is_closed():
                                sub_page.close()
                        except Exception:
                            pass
                        sub_page = None
                        continue
                    
                    try:
                        sub_page.wait_for_load_state("load", timeout=15000)
                    except Exception as wait_err:
                        self.log.warning("[!] 等待 load 状态超时，继续处理: %s", wait_err)
                    
                    # 等待网络静止让图片完全加载，对直接生成 PDF 至关重要
                    try:
                        sub_page.wait_for_load_state("networkidle", timeout=15000)
                    except Exception as wait_idle:
                        self.log.info("[*] 等待 networkidle 状态超时，继续处理: %s", wait_idle)
                        
                    time.sleep(random.uniform(2.0, 4.0))
                    
                    current_url = sub_page.url
                    html_text = sub_page.content()
                    success = True
                    return html_text, current_url, sub_page
                except Exception as err:
                    last_err = err
                    self.log.error("[-] 使用 Playwright 抓取子页面 %s 异常 (第 %s/%s 次): %s", sub_url, attempt, max_retries, err)
                    from config import is_proxy_manager_enabled
                    if is_proxy_manager_enabled():
                        manager = get_proxy_manager()
                        if manager:
                            proxy_url = manager._thread_proxy_map.get(threading.get_ident())
                            if proxy_url:
                                manager.report_failure(proxy_url, source=self.source_name)
            
            # 所有重试均失败
            self.log.error("[-] 子页面 %s 抓取失败（%s 次重试均已耗尽）: %s", sub_url, max_retries, last_err)
            self._destroy_thread_resources()
            return None, None, None
        finally:
            # L14: 失败路径（含末次重试异常）统一关闭最后一次尝试创建的 sub_page；
            # 成功时 sub_page 交给调用方复用生成 PDF，不在此关闭。
            if not success and sub_page:
                try:
                    if hasattr(sub_page, 'is_closed') and not sub_page.is_closed():
                        sub_page.close()
                except Exception:
                    pass

    def _parse_sub_page(self, html_text, current_url):
        """解析子页面元数据"""
        parsed_url = urlparse(current_url)
        is_external = self.target_domain not in parsed_url.netloc

        if is_external:
            self.log.info("检测到跳转至外部网站: %s", current_url)
            soup = BeautifulSoup(html_text, 'html.parser')
            title = soup.title.string.strip() if soup.title and soup.title.string else "外部链接"
            pub_time = ""
            category = "外部跳转"
            res_link = current_url
            link_type = "外链"
        else:
            soup = BeautifulSoup(html_text, 'html.parser')
            title_node = soup.select_one('h1.article-title a') or soup.select_one('h1.article-title')
            title = title_node.get_text().strip() if title_node else "无标题"

            time_node = soup.select_one('header.article-header div.meta time')
            pub_time_raw = time_node.get_text().strip() if time_node else ""
            if not pub_time_raw and time_node and time_node.get('datetime'):
                pub_time_raw = time_node.get('datetime').strip()
            
            pub_time_cleaned = pub_time_raw.replace('С', '小').replace('ʱ', '时').replace('ǰ', '前')
            _, pub_time = parse_date(pub_time_cleaned)

            category = "Video"
            meta_spans = soup.select('header.article-header div.meta span')
            if meta_spans:
                for span in meta_spans:
                    text = span.get_text().strip()
                    if not text or text.isdigit():
                        continue
                    # meta 区可能混入绝对日期、相对时间、浏览量等，不能把
                    # 第一个非纯数字 span 直接当分类。
                    if re.search(r'\d{4}[-/年]\d{1,2}[-/月]\d{1,2}', text):
                        continue
                    if re.search(r'\d+\s*(小时|分钟|天|秒|前)', text) or "Сʱ" in text:
                        continue
                    if text in ("昨天", "前天", "今天", "刚刚"):
                        continue
                    category = text
                    break

            content_div = soup.select_one('article.article-content')
            p_texts = []
            if content_div:
                for p in content_div.find_all('p'):
                    p_t = p.get_text().strip()
                    if p_t:
                        p_texts.append(p_t)
            
            cleaned_p_texts = [t for t in p_texts if t]
            if len(cleaned_p_texts) > 1:
                # 剔除首部纯标签行（如 "115 ed2k:"）与尾部说明行（如 "ed2k请用115保存…"）
                cleaned_p_texts = clean_resource_lines(cleaned_p_texts)

            res_link = "\n".join(cleaned_p_texts)
            link_type = ""

        data = self.clean_common_metadata(
            title=title,
            date_str=pub_time,
            resource_link=res_link,
            category=category,
            url=current_url,
            pdf_path=''
        )
        data['link_type'] = link_type
        
        return data

    def _generate_pdf_for_sub_page(self, current_url, pub_time, title, page=None):
        """为子页面生成 PDF

        传入 page 时直接复用已完成 Cloudflare 解盾并等待 networkidle 的页面，
        避免重新导航拿到 "Just a moment..." 拦截页被打进 PDF（同时省一次整页加载）。
        """
        if getattr(self, 'no_pdf', False):
            self.log.info("-> 启用了 no_pdf 模式，跳过 PDF 渲染和保存")
            return ""
        if (self.skip_fanhao and has_fanhao(title)) or (self.skip_japanese and is_japanese(title)):
            self.log.info("-> 标题命中番号/日语过滤，跳过 PDF 渲染和保存: %s", title[:40])
            return ""
        
        pdf_date = pub_time if pub_time and pub_time != "Unknown_Date" else "Unknown_Date"
        if page is not None:
            # 复用页面时不能销毁线程资源（会把待渲染页面一起关掉），
            # 也不需要直连兜底：page.pdf 只做本地渲染，不再发起新的导航请求。
            saved_path = self.retry_generate_pdf(
                page, pdf_date, title, no_proxy_last=False, destroy_on_retry=False
            )
            if not saved_path:
                # 页面已崩溃/被关闭等极端情况下，回退到重新导航（旧的兜底路径）
                self.log.warning("复用已解盾页面生成 PDF 失败，回退为重新导航生成...")
                saved_path = self.retry_generate_pdf(current_url, pdf_date, title, no_proxy_last=True)
        else:
            saved_path = self.retry_generate_pdf(current_url, pdf_date, title, no_proxy_last=True)
        return saved_path

    def process_sub_page_if_needed(self, raw_item, idx):
        """处理单个子网页，提取信息并保存 PDF (纯 Playwright 实现)"""
        sub_url = raw_item['url'] if isinstance(raw_item, dict) else raw_item
        is_existing = False
        html_text, current_url, sub_page = self._fetch_sub_page(sub_url)

        if not html_text:
            if sub_page:
                try:
                    sub_page.close()
                except Exception:
                    pass
            self.log.error("[%s] ❌ 子页面抓取失败: %s", idx, sub_url)
            return False, None

        parsed_url = urlparse(current_url)
        is_external = self.target_domain not in parsed_url.netloc

        if current_url != sub_url:
            if self.db_manager.check_url_exists(current_url, source=self.source_name) and not self.is_test:
                self.log.info("[%s] 重定向后的真实网址已存在，跳过抓取: %s", idx, current_url)
                if sub_page:
                    try:
                        sub_page.close()
                    except Exception:
                        pass
                return True, None

        try:
            data = self._parse_sub_page(html_text, current_url)
            self.log.info("[%s] ✅ 页面抓取成功: %s | 分类: %s", idx, data['title'], data['category'])

            # M17：内部页没有解析到 resource_link 时直接判失败，避免空链接入库。
            if not is_external and not data.get('resource_link'):
                self.log.error("[%s] ❌ 内部页面未解析到 resource_link，跳过入库: %s", idx, current_url)
                return False, None

            # 针对内部网页，使用当前的 Playwright 页面生成 PDF
            if not is_external:
                saved_path = self._generate_pdf_for_sub_page(
                    current_url, data['publish_time'], data['title'], page=sub_page
                )
                data['pdf_path'] = saved_path
            else:
                self.log.info("-> 外部网站，已跳过 PDF 保存")

            return is_existing, data

        except Exception as e:
            self.log.error("[%s] ❌ 抓取子页面时发生错误: %s %s", idx, sub_url, e)
            import traceback
            traceback.print_exc()
            return False, None
        finally:
            if sub_page:
                try:
                    if hasattr(sub_page, 'is_closed') and not sub_page.is_closed():
                        sub_page.close()
                except Exception as close_err:
                    err_msg = str(close_err).lower()
                    if not any(k in err_msg for k in ["event loop is closed", "target page, context or browser has been closed", "already stopped", "has been closed", "connection closed"]):
                        self.log.warning("[-] 关闭子页面失败: %s", close_err)
            time.sleep(random.uniform(1, 2))
