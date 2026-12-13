import requests
import time
from datetime import datetime, timezone
from utils.logger import get_logger

logger = get_logger(__name__)

class SqliteCrawlStateService:
    """基于本地 SQLite 的爬虫断点状态管理服务"""
    def __init__(self, conn, lock, auto_commit=True):
        self.conn = conn
        self.cursor = conn.cursor()
        self.lock = lock
        # FIX 2.3: 默认 True 保持向后兼容（单独使用时自行提交）；
        # DBManager 复用同一连接做批量入库时传入 False，改由 DBManager 统一提交事务，
        # 避免 save_crawl_state 提前提交半批未入库数据。
        self.auto_commit = auto_commit

    def _maybe_commit(self):
        """由实例决定是否提交，供统一事务管理方（DBManager）关闭自动提交。"""
        if self.auto_commit:
            self.conn.commit()

    def save_crawl_state(self, source, class_name, page_num, completed=False):
        """保存爬虫断点状态（upsert），按 source + class_name 分别记录"""
        with self.lock:
            self.cursor.execute('''
                INSERT INTO crawl_state (source, class_name, page_num, completed, updated_at)
                VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT(source, class_name) DO UPDATE SET
                    page_num=excluded.page_num,
                    completed=excluded.completed,
                    updated_at=datetime('now')
            ''', (source, class_name, page_num, 1 if completed else 0))
            self._maybe_commit()
            return True

    def load_crawl_state(self, source):
        """
        加载爬虫所有板块的断点状态，返回 dict {class_name: {"page_num": int, "completed": bool}}
        返回结果包含 '__all__' 全局完成标记，供 resume 完成判定读取；普通板块遍历方需显式跳过该键。
        如果没有记录则返回空 dict
        """
        with self.lock:
            # H8 修复：不再过滤 '__all__'，其 completed/page_num 需要随状态一并返回。
            self.cursor.execute(
                "SELECT class_name, page_num, completed FROM crawl_state WHERE source = ?",
                (source,)
            )
            rows = self.cursor.fetchall()
            result = {}
            for row in rows:
                result[row[0]] = {
                    "page_num": row[1],
                    "completed": bool(row[2])
                }
            return result

    def clear_crawl_state(self, source):
        """清除爬虫所有断点状态"""
        with self.lock:
            self.cursor.execute("DELETE FROM crawl_state WHERE source = ?", (source,))
            self._maybe_commit()
            return True

    def mark_source_completed(self, source, page_num=None):
        """将指定爬虫标记为完全完成（记录本次完成的结束页，供续爬判断范围）"""
        page_value = int(page_num) if page_num is not None else 0
        with self.lock:
            self.cursor.execute('''
                INSERT INTO crawl_state (source, class_name, page_num, completed, updated_at)
                VALUES (?, '__all__', ?, 1, datetime('now'))
                ON CONFLICT(source, class_name) DO UPDATE SET
                    page_num=excluded.page_num,
                    completed=1,
                    updated_at=datetime('now')
            ''', (source, page_value))
            self._maybe_commit()
            return True

    def is_source_completed(self, source):
        """检查爬虫是否已全部完成"""
        with self.lock:
            self.cursor.execute(
                "SELECT completed FROM crawl_state WHERE source = ? AND class_name = '__all__'",
                (source,)
            )
            row = self.cursor.fetchone()
            return row is not None and bool(row[0])


