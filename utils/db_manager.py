import sqlite3
import threading
from abc import ABC, abstractmethod
from utils.deduplication import DynamoDBDeduplicationService
from utils.persistence import SqlitePersistenceService, SupabasePersistenceService
from utils.crawl_state import SqliteCrawlStateService, SupabaseCrawlStateService
from utils.logger import get_logger

logger = get_logger(__name__)


class BaseDBManager(ABC):
    """数据库管理器抽象基类，封装 AWS DynamoDB 去重与状态管理的公共逻辑"""

    def check_url_exists(self, url, source=None):
        """去重检查：单条 URL 是否已存在于 AWS DynamoDB 中（支持相对路径匹配）"""
        if not getattr(self, 'aws_helper', None):
            return False
        return self.aws_helper.check_url_exists(url, source=source)

    def filter_existing_urls(self, urls, source=None):
        """去重检查：批量检查哪些 URL 已存在于 AWS DynamoDB 中（支持相对路径匹配）"""
        if not getattr(self, 'aws_helper', None):
            return []
        return self.aws_helper.filter_existing_urls(urls, source=source)

    def filter_existing_resource_links(self, resource_links):
        """去重检查：批量检查哪些 resource_link 已存在于 AWS DynamoDB 中"""
        if not getattr(self, 'aws_helper', None):
            return []
        return self.aws_helper.filter_existing_resource_links(resource_links)

    def mark_urls_processed(self, urls, source=None):
        """将已处理（如过滤/跳过）的 URL 标记为已存在，避免后续重复爬取详情页"""
        if getattr(self, 'aws_helper', None):
            self.aws_helper.mark_urls_processed(urls, source=source)

    @abstractmethod
    def insert_resource(self, data):
        """持久化写入并同步去重标记"""
        ...

    @abstractmethod
    def insert_resources_batch(self, data_list):
        """批量持久化写入并同步去重标记"""
        ...

    def commit(self):
        """提交事务（不同后端实现不同）"""
        self.persistence.commit()

    def rollback(self):
        """回滚未提交的事务"""
        self.persistence.rollback()

    def close(self):
        """关闭连接，清理去重服务后台线程池"""
        if getattr(self, 'aws_helper', None) is not None:
            try:
                self.aws_helper.shutdown()
            except Exception:
                pass
        self.persistence.close()
        try:
            if getattr(self, 'conn', None) is not None:
                self.conn.commit()
                self.conn.close()
                self.conn = None
        except Exception:
            pass

    # ========== 爬虫断点续爬状态管理 ==========

    def save_crawl_state(self, source, class_name, page_num, completed=False):
        return self.state_service.save_crawl_state(source, class_name, page_num, completed)

    def load_crawl_state(self, source):
        return self.state_service.load_crawl_state(source)

    def clear_crawl_state(self, source):
        return self.state_service.clear_crawl_state(source)

    def mark_source_completed(self, source, page_num=None):
        return self.state_service.mark_source_completed(source, page_num=page_num)

    def is_source_completed(self, source):
        return self.state_service.is_source_completed(source)


