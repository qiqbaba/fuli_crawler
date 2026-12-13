"""云端与本地缺失 PDF 批量重新生成与补全归档脚本 (fixes/backfill_missing_pdfs.py)

功能说明：
1. 从 Supabase `resources` 表（或本地 SQLite）中检索 `pdf_path` 为空或缺失的历史记录。
2. 使用统一的 Headless Chromium 引擎和各站点定制渲染/去广告规则生成 PDF。
3. 自动将生成的 PDF 上传至 Cloudflare R2（存储键规则为统一的 `pdf/{year}/{filename}.pdf`）。
4. 上传成功后将 R2 相对路径写回 Supabase（或本地 SQLite），实现全自动幂等补全。
5. 支持多线程并发、指定数据源、分批处理与 Dry-Run 预检。

用法示例：
  python fixes/backfill_missing_pdfs.py --batch-size 100 --workers 4
  python fixes/backfill_missing_pdfs.py --source u3c3 --batch-size 50
  python fixes/backfill_missing_pdfs.py --dry-run
"""

import os
import sys
import time
import random
import re
import argparse
import threading
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config
from utils import setup_console_utf8
from utils.logger import get_logger
from utils.browser_factory import browser_factory
from utils.pdf_generator import PDFGenerator, PDFRenderConfig, build_pdf_config_map
from utils.r2_uploader import get_r2_uploader
from utils.db_manager import SupabaseDBManager

logger = get_logger("backfill_missing_pdfs")

# 针对各站点的定制化 PDF 渲染配置
CONFIG_MAP = build_pdf_config_map()

_R2_KEY_PATTERN = re.compile(r"^pdf/20\d{2}/[^\\/]+\.pdf$", re.IGNORECASE)