class SupabaseCrawlStateService:
    """基于 Supabase PostgreSQL 的爬虫断点状态管理服务"""
    def __init__(self, client, supabase_url, supabase_key):
        self.client = client
        self.supabase_url = supabase_url.strip().rstrip('/')
        self.supabase_key = supabase_key

    # 建表 SQL：Supabase 已下线 /rest/v1/sql 端点，DDL 只能由用户在
    # Supabase Dashboard -> SQL Editor 中手动执行。字段与 save_crawl_state
    # 的 upsert 记录（source/class_name/page_num/completed/updated_at，
    # on_conflict="source,class_name"）完全一致。
    CREATE_CRAWL_STATE_SQL = """
    CREATE TABLE IF NOT EXISTS crawl_state (
        source TEXT NOT NULL,
        class_name TEXT NOT NULL,
        page_num INTEGER,
        completed BOOLEAN,
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        PRIMARY KEY (source, class_name)
    );
    """

    # M12 修复：Supabase 查询失败必须与“无断点记录”明确区分。网络抖动/token 失效
    # 若被吞成 {} 或 False，调用方会误判为“无需续爬”而从头重爬，造成重复入库。
    _QUERY_MAX_ATTEMPTS = 3
    _QUERY_RETRY_BASE_SECONDS = 0.5

    def _query_with_retry(self, operation, description):
        """执行 Supabase 只读查询：失败有限重试，重试耗尽后抛异常而非返回空值。"""
        last_exc = None
        for attempt in range(1, self._QUERY_MAX_ATTEMPTS + 1):
            try:
                return operation()
            except Exception as e:
                last_exc = e
                if attempt < self._QUERY_MAX_ATTEMPTS:
                    logger.warning(
                        "Supabase %s 失败（第 %s/%s 次），退避后重试: %s",
                        description, attempt, self._QUERY_MAX_ATTEMPTS, e
                    )
                    time.sleep(self._QUERY_RETRY_BASE_SECONDS * attempt)
        logger.error(
            "Supabase %s 连续 %s 次失败，按查询失败处理（不再返回空状态）: %s",
            description, self._QUERY_MAX_ATTEMPTS, last_exc
        )
        raise last_exc

    def _ensure_crawl_state_table(self):
        """探测 Supabase 中 crawl_state 表是否存在。

        Supabase 的 /rest/v1/sql 端点已失效（返回 404），无法通过 REST API
        执行 DDL，故此方法只做轻量探测：GET /rest/v1/crawl_state?select=source&limit=1，
        表不存在时 PostgREST 返回 404 与 PGRST205 错误码。

        Returns:
            True  — 表存在（或本次探测后可用）；
            False — 表不存在或探测失败，需要用户手动建表。
        """
        try:
            # M5 修复：探测列改为建表 SQL 中真实存在的 source 列。
            # 原实现 select=id，但 crawl_state 表并无 id 列，PostgREST 对
            # 未知列返回 400，导致探测恒 False，「表可用则重试一次」成死代码。
            resp = requests.get(
                f"{self.supabase_url}/rest/v1/crawl_state",
                params={"select": "source", "limit": "1"},
                headers={
                    "apikey": self.supabase_key,
                    "Authorization": f"Bearer {self.supabase_key}"
                },
                timeout=10
            )
            if resp.status_code == 200:
                return True
            # 表不存在：PostgREST 返回 404，错误码 PGRST205
            if resp.status_code == 404:
                body_code = ""
                try:
                    body_code = (resp.json() or {}).get("code", "")
                except Exception:
                    pass
                if body_code == "PGRST205" or "crawl_state" in resp.text:
                    logger.warning("=" * 60)
                    logger.warning("Supabase 中 crawl_state 表不存在，无法自动建表！")
                    logger.warning("请先在 Supabase Dashboard -> SQL Editor 中执行以下建表 SQL：")
                    logger.warning(self.CREATE_CRAWL_STATE_SQL)
                    logger.warning("=" * 60)
                    return False
            # 其它状态码：记录后按探测失败处理
            logger.warning("探测 Supabase crawl_state 表失败: HTTP %s %s", resp.status_code, resp.text[:200])
            return False
        except Exception as e:
            logger.error("探测 Supabase crawl_state 表异常: %s", e)
            return False

    def save_crawl_state(self, source, class_name, page_num, completed=False):
        """保存爬虫断点状态到 Supabase（upsert），按 source + class_name 分别记录

        Returns:
            True  — 保存成功；False — 保存失败（含表不存在且重试仍失败）。
            返回 False 时不抛异常，不中断爬虫主流程。
        """
        record = {
            "source": source,
            "class_name": class_name,
            "page_num": page_num,
            "completed": completed,
            "updated_at": datetime.now(timezone.utc).isoformat()
        }
        try:
            self.client.table("crawl_state").upsert(record, on_conflict="source,class_name").execute()
            return True
        except Exception as e:
            # M5/P2 修复：PostgREST 实际报错是 PGRST205
            # （Could not find the table 'public.crawl_state' in the schema cache），
            # 并非底层 PostgreSQL 的 `relation ... does not exist`。同时兼容两种格式。
            error_text = str(e)
            missing_table = (
                ("crawl_state" in error_text and "does not exist" in error_text)
                or "PGRST205" in error_text
                or ("crawl_state" in error_text and "Could not find the table" in error_text)
            )
            if missing_table:
                logger.info("crawl_state 表不存在，正在探测确认...")
                table_ready = self._ensure_crawl_state_table()
                if not table_ready:
                    # 探测已打印建表 SQL 警告；这里明确报错并返回 False，
                    # 不抛异常中断爬虫主流程
                    logger.error(
                        "Supabase save_crawl_state 失败：crawl_state 表不存在且无法自动创建，"
                        "本次断点状态未保存（source=%s, class_name=%s, page_num=%s）。"
                        "请按上方警告在 SQL Editor 中建表后重试。",
                        source, class_name, page_num
                    )
                    return False
                # 表可用，重试一次
                try:
                    self.client.table("crawl_state").upsert(record, on_conflict="source,class_name").execute()
                    logger.info("crawl_state 表确认可用，状态已保存")
                    return True
                except Exception as e2:
                    logger.error("Supabase save_crawl_state 重试仍失败: %s", e2)
                    return False
            else:
                logger.error("Supabase save_crawl_state 失败: %s", e)
                return False

    def load_crawl_state(self, source):
        """
        从 Supabase 加载爬虫所有板块的断点状态
        返回 dict {class_name: {"page_num": int, "completed": bool}}
        返回结果包含 '__all__' 全局完成标记，供 resume 完成判定读取；普通板块遍历方需显式跳过该键。
        M12 修复：查询失败不再吞成 {}，重试耗尽后抛异常，避免 Resume 从头重爬。
        """
        def _query():
            resp = (
                self.client.table("crawl_state")
                .select("class_name, page_num, completed")
                .eq("source", source)
                .execute()
            )
            result = {}
            if resp.data:
                for row in resp.data:
                    page_num = row.get("page_num")
                    result[row["class_name"]] = {
                        "page_num": 1 if page_num is None else page_num,
                        "completed": bool(row["completed"])
                    }
            return result
        return self._query_with_retry(_query, "load_crawl_state")

    def clear_crawl_state(self, source):
        """清除 Supabase 中的爬虫断点状态"""
        try:
            self.client.table("crawl_state").delete().eq("source", source).execute()
            return True
        except Exception as e:
            logger.error("[-] Supabase clear_crawl_state 失败: %s", e)
            return False

    def mark_source_completed(self, source, page_num=None):
        """将指定爬虫标记为完全完成（记录本次完成的结束页，供续爬判断范围）"""
        try:
            record = {
                "source": source,
                "class_name": "__all__",
                "page_num": int(page_num) if page_num is not None else 0,
                "completed": True,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }
            self.client.table("crawl_state").upsert(record, on_conflict="source,class_name").execute()
            return True
        except Exception as e:
            logger.error("[-] Supabase mark_source_completed 失败: %s", e)
            return False

    def is_source_completed(self, source):
        """检查爬虫是否已全部完成（M12：查询失败抛异常，不再吞成 False）"""
        def _query():
            resp = (
                self.client.table("crawl_state")
                .select("completed")
                .eq("source", source)
                .eq("class_name", "__all__")
                .eq("completed", True)
                .limit(1)
                .execute()
            )
            return len(resp.data) > 0
        return self._query_with_retry(_query, "is_source_completed")