class DBManager(BaseDBManager):
    """本地 SQLite 数据库管理器（本地开发使用）"""
    def __init__(self, db_path):
        self.db_path = db_path
        # FIX 2.3: 用可重入锁统一写入 / 提交 / 回滚 / 状态保存的临界区，
        # 这样包裹状态方法时可重复加锁而不死锁。
        self.lock = threading.RLock()
        
        # 本地 SQLite 底层连接
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.cursor = self.conn.cursor()
        
        # 初始化持久化与爬虫状态底层服务（复用 SQLite 连接和 Lock）
        self.persistence = SqlitePersistenceService(db_path, conn=self.conn, lock=self.lock)
        # FIX 2.3: 状态写入关闭自动提交，改由 DBManager 统一提交，
        # 避免批量入库中途 save_crawl_state 提前提交半批数据。
        self.state_service = SqliteCrawlStateService(conn=self.conn, lock=self.lock, auto_commit=False)
        self._pending_write = False  # 是否存在未提交的持久化写入（由本管理器统一提交）

        # DynamoDB 去重标记必须等 SQLite 事务提交成功后再写：
        # 先标记后提交时，一旦 commit 失败/进程中断，URL 会被永久判为「已抓取」，
        # 本地却没有对应记录，造成不可恢复的漏抓。
        self._pending_dedup = []
        self._pending_dedup_lock = threading.Lock()
        
        # 初始化去重服务（失败时降级为无去重模式，不阻断爬虫运行）
        try:
            self.aws_helper = DynamoDBDeduplicationService()
            logger.info("本地 DBManager 已成功集成 AWS DynamoDB 比对源")
        except Exception as e:
            self.aws_helper = None
            logger.error("初始化 AWS DynamoDB 失败: %s", e)
            logger.warning("已降级为无去重模式：跳过 DynamoDB 去重检查，仅使用本地持久化。")
            logger.warning("如需启用去重，请检查 AWS 凭证环境变量配置！")

    @staticmethod
    def ensure_tables(db_path, cursor=None):
        """确保 SQLite 数据库结构完整（静态方法，支持外部直接调用）"""
        SqlitePersistenceService.ensure_tables(db_path, cursor)

    def insert_resource(self, data):
        """
        持久化与去重双写逻辑：
        1. 本地持久化写入（事务未提交）
        2. 去重标记进入待提交队列，commit 成功后才写入 AWS DynamoDB
        """
        with self.lock:
            inserted = self.persistence.insert_resource(data)
            if inserted:
                self._pending_write = True
                if self.aws_helper:
                    with self._pending_dedup_lock:
                        self._pending_dedup.append(("single", data))
                return True
            return False

    def insert_resources_batch(self, data_list):
        """
        批量持久化与去重双写逻辑：
        1. 本地 SQLite 批量写入（事务未提交）
        2. 去重标记进入待提交队列，commit 成功后才写入 AWS DynamoDB
        返回: (inserted_count, skipped_count)
        """
        if not data_list:
            return 0, 0
        with self.lock:
            inserted_count, skipped_count, new_rows = self.persistence.insert_resources_batch(data_list)
            if inserted_count > 0:
                self._pending_write = True
            if inserted_count > 0 and self.aws_helper:
                # M3 修复：只用实际新增的行写去重标记。精确子集由本次调用的返回值
                # 直接提供（局部变量，不共享），彻底消除并发写库时的线程串扰。
                # new_rows is None 或异常为空时回退全量 data_list（旧版 SQLite 回退场景）。
                dedup_payload = list(data_list) if new_rows is None or (not new_rows and inserted_count > 0) else list(new_rows)
                with self._pending_dedup_lock:
                    self._pending_dedup.append(("batch", dedup_payload))
        return inserted_count, skipped_count

    def _take_pending_dedup_snapshot(self):
        """取出当前待提交去重标记快照，后续写入进入新的待提交批次。"""
        with self._pending_dedup_lock:
            pending = self._pending_dedup
            self._pending_dedup = []
        return pending

    def _flush_pending_dedup(self, pending=None):
        """写入指定事务快照的去重标记；不传快照时取当前快照（尽力而为，不影响主流程）。"""
        if pending is None:
            pending = self._take_pending_dedup_snapshot()
        if not getattr(self, 'aws_helper', None):
            return
        for kind, payload in pending:
            try:
                if kind == "single":
                    self.aws_helper.insert_resource(
                        payload.get('url'), payload.get('resource_link'), source=payload.get('source')
                    )
                else:
                    self.aws_helper.insert_resources_batch(payload)
            except Exception as e:
                logger.error("写入 DynamoDB 去重标记失败（数据已入库，仅影响下次去重效率）: %s", e)

    def commit(self):
        """先提交本地事务，成功后再写去重标记，避免回滚后误判 URL 已抓取。"""
        with self.lock:
            self.persistence.commit()
            # H10 修复：在同一临界区内取出本次已提交事务的标记快照并 flush，
            # 避免 commit 后、flush 前其它线程写入的新数据被提前标记。
            pending = self._take_pending_dedup_snapshot()
            self._pending_write = False
            self._flush_pending_dedup(pending)

    def rollback(self):
        # M2 修复：先回滚本地事务，成功后再清空待提交去重标记。
        # 原实现先 clear 再 rollback，若 rollback 失败则已入库数据的去重标记
        # 被误清空，导致下次运行重复抓取。
        with self.lock:
            self.persistence.rollback()
            # H10 修复：回滚与清空标记保持同一临界区，防止回滚后新写入的标记被误清。
            with self._pending_dedup_lock:
                self._pending_dedup = []
            self._pending_write = False

    # FIX 2.3: 覆写状态写入入口，在共享 sqlite 连接上做统一事务管理：
    # 已有未提交的持久化写入时不提交状态，避免 save_crawl_state 提前提交半批数据；
    # 没有待提交写入时立即提交，保证纯状态更新仍能落库（兼容旧调用方语义）。
    def save_crawl_state(self, source, class_name, page_num, completed=False):
        with self.lock:
            result = self.state_service.save_crawl_state(source, class_name, page_num, completed)
            self._commit_state_if_idle()
            return result

    def clear_crawl_state(self, source):
        with self.lock:
            result = self.state_service.clear_crawl_state(source)
            self._commit_state_if_idle()
            return result

    def mark_source_completed(self, source, page_num=None):
        with self.lock:
            result = self.state_service.mark_source_completed(source, page_num=page_num)
            self._commit_state_if_idle()
            return result

    def _commit_state_if_idle(self):
        """仅在无待提交持久化写入时提交状态，避免提前提交半批入库数据。"""
        if not self._pending_write:
            self.conn.commit()

    def close(self):
        try:
            self.commit()
        except Exception as e:
            logger.error("关闭数据库前提交事务失败: %s", e)
        super().close()


