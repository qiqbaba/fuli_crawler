import sqlite3
import threading
from utils.logger import get_logger

logger = get_logger(__name__)

class SqlitePersistenceService:
    """本地 SQLite 数据持久化服务"""
    def __init__(self, db_path, conn=None, lock=None):
        self.db_path = db_path
        self.lock = lock or threading.Lock()
        
        if conn is None:
            self.conn = sqlite3.connect(db_path, check_same_thread=False)
            self._owns_conn = True
        else:
            self.conn = conn
            self._owns_conn = False
            
        self.cursor = self.conn.cursor()
        self.init_db()

    def init_db(self):
        """初始化 SQLite 数据库与表结构"""
        self.ensure_tables(self.db_path, self.cursor)
        
    @staticmethod
    def ensure_tables(db_path, cursor=None):
        """
        确保数据库表结构完整（静态方法，无需创建完整实例即可调用）
        """
        if cursor is None:
            # 自建连接必须保证异常时也关闭，否则 Windows 下会一直占用数据库文件。
            import contextlib
            with contextlib.closing(sqlite3.connect(db_path)) as owned_conn:
                return SqlitePersistenceService.ensure_tables(db_path, owned_conn.cursor())
        else:
            conn = cursor.connection
            close_after = False
        
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA cache_size=-64000;")
        
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS resources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                publish_time TEXT,
                category TEXT,
                resource_link TEXT NOT NULL,
                pikpak_link TEXT,
                size TEXT,
                resource_format TEXT,
                link_type TEXT,
                url TEXT,
                pdf_path TEXT,
                source TEXT
            )
        ''')
        
        # 兼容性升级逻辑
        columns_to_add = [
            ("pdf_path", "TEXT"),
            ("source", "TEXT"),
            ("pikpak_link", "TEXT"),
            ("size", "TEXT"),
            ("resource_format", "TEXT")
        ]
        
        cursor.execute("PRAGMA table_info(resources)")
        existing_columns = {row[1] for row in cursor.fetchall()}
        
        for col_name, col_type in columns_to_add:
            if col_name not in existing_columns:
                try:
                    cursor.execute(f"ALTER TABLE resources ADD COLUMN {col_name} {col_type}")
                except sqlite3.OperationalError:
                    pass
                
        try:
            # FIX 2.3: 旧版完整唯一索引需要替换为部分索引，否则 IF NOT EXISTS
            # 会因为同名索引已存在而跳过，NULL/空 url 仍可反复插入。
            cursor.execute("DROP INDEX IF EXISTS idx_resource_url")
            # 显式清理历史重复 url（保留最早一条），否则 CREATE UNIQUE INDEX
            # 会因重复值失败，旧实现只 warning 会让去重长期失效。
            cursor.execute('''
                DELETE FROM resources
                WHERE url IS NOT NULL AND url != '' AND id NOT IN (
                    SELECT MIN(id) FROM resources
                    WHERE url IS NOT NULL AND url != '' GROUP BY url
                )
            ''')
            removed = cursor.rowcount
            if removed > 0:
                logger.warning("清理 resources 表中重复的 url 记录 %s 条（保留每组最早一条）", removed)
            # 部分唯一索引：NULL / 空串不参与唯一约束，避免空 url 反复插入。
            cursor.execute('''
                CREATE UNIQUE INDEX IF NOT EXISTS idx_resource_url
                ON resources(url) WHERE url IS NOT NULL AND url != ''
            ''')
            # 空 url 的资源退化为按 resource_link 去重，避免无 url 数据反复入库。
            cursor.execute('''
                CREATE UNIQUE INDEX IF NOT EXISTS idx_resource_link_when_no_url
                ON resources(resource_link)
                WHERE (url IS NULL OR url = '') AND resource_link != ''
            ''')
        except sqlite3.Error as e:
            logger.error("resources 去重唯一索引创建失败，本地去重可能失效: %s", e)
        
        # 爬虫断点续爬状态表
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS crawl_state (
                source TEXT NOT NULL,
                class_name TEXT NOT NULL,
                page_num INTEGER NOT NULL DEFAULT 1,
                completed INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (source, class_name)
            )
        ''')
        
        conn.commit()
        if close_after:
            conn.close()

    def insert_resource(self, data):
        """
        向 SQLite 数据库写入数据字典
        返回：
            True: 写入成功
            False: 因为已存在被 IGNORE
        """
        with self.lock:
            self.cursor.execute('''
                INSERT OR IGNORE INTO resources (
                    title, publish_time, category, resource_link, pikpak_link, 
                    size, resource_format, link_type, url, pdf_path, source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                data.get('title') or '',
                data.get('publish_time'),
                data.get('category'),
                data.get('resource_link') or '',
                data.get('pikpak_link'),
                data.get('size'),
                data.get('resource_format'),
                data.get('link_type', ''),
                data.get('url'),
                data.get('pdf_path', ''),
                data.get('source')
            ))
            
            return self.cursor.rowcount > 0

    def insert_resources_batch(self, data_list):
        """
        批量向 SQLite 数据库写入数据字典列表
        返回：
            (inserted_count, skipped_count, inserted_rows)
        其中 inserted_rows 为本次真实新增的数据行子集；
        旧版 SQLite 回退路径无精确信息时为 None，调用方应回退全量。
        """
        if not data_list:
            return 0, 0, None
        
        params = [
            (
                d.get('title') or '',
                d.get('publish_time'),
                d.get('category'),
                d.get('resource_link') or '',
                d.get('pikpak_link'),
                d.get('size'),
                d.get('resource_format'),
                d.get('link_type', ''),
                d.get('url'),
                d.get('pdf_path', ''),
                d.get('source')
            )
            for d in data_list
        ]
        
        # FIX 2.3: 仅当明确不支持 RETURNING 时才回退 executemany。
        # 用 SQLite 版本判定；旧版(<3.35)直接走回退路径，根本不进入 RETURNING 分支。
        # RETURNING 路径中出现的 OperationalError（如 database locked）一律向上抛出，
        # 由调用方 rollback，绝不在同一 cursor 上重放已部分执行的批量插入。
        use_returning = sqlite3.sqlite_version_info >= (3, 35, 0)
        with self.lock:
            if not use_returning:
                self.cursor.executemany('''
                    INSERT OR IGNORE INTO resources (
                        title, publish_time, category, resource_link, pikpak_link,
                        size, resource_format, link_type, url, pdf_path, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', params)
                inserted = max(self.cursor.rowcount, 0)
                # 回退路径无精确信息，返回 None 让调用方回退全量 data_list 写去重标记
                return inserted, len(data_list) - inserted, None

            inserted_flags = []
            try:
                # SQLite 3.35+ 支持 RETURNING；逐条插入以获取被 IGNORE 之外的真实新增行。
                # 批量通常几十~几百条，逐条执行的开销可接受，换来精确去重标记。
                for p in params:
                    cur = self.cursor.execute('''
                        INSERT OR IGNORE INTO resources (
                            title, publish_time, category, resource_link, pikpak_link,
                            size, resource_format, link_type, url, pdf_path, source
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        RETURNING url
                    ''', p)
                    inserted_flags.append(cur.fetchone() is not None)
            except sqlite3.OperationalError as e:
                # 只有「RETURNING 语法确实不被支持」且尚未插入任何行时才允许回退；
                # 其余异常（database locked / disk I/O 等）必须抛出，交由调用方 rollback，
                # 否则会留下部分插入未回滚的脏数据。
                msg = str(e).lower()
                returning_unsupported = (
                    'returning' in msg and 'syntax' in msg and not inserted_flags
                )
                if not returning_unsupported:
                    raise
                self.cursor.executemany('''
                    INSERT OR IGNORE INTO resources (
                        title, publish_time, category, resource_link, pikpak_link,
                        size, resource_format, link_type, url, pdf_path, source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ''', params)
                inserted = max(self.cursor.rowcount, 0)
                return inserted, len(data_list) - inserted, None

            inserted = sum(inserted_flags)
            skipped = len(data_list) - inserted
            new_rows = [d for d, ok in zip(data_list, inserted_flags) if ok]
            return inserted, skipped, new_rows

    def commit(self):
        """手动提交"""
        with self.lock:
            self.conn.commit()

    def rollback(self):
        """手动回滚未提交的事务"""
        with self.lock:
            self.conn.rollback()

    def close(self):
        """关闭数据库连接"""
        with self.lock:
            if self.conn and self._owns_conn:
                try:
                    self.conn.commit()
                except Exception as e:
                    logger.error("关闭连接时提交事务失败: %s", e)
                self.conn.close()


class SupabasePersistenceService:
    """Supabase 云端数据持久化服务"""
    def __init__(self, client):
        self.client = client
        self.table = "resources"

    def insert_resource(self, data):
        """
        向 Supabase 表写入数据字典（upsert，url 为唯一键）
        返回：
            True: 写入成功（新记录）
            False: 已存在（被 ignore）
        异常：
            网络/API 错误时向上抛出，由调用方决定是否中断流程。
        """
        record = {
            "title":           data.get("title") or '',
            "publish_time":    data.get("publish_time"),
            "category":        data.get("category"),
            "resource_link":   data.get("resource_link") or '',
            "pikpak_link":     data.get("pikpak_link"),
            "size":            data.get("size"),
            "resource_format": data.get("resource_format"),
            "link_type":       data.get("link_type", ""),
            "url":             data.get("url"),
            "pdf_path":        data.get("pdf_path", ""),
            "source":          data.get("source"),
        }
        try:
            resp = (
                self.client.table(self.table)
                .upsert(record, on_conflict="url", ignore_duplicates=True)
                .execute()
            )
            if resp.data:
                return True
            return False
        except Exception as e:
            logger.error("[-] Supabase insert_resource 失败 (网络/API 错误): %s", e)
            raise

    def insert_resources_batch(self, data_list):
        """
        批量向 Supabase 表写入数据字典列表（upsert，url 为唯一键）
        返回：
            (inserted_count, skipped_count, None)
        Supabase 无精确新增子集信息，第三项固定为 None。
        """
        if not data_list:
            return 0, 0, None
        records = [
            {
                "title":           d.get("title") or '',
                "publish_time":    d.get("publish_time"),
                "category":        d.get("category"),
                "resource_link":   d.get("resource_link") or '',
                "pikpak_link":     d.get("pikpak_link"),
                "size":            d.get("size"),
                "resource_format": d.get("resource_format"),
                "link_type":       d.get("link_type", ""),
                "url":             d.get("url"),
                "pdf_path":        d.get("pdf_path", ""),
                "source":          d.get("source"),
            }
            for d in data_list
        ]
        try:
            resp = (
                self.client.table(self.table)
                .upsert(records, on_conflict="url", ignore_duplicates=True)
                .execute()
            )
            inserted = len(resp.data) if resp.data else 0
            skipped = len(data_list) - inserted
            return inserted, skipped, None
        except Exception as e:
            logger.error("[-] Supabase insert_resources_batch 失败: %s", e)
            raise

    def commit(self):
        """Supabase 自动提交，此处为空操作"""
        pass

    def rollback(self):
        """Supabase 自动提交，无需显式回滚"""
        pass

    def close(self):
        """Supabase HTTP 无需显式关闭，此处为空操作"""
        pass
