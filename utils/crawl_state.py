import requests
from datetime import datetime, timezone
from utils.logger import get_logger

logger = get_logger(__name__)

class SqliteCrawlStateService:
    """基于本地 SQLite 的爬虫断点状态管理服务"""
    def __init__(self, conn, lock):
        self.conn = conn
        self.cursor = conn.cursor()
        self.lock = lock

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
            self.conn.commit()

    def load_crawl_state(self, source):
        """
        加载爬虫所有板块的断点状态，返回 dict {class_name: {"page_num": int, "completed": bool}}
        如果没有记录则返回空 dict
        """
        with self.lock:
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
            self.conn.commit()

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
            self.conn.commit()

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
        self.supabase_url = supabase_url.strip()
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

    def _ensure_crawl_state_table(self):
        """探测 Supabase 中 crawl_state 表是否存在。

        Supabase 的 /rest/v1/sql 端点已失效（返回 404），无法通过 REST API
        执行 DDL，故此方法只做轻量探测：GET /rest/v1/crawl_state?select=id&limit=1，
        表不存在时 PostgREST 返回 404 与 PGRST205 错误码。

        Returns:
            True  — 表存在（或本次探测后可用）；
            False — 表不存在或探测失败，需要用户手动建表。
        """
        try:
            resp = requests.get(
                f"{self.supabase_url}/rest/v1/crawl_state",
                params={"select": "id", "limit": "1"},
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
            # 可能是表不存在，尝试探测确认。PostgREST 的真实报错通常带 public. 前缀
            # （relation "public.crawl_state" does not exist），不能只用固定字符串匹配。
            error_text = str(e)
            if "crawl_state" in error_text and "does not exist" in error_text:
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
        """
        try:
            resp = (
                self.client.table("crawl_state")
                .select("class_name, page_num, completed")
                .eq("source", source)
                .execute()
            )
            result = {}
            if resp.data:
                for row in resp.data:
                    result[row["class_name"]] = {
                        "page_num": row["page_num"] or 1,
                        "completed": bool(row["completed"])
                    }
            return result
        except Exception as e:
            logger.error("[-] Supabase load_crawl_state 失败: %s", e)
            return {}

    def clear_crawl_state(self, source):
        """清除 Supabase 中的爬虫断点状态"""
        try:
            self.client.table("crawl_state").delete().eq("source", source).execute()
        except Exception as e:
            logger.error("[-] Supabase clear_crawl_state 失败: %s", e)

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
        except Exception as e:
            logger.error("[-] Supabase mark_source_completed 失败: %s", e)

    def is_source_completed(self, source):
        """检查爬虫是否已全部完成"""
        try:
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
        except Exception as e:
            logger.error("[-] Supabase is_source_completed 失败: %s", e)
            return False