def _positive_int(value: str) -> int:
    """argparse 类型校验：并发线程数必须是正整数。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"必须是正整数: {value!r}")
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"必须是正整数: {value!r}")
    return parsed


class _RecordingR2Uploader:
    """记录 upload_pdf 实际成功返回的 R2 key，区分 R2 成功与本地回退路径。"""

    def __init__(self, uploader):
        self._uploader = uploader
        self._lock = threading.Lock()
        self._successful_keys = set()

    def upload_pdf(self, local_path: str, remote_key: str) -> str:
        result = self._uploader.upload_pdf(local_path, remote_key)
        if result:
            with self._lock:
                self._successful_keys.add(str(result))
        return result

    def consume(self, key: str) -> bool:
        if not isinstance(key, str) or not _R2_KEY_PATTERN.match(key):
            return False
        with self._lock:
            if key not in self._successful_keys:
                return False
            self._successful_keys.remove(key)
            return True

    def __getattr__(self, name):
        return getattr(self._uploader, name)


class PDFBackfiller:
    def __init__(self, db_manager: SupabaseDBManager, r2_uploader, max_workers: int = 4, delay: float = 0.5, max_pdf_retries: int = 3):
        self.db = db_manager
        self.r2_uploader = r2_uploader
        # PDFGenerator 上传失败时会返回本地回退路径，必须记录 upload_pdf 的真实成功返回值，
        # 写回数据库前只接受本批次确实由 R2 上传接口返回过的对象键。
        self._r2_upload_sink = _RecordingR2Uploader(r2_uploader) if r2_uploader else None
        self.max_workers = max_workers
        self.delay = delay
        self.max_pdf_retries = max(1, max_pdf_retries)
        self.pdf_generator = PDFGenerator(r2_uploader=self._r2_upload_sink)

        self.lock = threading.Lock()
        self.total = 0
        self.processed = 0
        self.success = 0
        self.failed = 0
        self.start_time = 0

    def query_missing_records(self, batch_size: int = 1000, source: str = "all", start_date: str = "") -> list:
        """从 Supabase 查询 pdf_path 为空的记录"""
        logger.info("[*] 正在从 Supabase 检索缺失 PDF 的记录 (source=%s, start_date=%s, batch_size=%s)...",
                    source, start_date or "未限制", batch_size if batch_size > 0 else "全部")

        all_records = []
        page_size = 1000
        offset = 0

        while True:
            # 限制单次拉取量不超过 batch_size
            current_limit = page_size
            if batch_size > 0:
                remaining_needed = batch_size - len(all_records)
                if remaining_needed <= 0:
                    break
                current_limit = min(page_size, remaining_needed)

            # pdf_path 为空字符串或 NULL 都属于缺失；只查 '' 会永久漏掉历史 NULL 记录
            query = self.db.client.table('resources').select('id,title,url,publish_time,source,created_at')\
                .or_('pdf_path.is.null,pdf_path.eq.')\
                .order('created_at', desc=True)\
                .order('id', desc=True)

            if source and source.lower() != "all":
                query = query.eq('source', source.lower())

            if start_date:
                query = query.gte('created_at', f"{start_date}T00:00:00")

            # 带重试的查询
            data = None
            for attempt in range(3):
                try:
                    resp = query.range(offset, offset + current_limit - 1).execute()
                    data = resp.data or []
                    break
                except Exception as query_err:
                    if attempt < 2:
                        time.sleep(2 * (attempt + 1))
                    else:
                        logger.error("[-] 查询 Supabase 失败: %s", query_err)
                        raise query_err

            all_records.extend(data)

            if len(data) < current_limit:
                break
            offset += current_limit

        return all_records

    def _generate_pdf_with_retry(self, url: str, publish_date: str, title: str, source: str, config_item: PDFRenderConfig) -> Optional[str]:
        """对齐主任务 (BaseCrawler.retry_generate_pdf) 的高可靠生成机制
        
        1. 最多尝试 self.max_pdf_retries (默认 3) 次；
        2. 前面几次使用当前线程绑定的独占代理；
        3. 一旦某次尝试失败或超时，立即向代理池惩罚扣分 (report_failure) 并彻底销毁当前线程浏览器 (destroy_thread_resources)；
        4. 下一次尝试自动从代理池无缝分配全新可用代理；
        5. 最后一次尝试（第 3 次）降级为直连 (no_proxy=True)，作为最终高可靠兜底。
        """
        max_retries = self.max_pdf_retries
        last_error = None
        short_title = (title[:25] + '…') if len(title) > 26 else title

        for attempt in range(1, max_retries + 1):
            # 最后一次重试启用直连兜底 (若配置了多轮重试)
            no_proxy = (attempt == max_retries and max_retries > 1)

            if no_proxy:
                logger.warning("[PDF-SAVE]   ⚠️ [第%d/%d次] 前%d次代理均失败，切换直连兜底: 《%s》 (%s)",
                               attempt, max_retries, max_retries - 1, short_title, source)
                # 切换直连前务必销毁旧的代理浏览器
                try:
                    browser_factory.destroy_thread_resources()
                except Exception as clean_err:
                    logger.warning("[PDF-SAVE] 切换直连前清理线程浏览器异常: %s", clean_err)

            context = None
            try:
                _, _, context = browser_factory.create_browser_context(
                    headless=True,
                    source=source,
                    no_proxy=no_proxy
                )
                r2_path = self.pdf_generator.generate_pdf(
                    page_or_context=context,
                    target_url_or_page=url,
                    publish_date=publish_date,
                    title=title,
                    source_name=source,
                    config=config_item
                )

                if r2_path:
                    if attempt > 1:
                        logger.info("[PDF-SAVE]   ✅ [第%d次重试成功] 《%s》 -> %s", attempt, short_title, r2_path)
                    return r2_path
                else:
                    last_error = f"第 {attempt}/{max_retries} 次生成返回空"
                    logger.warning("[PDF-SAVE]   ❌ 第%d/%d次生成返回空: 《%s》", attempt, max_retries, short_title)

            except Exception as ex:
                last_error = f"第 {attempt}/{max_retries} 次生成异常: %s" % ex
                logger.warning("[PDF-SAVE]   ❌ 第%d/%d次生成异常: %s | 《%s》", attempt, max_retries, ex, short_title)

            # 本次尝试失败且非最后一次时，惩罚死代理并销毁当前线程浏览器
            if attempt < max_retries:
                if not no_proxy:
                    try:
                        from utils.proxy_manager import get_proxy_manager
                        from config import is_proxy_manager_enabled
                        if is_proxy_manager_enabled():
                            mgr = get_proxy_manager()
                            if mgr:
                                tid = threading.get_ident()
                                with mgr._lock:
                                    proxy_url = mgr._thread_proxy_map.get(tid)
                                if proxy_url:
                                    mgr.report_failure(proxy_url, source=source)
                    except Exception as report_err:
                        logger.debug("[PDF-SAVE] 代理失败上报异常: %s", report_err, exc_info=True)

                    # 彻底销毁当前线程浏览器，确保下次循环创建新浏览器并绑定新代理
                    try:
                        browser_factory.destroy_thread_resources()
                    except Exception as clean_err:
                        logger.warning("清理当前线程浏览器异常: %s", clean_err)

                time.sleep(random.uniform(1.0, 2.0))

        # 全部重试均失败后，清理当前线程资源，确保不污染后续记录
        try:
            browser_factory.destroy_thread_resources()
        except Exception as clean_err:
            logger.warning("[PDF-SAVE] 全部重试失败后清理线程浏览器异常: %s", clean_err)

        logger.error("[PDF-SAVE]   ❌❌ 《%s》 彻底失败 (共%d次均失败): %s", short_title, max_retries, last_error)
        return None

    def process_record(self, record: dict) -> bool:
        """处理单条记录：生成 PDF（含多轮重试与代理轮换），上传 R2，更新 Supabase

        线程资源清理说明：Playwright 资源只能在创建它的线程内销毁，
        故在本方法最外层 try/finally 中统一清理，保证成功路径与失败路径
        均由创建资源的 worker 线程自行释放，避免浏览器资源残留。
        """
        try:
            rec_id = record.get('id')
            title = record.get('title') or 'untitled'
            url = record.get('url') or ''
            # 提取规范的 YYYY-MM-DD 发布日期；禁止用 \b，避免 ISO 时间戳中的 T 边界导致误匹配
            raw_time = record.get('publish_time') or ''
            if not raw_time or 'unknown' in str(raw_time).lower():
                raw_time = record.get('created_at') or ''

            m_date = re.search(r'(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)', str(raw_time))
            if m_date:
                publish_date = m_date.group(1)
            else:
                publish_date = datetime.now().strftime('%Y-%m-%d')

            source = record.get('source') or 'unknown'

            if not url:
                with self.lock:
                    self.processed += 1
                    self.failed += 1
                return False

            if not self._r2_upload_sink:
                logger.error("[-] 未配置 R2 上传器，禁止把本地路径写回云端 pdf_path ID=%s", rec_id)
                with self.lock:
                    self.processed += 1
                    self.failed += 1
                return False

            # dict.get 的默认值会被急切求值，导致每条记录都无谓构造一次 PDFRenderConfig
            config_item = CONFIG_MAP.get(source) or PDFRenderConfig()
            success = False

            generated_path = self._generate_pdf_with_retry(
                url=url,
                publish_date=publish_date,
                title=title,
                source=source,
                config_item=config_item
            )

            # PDFGenerator 在 R2 上传失败时也会返回本地回退路径，必须只写回本批次
            # upload_pdf 真实成功返回过的 R2 对象键，避免云端死链。
            r2_path = None
            if generated_path:
                if self._r2_upload_sink.consume(generated_path):
                    r2_path = generated_path
                else:
                    logger.warning("[-] PDF 生成返回非 R2 上传键，拒绝写回 ID=%s: %s", rec_id, generated_path)

            if r2_path:
                # 更新 Supabase 记录中的 pdf_path (带重试)
                for attempt in range(3):
                    try:
                        update_resp = self.db.client.table('resources').update({'pdf_path': r2_path}).eq('id', rec_id).execute()
                        # PostgREST 的 count 只有显式请求时才填充，默认恒为 None；
                        # 旧判断 `count is None` 会把 0 行更新（id 不存在 / RLS 拒绝）也当成成功。
                        response_data = getattr(update_resp, 'data', None) or []
                        reported_count = getattr(update_resp, 'count', None)
                        try:
                            reported_count = int(reported_count) if reported_count is not None else 0
                        except (TypeError, ValueError):
                            reported_count = 0
                        if len(response_data) > 0 or reported_count > 0:
                            success = True
                        else:
                            logger.warning("[-] 更新 Supabase 命中 0 行 ID=%s（PDF 已上传但未关联）", rec_id)
                        break
                    except Exception as upd_err:
                        if attempt < 2:
                            time.sleep(1.5)
                        else:
                            logger.warning("[-] 更新 Supabase 失败 ID=%s: %s", rec_id, upd_err)

            with self.lock:
                self.processed += 1
                if success:
                    self.success += 1
                else:
                    self.failed += 1

                now = time.time()
                elapsed = max(0.1, now - self.start_time)
                speed = self.processed / elapsed
                remaining = self.total - self.processed
                eta = remaining / speed if speed > 0 else 0
                pct = (self.processed / self.total * 100) if self.total > 0 else 0

                status_char = "✓" if success else "✗"
                logger.info(
                    "[%s] [%d/%d] (%5.1f%%) 成功:%d 失败:%d | 速度: %.1f/s 剩余: %.0fs | ID=%s %s -> %s",
                    status_char, self.processed, self.total, pct, self.success, self.failed,
                    speed, eta, rec_id, source, r2_path or "FAILED"
                )

            if self.delay > 0:
                time.sleep(self.delay)

            return success
        finally:
            # 无论成功或失败，都由创建资源的当前线程彻底释放浏览器资源
            try:
                browser_factory.destroy_thread_resources()
            except Exception as clean_err:
                logger.warning("[-] 工作线程清理浏览器资源异常: %s", clean_err)

    def run(self, records: list):
        """多线程批量补全"""
        self.total = len(records)
        self.processed = 0
        self.success = 0
        self.failed = 0
        self.start_time = time.time()

        logger.info("[*] 开始执行多线程 PDF 补全: 总记录数 %d, 并发线程 %d", self.total, self.max_workers)

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            futures = [executor.submit(self.process_record, r) for r in records]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    # Future 中逃逸的异常此前只记日志不计数，会导致汇总失败数偏小。
                    logger.error("[-] 线程池任务未捕获异常: %s", e, exc_info=True)
                    with self.lock:
                        self.processed += 1
                        self.failed += 1

        # 兜底清理主线程资源
        try:
            browser_factory.destroy_all_resources()
        except Exception as e:
            logger.warning("[-] 销毁浏览器资源异常: %s", e)

        total_elapsed = time.time() - self.start_time
        logger.info("=" * 60)
        logger.info("[+] PDF 补全任务完成!")
        logger.info("    总记录数:   %d", self.total)
        logger.info("    成功生成:   %d", self.success)
        logger.info("    失败跳过:   %d", self.failed)
        logger.info("    总耗时:     %.1f 秒 (约 %.1f 分钟)", total_elapsed, total_elapsed / 60.0)
        logger.info("=" * 60)


def main():
    setup_console_utf8()
    parser = argparse.ArgumentParser(description="Supabase 缺失 PDF 批量生成与 R2 归档补全工具")
    parser.add_argument("--batch-size", type=int, default=1000, help="单次处理的最大记录数 (默认 1000, 0 表示全部)")
    parser.add_argument("--workers", type=_positive_int, default=4, help="并发线程数 (默认 4，必须为正整数)")
    parser.add_argument("--source", type=str, default="all", help="指定补全来源，如 u3c3 / dashen / all")
    parser.add_argument("--start-date", type=str, default="", help="检索起始日期 (YYYY-MM-DD，默认不限制)")
    parser.add_argument("--delay", type=float, default=0.2, help="单任务间隔延时 (秒)")
    parser.add_argument("--dry-run", action="store_true", help="仅检索并显示待补全记录，不实际生成与上传")
    parser.add_argument("--proxy-start-threshold", type=int, default=250, help="代理池提前启动阈值 (默认 250)")
    parser.add_argument("--refresh-proxy", action="store_true", help="是否强制重新获取并验证代理")
    parser.add_argument("--max-pdf-retries", type=int, default=3, help="单条记录最大 PDF 生成重试次数 (默认 3)")
    parser.add_argument("--no-proxy", action="store_true", default=False, help="禁用所有代理 (直连模式)")

    args = parser.parse_args()

    # 优先设置为 cloud 模式
    if config.SUPABASE_URL and config.SUPABASE_KEY:
        config.set_run_mode('cloud')

    if not config.SUPABASE_URL or not config.SUPABASE_KEY:
        logger.error("[-] 错误: 未配置 SUPABASE_URL 或 SUPABASE_KEY 环境变量")
        sys.exit(1)

    if args.no_proxy:
        from config import set_runtime_proxy
        set_runtime_proxy(proxy_url=None, disable_proxy=True)
        logger.info("[*] 网络代理: 已显式禁用代理 (直连模式)")

    # Dry-Run 前置：只做 Supabase 预检，绝不初始化代理池/R2，避免任何网络副作用。
    r2_uploader = None
    if args.dry_run:
        logger.info("[*] Dry-Run 预检模式: 跳过代理池与 R2 初始化。")
    else:
        # 无 R2 时任何生成成功都会退化为本地相对路径，写回云端必成死链，直接终止。
        r2_uploader = get_r2_uploader()
        if not r2_uploader:
            logger.error("[-] 未配置 R2 环境变量，终止补全以避免把本地路径写回云端 pdf_path；如需仅预检请使用 --dry-run")
            sys.exit(2)

        if config.get_crawler_proxy():
            logger.info("[*] 网络代理: 使用固定代理 %s", config.get_crawler_proxy())
        elif config.is_proxy_manager_enabled():
            logger.info("[*] 网络代理: 已启用自动代理池管理器")
            from utils.proxy_manager import get_proxy_manager
            manager = get_proxy_manager()
            if manager:
                force_refresh = os.environ.get('REFRESH_PROXY', 'false').lower() == 'true' or args.refresh_proxy
                start_threshold = int(os.environ.get('PROXY_START_THRESHOLD', str(args.proxy_start_threshold)))
                target_count = int(os.environ.get('PROXY_TARGET_COUNT', '1000'))

                if force_refresh or len(manager._working_proxies) < start_threshold:
                    logger.info(
                        "[*] 正在准备代理池 (强制刷新=%s, 启动阈值=%d, 目标数量=%d)...",
                        force_refresh, start_threshold, target_count
                    )
                    if force_refresh or len(manager._proxies) < 500:
                        manager.fetch_proxies(force=force_refresh)

                    manager.verify_proxies(
                        force=force_refresh,
                        target_count=target_count,
                        start_threshold=start_threshold,
                        post_start_workers=config.get_proxy_verify_post_start_workers(),
                        max_workers=config.get_proxy_verify_workers(),
                        source=args.source if args.source != 'all' else None
                    )
                stats = manager.get_stats()
                logger.info(
                    "[*] 代理池就绪: 可用 %d 个 (总计 %d 个)，爬虫任务开始，后台验证继续运行...",
                    stats['working'], stats['total']
                )
        else:
            logger.info("[*] 网络代理: 未启用代理 (直连模式)")

    db = SupabaseDBManager(config.SUPABASE_URL, config.SUPABASE_KEY)

    backfiller = PDFBackfiller(
        db_manager=db,
        r2_uploader=r2_uploader,
        max_workers=args.workers,
        delay=args.delay,
        max_pdf_retries=args.max_pdf_retries
    )

    records = backfiller.query_missing_records(
        batch_size=args.batch_size,
        source=args.source,
        start_date=args.start_date
    )

    logger.info("[*] 找到待补全记录: %d 条", len(records))

    if not records:
        logger.info("[+] 没有需要补全的记录，退出。")
        return

    if args.dry_run:
        logger.info("[*] Dry-Run 预览模式: 显示前 10 条待处理记录:")
        for idx, r in enumerate(records[:10], 1):
            logger.info("  %2d. ID=%s | 来源=%s | 时间=%s | 标题=%s | URL=%s",
                        idx, r.get('id'), r.get('source'), r.get('created_at'),
                        r.get('title')[:30] if r.get('title') else '', r.get('url'))
        logger.info("[*] Dry-run 完成，未产生任何实际修改。")
        return

    backfiller.run(records)

    # 爬虫补全结束后，触发一次代理缓存保存，落盘后台新验证的代理
    if config.is_proxy_manager_enabled():
        try:
            from utils.proxy_manager import get_proxy_manager
            mgr = get_proxy_manager()
            if mgr:
                mgr._save_cache()
        except Exception as cache_err:
            logger.debug("[-] 保存代理池缓存异常: %s", cache_err, exc_info=True)


if __name__ == "__main__":
    main()