class SupabaseDBManager(BaseDBManager):
    """Supabase PostgreSQL 数据库管理器（云端 GitHub Actions 使用）"""

    def __init__(self, supabase_url, supabase_key):
        from supabase import create_client
        from urllib.parse import urlparse
        
        self.supabase_url = supabase_url.strip()
        # 环境变量常带首尾空白，未清理会导致 create_client 认证失败
        self.supabase_key = supabase_key.strip() if isinstance(supabase_key, str) else supabase_key
        
        # 清洗 URL
        parsed = urlparse(self.supabase_url)
        clean_url = f"{parsed.scheme}://{parsed.netloc}"
        
        self.client = create_client(clean_url, self.supabase_key)
        logger.info("已连接 Supabase: %s", clean_url)
        
        # 初始化持久化与爬虫状态服务
        self.persistence = SupabasePersistenceService(self.client)
        self.state_service = SupabaseCrawlStateService(self.client, self.supabase_url, self.supabase_key)
        
        # 初始化去重服务（失败时降级为无去重模式，不阻断爬虫运行）
        try:
            self.aws_helper = DynamoDBDeduplicationService()
            logger.info("[*] 云端 SupabaseDBManager 已成功集成 AWS DynamoDB 比对源")
        except Exception as e:
            self.aws_helper = None
            logger.error("[-] 初始化 AWS DynamoDB 失败: %s", e)
            logger.warning("[!] 已降级为无去重模式：跳过 DynamoDB 去重检查，仅使用 Supabase 持久化。")
            logger.warning("[!] 如需启用去重，请检查 AWS 凭证环境变量配置！")

    def insert_resource(self, data):
        """
        持久化与去重双写逻辑：
        1. 云端 Supabase 持久化写入（网络异常时 raise）
        2. 写入成功时，同步向 AWS DynamoDB 插入 URL 与资源链接做去重标记
        
        返回：
            True: 新增成功
            False: 已存在（被 ignore）
        """
        result = self.persistence.insert_resource(data)
        if result is True:
            if self.aws_helper:
                self.aws_helper.insert_resource(data.get('url'), data.get('resource_link'), source=data.get('source'))
            return True
        return False

    def insert_resources_batch(self, data_list):
        """
        批量持久化与去重双写逻辑：
        1. 云端 Supabase 批量写入
        2. 同步向 AWS DynamoDB 批量更新去重标记
        返回: (inserted_count, skipped_count)
        """
        if not data_list:
            return 0, 0
        inserted_count, skipped_count, _ = self.persistence.insert_resources_batch(data_list)
        if inserted_count > 0 and self.aws_helper:
            self.aws_helper.insert_resources_batch(data_list)
        return inserted_count, skipped_count
