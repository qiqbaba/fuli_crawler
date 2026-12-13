# -*- coding: utf-8 -*-
"""工作台 API 的独立 SQLite 查询层。

不能 import viewer.py：该模块顶层就是一份 Streamlit 脚本，导入即会触发
st.set_page_config、数据库查询与 UI 注入等副作用。此处按 DBReader 的查询
语义实现最小必要子集，使新版 API 与旧版 Streamlit 工作台彼此独立。
"""
from __future__ import annotations

import functools
import glob
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, List, Optional, Tuple

from config import PROJECT_ROOT, get_db_path, get_pdf_base_dir

SORT_CLAUSES: Dict[str, str] = {
    "最新入库 (ID)": "r.id DESC",
    "最早入库 (ID)": "r.id ASC",
    "发布时间 (新到旧)": "CASE WHEN r.publish_time IS NULL OR r.publish_time = '' THEN 1 ELSE 0 END, r.publish_time DESC, r.id DESC",
    "发布时间 (旧到新)": "CASE WHEN r.publish_time IS NULL OR r.publish_time = '' THEN 1 ELSE 0 END, r.publish_time ASC, r.id ASC",
    "标题名称 (A到Z)": "r.title ASC, r.id ASC",
    "标题名称 (Z到A)": "r.title DESC, r.id DESC",
    "标题分组/重复相邻": "r.title ASC, r.id ASC",
    "磁力链接分组/重复相邻": "CASE WHEN r.resource_link IS NULL OR r.resource_link = '' THEN 1 ELSE 0 END, r.resource_link ASC, r.id ASC",
    "PDF路径分组/重复相邻": "CASE WHEN r.pdf_path IS NULL OR r.pdf_path = '' THEN 1 ELSE 0 END, r.pdf_path ASC, r.id ASC",
}

PAGE_SIZES: Tuple[int, ...] = (10, 20, 30, 40, 50)

# 与 viewer.py 的 DEFAULT_PDF_OPTIONS 保持一致
PDF_FILTERS: Tuple[str, ...] = (
    "全部",
    "数据库中没有的 PDF (磁盘孤儿)",
    "本地 PDF 正常存在",
    "本地物理 PDF 缺失",
    "数据库未关联 PDF",
    "未知年份/日期",
    "损坏/微小 PDF (<20KB)",
)

# 与 viewer.py 的 DEFAULT_FIX_OPTIONS 保持一致（质检 / 维护维度）
FIX_FILTERS: Tuple[str, ...] = (
    "全部",
    "日本番号资源",
    "标题完全重复",
    "PDF路径重复",
    "磁力链接重复",
    "URL 地址重复",
    "资源链接为空",
    "文件大小缺失",
    "含推广广告噪声",
)

DUP_FIELD_BY_FIX: Dict[str, str] = {
    "标题完全重复": "title",
    "PDF路径重复": "pdf_path",
    "磁力链接重复": "resource_link",
    "URL 地址重复": "url",
}

ORPHAN_PDF_FILTER = "数据库中没有的 PDF (磁盘孤儿)"

_ID_SCAN_TTL = 300.0
_ID_SCAN_CACHE: Dict[str, Tuple[float, Any]] = {}
# 同一扫描键只允许一个线程执行 producer，避免并发的画廊/筛选请求重复遍历
# 20 万级 PDF 目录；不同扫描键互不阻塞。
_SCAN_LOCKS: Dict[str, threading.Lock] = {}
_SCAN_LOCKS_GUARD = threading.Lock()
# 扫描缓存代次：invalidate_scans 自增代次后清空缓存，未完成的扫描不会把
# 清理前的旧结果重新写回缓存。
_SCAN_GENERATION = 0
_SCAN_GEN_LOCK = threading.Lock()

# 磁盘孤儿数需要遍历整个 PDF 目录（20 万级文件），同步统计会让 /api/stats 阻塞
# 数分钟。这里使用 stale-while-revalidate：先用缓存值立即响应，过期后后台刷新。
_ORPHAN_COUNT_TTL = 600.0
_ORPHAN_COUNT_LOCK = threading.Lock()
_ORPHAN_COUNT_STATE: Dict[str, Any] = {"value": 0, "ts": 0.0, "running": False}


def _set_orphan_count(value: int, generation: Optional[int] = None) -> None:
    """记录最近一次孤儿扫描结果，供顶栏统计直接复用。

    generation 非空时先在 _SCAN_GEN_LOCK 内与当前 _SCAN_GENERATION 比较，
    仅一致才写入：
    扫描期间若发生 invalidate_scans()（代次自增），旧扫描结果已过期，
    不得覆盖新状态并为缓存续命。

    两把锁绝不嵌套：invalidate_scans 按 _SCAN_GEN_LOCK -> _ORPHAN_COUNT_LOCK
    加锁，这里先比较代次并释放 _SCAN_GEN_LOCK，再单独获取 _ORPHAN_COUNT_LOCK
    写入，避免反向锁序造成死锁（H6）。
    """
    if generation is not None:
        with _SCAN_GEN_LOCK:
            if generation != _SCAN_GENERATION:
                return
    with _ORPHAN_COUNT_LOCK:
        _ORPHAN_COUNT_STATE["value"] = int(value)
        _ORPHAN_COUNT_STATE["ts"] = time.monotonic()


_INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_res_title ON resources(title)",
    "CREATE INDEX IF NOT EXISTS idx_res_reslink ON resources(resource_link)",
    "CREATE INDEX IF NOT EXISTS idx_res_pdf_path ON resources(pdf_path)",
    "CREATE INDEX IF NOT EXISTS idx_res_source ON resources(source)",
    "CREATE INDEX IF NOT EXISTS idx_res_category ON resources(category)",
    "CREATE INDEX IF NOT EXISTS idx_res_src_cat ON resources(source, category)",
    "CREATE INDEX IF NOT EXISTS idx_res_cat_src ON resources(category, source)",
)


@contextmanager
def connect():
    conn = sqlite3.connect(get_db_path(), check_same_thread=False, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            yield conn
    finally:
        conn.close()


_indexes_ready = False
_indexes_retry_after = 0.0
_indexes_lock = threading.Lock()


def _ensure_indexes() -> None:
    global _indexes_ready, _indexes_retry_after
    with _indexes_lock:
        if _indexes_ready or not os.path.exists(get_db_path()):
            return
        # 维护任务持锁期间 CREATE INDEX 会等待 timeout（15s）后失败；
        # 原实现失败后不记录状态，导致每个请求都重复阻塞 15 秒。这里加 60 秒退避。
        if time.monotonic() < _indexes_retry_after:
            return
        try:
            with connect() as conn:
                for stmt in _INDEX_STATEMENTS:
                    conn.execute(stmt)
                conn.commit()
            _indexes_ready = True
        except sqlite3.Error:
            _indexes_retry_after = time.monotonic() + 60


def _is_allowed_pdf_path(path: str) -> bool:
    """只允许删除 PDF 根目录内的 .pdf 文件，防止 API 删除任意本地文件。"""
    if not path or not path.lower().endswith(".pdf"):
        return False
    # Windows 路径大小写不敏感，realpath 之后还要 normcase 再比较，
    # 否则大小写不一致的合法路径会被误判为不在允许目录内。
    real_path = os.path.normcase(os.path.realpath(path))
    pdf_base_dir = get_pdf_base_dir()
    roots = {
        os.path.normcase(os.path.realpath(pdf_base_dir)),
        os.path.normcase(os.path.realpath(os.path.join(PROJECT_ROOT, "pdf"))),
    }
    for root in roots:
        try:
            if os.path.commonpath([real_path, root]) == root:
                return True
        except (ValueError, OSError):
            continue
    return False


def _resolve_pdf_path_uncached(raw_path: str) -> Tuple[str, float]:
    """真实解析一次候选路径，返回 (绝对路径或空串, 命中文件的 mtime 或 0)。"""
    if not raw_path or not isinstance(raw_path, str):
        return "", 0.0
    if os.path.isabs(raw_path) and os.path.isfile(raw_path):
        abs_path = os.path.abspath(raw_path)
        try:
            return abs_path, os.path.getmtime(abs_path)
        except OSError:
            return abs_path, 0.0

    pdf_base_dir = get_pdf_base_dir()
    clean_rel = raw_path.replace("\\", "/").lstrip("/")
    stripped = clean_rel[4:] if clean_rel.startswith("pdf/") else None
    candidates = [
        os.path.join(pdf_base_dir, stripped or clean_rel),
        os.path.join(PROJECT_ROOT, clean_rel),
        os.path.join(pdf_base_dir, clean_rel),
        os.path.join(PROJECT_ROOT, "pdf", clean_rel),
    ]
    if stripped is not None:
        candidates.append(os.path.join(pdf_base_dir, stripped))

    for path in candidates:
        abs_p = os.path.abspath(path)
        if os.path.isfile(abs_p):
            try:
                return abs_p, os.path.getmtime(abs_p)
            except OSError:
                return abs_p, 0.0
    return "", 0.0


@functools.lru_cache(maxsize=8192)
def _resolve_pdf_path_cached(raw_path: str) -> Tuple[str, float]:
    """缓存解析结果及 mtime；命中与否都由 resolve_pdf_path 每次 stat 复核。"""
    return _resolve_pdf_path_uncached(raw_path)


def resolve_pdf_path(raw_path: str) -> str:
    """按 viewer.py 的历史路径规则解析出本地 PDF 真实路径。

    缓存值携带 (path, mtime)，每次调用先快速 stat 复核：首次 miss 后外部补齐
    PDF、或文件被移走时，都会重新解析并刷新缓存，不再无限期停留旧结果（M23）。
    """
    if not raw_path or not isinstance(raw_path, str):
        return ""
    cached_path, cached_mtime = _resolve_pdf_path_cached(raw_path)
    if cached_path:
        try:
            if os.path.isfile(cached_path) and os.path.getmtime(cached_path) == cached_mtime:
                return cached_path
        except OSError:
            pass
    # 缓存 miss（空串）或命中文件状态变化：实时重扫一次候选路径
    fresh_path, fresh_mtime = _resolve_pdf_path_uncached(raw_path)
    if (fresh_path, fresh_mtime) != (cached_path, cached_mtime):
        # lru_cache 不支持单键更新；清空后重新缓存该键的最新值
        _resolve_pdf_path_cached.cache_clear()
        _resolve_pdf_path_cached(raw_path)
    return fresh_path


def invalidate_scans() -> None:
    """删除记录、清理 PDF 或执行维护任务后丢弃扫描缓存。"""
    global _SCAN_GENERATION
    with _SCAN_GEN_LOCK:
        _SCAN_GENERATION += 1
        _ID_SCAN_CACHE.clear()
    _resolve_pdf_path_cached.cache_clear()
    with _ORPHAN_COUNT_LOCK:
        _ORPHAN_COUNT_STATE["ts"] = 0.0


def _cached_scan(key: str, producer) -> Any:
    now = time.monotonic()
    hit = _ID_SCAN_CACHE.get(key)
    if hit and now - hit[0] < _ID_SCAN_TTL:
        return hit[1]
    with _SCAN_LOCKS_GUARD:
        lock = _SCAN_LOCKS.setdefault(key, threading.Lock())
    with lock:
        # 等锁期间可能已有其它线程完成了同一份扫描，需要二次检查
        now = time.monotonic()
        hit = _ID_SCAN_CACHE.get(key)
        if hit and now - hit[0] < _ID_SCAN_TTL:
            return hit[1]
        with _SCAN_GEN_LOCK:
            generation = _SCAN_GENERATION
        value = producer()
        with _SCAN_GEN_LOCK:
            if generation == _SCAN_GENERATION:
                _ID_SCAN_CACHE[key] = (time.monotonic(), value)
        return value


def _pdf_candidate_paths(raw_path: str) -> List[str]:
    """按 resolve_pdf_path 的历史规则列出候选绝对路径。"""
    if not raw_path or not isinstance(raw_path, str):
        return []
    if os.path.isabs(raw_path):
        return [os.path.abspath(raw_path)]

    pdf_base_dir = get_pdf_base_dir()
    clean_rel = raw_path.replace("\\", "/").lstrip("/")
    stripped = clean_rel[4:] if clean_rel.startswith("pdf/") else None
    candidates: List[str] = []
    if stripped:
        candidates.append(os.path.join(pdf_base_dir, stripped))
    candidates.append(os.path.join(pdf_base_dir, clean_rel))
    candidates.append(os.path.join(PROJECT_ROOT, clean_rel))
    candidates.append(os.path.join(PROJECT_ROOT, "pdf", clean_rel))
    if stripped:
        candidates.append(os.path.join(PROJECT_ROOT, "pdf", stripped))
    return candidates


def _disk_pdf_sizes() -> Dict[str, int]:
    """一次性遍历 PDF 目录，建立「normcase 绝对路径 -> 大小」索引。

    194k 条记录逐条调用 resolve_pdf_path 会对同一批目录做上百万次 stat；
    先扫一遍目录再查内存索引，可把首次筛选的请求耗时降一个数量级。
    """
    sizes: Dict[str, int] = {}
    roots = [get_pdf_base_dir(), os.path.join(PROJECT_ROOT, "pdf")]
    seen_roots = set()
    for root in roots:
        if not root:
            continue
        abs_root = os.path.abspath(root)
        try:
            real_root = os.path.realpath(abs_root)
        except OSError:
            continue
        if real_root in seen_roots or not os.path.isdir(abs_root):
            continue
        seen_roots.add(real_root)
        # 用 abspath（而不是 realpath）作为遍历根，保证索引键与候选路径的 abspath 写法一致；
        # 否则 get_pdf_base_dir() 返回的外置目录是 junction/符号链接时会出现全量误判 missing。
        for dirpath, _dirs, filenames in os.walk(abs_root):
            for name in filenames:
                if not name.lower().endswith(".pdf"):
                    continue
                full = os.path.abspath(os.path.join(dirpath, name))
                try:
                    sizes[os.path.normcase(full)] = os.path.getsize(full)
                except OSError:
                    pass
    return sizes


def _scan_pdf_states() -> Dict[str, List[int]]:
    """扫描磁盘，得到「路径记录存在但文件不存在」与「损坏小文件」两类记录 ID。"""

    def produce() -> Dict[str, List[int]]:
        states: Dict[str, List[int]] = {"missing": [], "tiny": []}
        if not os.path.exists(get_db_path()):
            return states
        with connect() as conn:
            rows = conn.execute(
                "SELECT id, pdf_path FROM resources WHERE pdf_path IS NOT NULL AND pdf_path != ''"
            ).fetchall()

        disk_sizes = _disk_pdf_sizes()
        for row in rows:
            raw_path = row["pdf_path"]
            resolved_size = None
            for candidate in _pdf_candidate_paths(raw_path):
                key = os.path.normcase(os.path.abspath(candidate))
                if key in disk_sizes:
                    resolved_size = disk_sizes[key]
                    break

            if resolved_size is None:
                # 兼容绝对路径落在扫描根目录之外、或历史路径无法由候选规则推导的情况
                resolved = resolve_pdf_path(raw_path)
                if resolved:
                    try:
                        resolved_size = os.path.getsize(resolved)
                    except OSError:
                        resolved_size = None

            if resolved_size is None:
                states["missing"].append(row["id"])
            elif resolved_size < 20 * 1024:
                states["tiny"].append(row["id"])
        return states

    return _cached_scan("pdf_states", produce)


def _fanhao_ids() -> List[int]:
    """严格日本番号识别算法命中的记录 ID（对应 fixes/record_filter.py fanhao）。"""

    def produce() -> List[int]:
        if not os.path.exists(get_db_path()):
            return []
        from utils.fanhao_filter import extract_fanhao

        with connect() as conn:
            rows = conn.execute(
                "SELECT id, title FROM resources WHERE title IS NOT NULL AND title != ''"
            ).fetchall()
        return [row["id"] for row in rows if extract_fanhao(row["title"])[0]]

    return _cached_scan("fanhao", produce)


def _noisy_link_ids() -> List[int]:
    """resource_link 含广告推广噪声的记录 ID（对应 fixes/data_cleaner.py clean-noise）。"""

    def produce() -> List[int]:
        if not os.path.exists(get_db_path()):
            return []
        from utils.resource_link_cleaner import clean_resource_link

        with connect() as conn:
            rows = conn.execute(
                "SELECT id, resource_link FROM resources "
                "WHERE resource_link IS NOT NULL AND resource_link != ''"
            ).fetchall()
        return [row["id"] for row in rows if clean_resource_link(row["resource_link"]) != row["resource_link"]]

    return _cached_scan("noisy", produce)


def _orphan_rel_key(path: str) -> str:
    """把数据库/磁盘路径规范为不带盘符的相对键，并剥离历史 pdf/ 前缀。"""
    clean = str(path or "").replace("\\", "/").lstrip("/")
    if clean.startswith("pdf/"):
        clean = clean[4:]
    return clean.lower()


def _orphan_abs_key(path: str) -> str:
    """把绝对路径规范为跨平台可比较的键。"""
    return os.path.normcase(os.path.abspath(path)).replace("\\", "/").lower()


def _orphan_records() -> List[Dict[str, Any]]:
    """扫描磁盘上存在但数据库未登记的孤儿 PDF，生成 ORPHAN-n 虚拟记录。"""

    def produce() -> List[Dict[str, Any]]:
        # 记录扫描开始时的缓存代次：扫描期间 invalidate_scans() 自增代次后，
        # 本次结果已过期，结束时不得写回计数缓存（避免为过期值续命）。
        with _SCAN_GEN_LOCK:
            generation = _SCAN_GENERATION
        # PDF 可能位于 get_pdf_base_dir()（外置盘）或项目内 pdf/ 历史目录，
        # 与 _disk_pdf_sizes/resolve_pdf_path 的候选范围保持一致。
        scan_roots: List[str] = []
        seen_roots = set()
        for raw_root in (get_pdf_base_dir(), os.path.join(PROJECT_ROOT, "pdf")):
            if not raw_root:
                continue
            abs_root = os.path.abspath(raw_root)
            try:
                root_key = os.path.normcase(os.path.realpath(abs_root))
            except OSError:
                continue
            if root_key in seen_roots or not os.path.isdir(abs_root):
                continue
            seen_roots.add(root_key)
            scan_roots.append(abs_root)
        if not scan_roots:
            _set_orphan_count(0, generation)
            return []
        from utils.pdf_utils import parse_filename

        # 与 main.py 的 crawler_registry 对齐；较长的来源名在前，避免
        # jingpin_toupai 被 jingpin 之类的短前缀误判。
        known_sources = [
            "mianfei_guochan", "jingpin_toupai", "datang", "dashen",
            "jingpin", "tanhua", "taose", "madou", "seju", "u3c3", "gcbt",
        ]
        # H12 修复：数据库里的绝对路径与磁盘扫描结果必须使用同一组规范键比较，
        # 同时保留相对键、绝对路径键和「相对当前扫描根」键，消除假孤儿。
        db_keys = set()
        if os.path.exists(get_db_path()):
            with connect() as conn:
                for row in conn.execute(
                    "SELECT pdf_path FROM resources WHERE pdf_path IS NOT NULL AND pdf_path != ''"
                ):
                    raw = str(row["pdf_path"] or "")
                    rel_key = _orphan_rel_key(raw)
                    if rel_key:
                        db_keys.add(rel_key)
                        db_keys.add(f"pdf/{rel_key}")
                    if os.path.isabs(raw):
                        db_keys.add(_orphan_abs_key(raw))
                        for scan_root in scan_roots:
                            try:
                                root_rel = os.path.relpath(raw, scan_root)
                            except ValueError:
                                continue
                            root_rel = root_rel.replace("\\", "/").lower()
                            if root_rel.startswith("../") or os.path.isabs(root_rel):
                                continue
                            db_keys.add(root_rel)
                            db_keys.add(f"pdf/{root_rel}")
                    else:
                        for scan_root in scan_roots:
                            db_keys.add(_orphan_abs_key(os.path.join(scan_root, raw.replace("\\", "/").lstrip("/"))))
                            if rel_key:
                                db_keys.add(_orphan_abs_key(os.path.join(scan_root, rel_key)))
                    # N4 修复：只用带目录的相对路径做匹配。原实现还加入纯文件名
                    # （os.path.basename），导致磁盘上任意目录的同名 PDF 都被误判
                    # 为已入库，跨扫描根的同名孤儿被漏报。

        records: List[Dict[str, Any]] = []
        index = 1
        for scan_root in scan_roots:
            for root, _dirs, files in os.walk(scan_root):
                for name in files:
                    if not name.lower().endswith(".pdf"):
                        continue
                    full_path = os.path.join(root, name)
                    rel = os.path.relpath(full_path, scan_root).replace("\\", "/").lower()
                    abs_key = _orphan_abs_key(full_path)
                    # N4 修复：仅按相对路径精确匹配，不再用纯文件名兜底匹配
                    if rel in db_keys or abs_key in db_keys:
                        continue
                    try:
                        size = os.path.getsize(full_path)
                    except OSError:
                        continue
                    pub_date, title = parse_filename(name)
                    stem = name[:-4]
                    source = "未知"
                    for known in known_sources:
                        if stem.endswith(f"_{known}"):
                            source = known
                            title = (title or "")[: -(len(known) + 1)].rstrip("_")
                            break
                    try:
                        # 统一存为相对 PDF 根目录的写法（pdf/年份/文件名.pdf），
                        # 与数据库记录一致；跨盘符时也不会把绝对路径写进前端。
                        rel_under_base = os.path.relpath(full_path, scan_root).replace("\\", "/")
                        stored_path = f"pdf/{rel_under_base}"
                    except ValueError:
                        stored_path = full_path
                    records.append({
                    "id": f"ORPHAN-{index}",
                    "title": title or name,
                    "category": "磁盘孤儿",
                    "source": source,
                    "size": f"{size / (1024 * 1024):.2f} MB" if size > 1024 * 1024 else f"{size / 1024:.1f} KB",
                    "format": "PDF",
                    "url": "",
                    "resource_link": "",
                    "pikpak_link": "",
                    "pdf_path": stored_path,
                    "resolved_path": full_path,
                    "publish_time": pub_date or "-",
                    "has_pdf": True,
                    "pdf_status": "本地存在(未入库)",
                    "dup_cnt": 1,
                    "_abs_path": full_path,
                })
                index += 1
        # 扫描完成后同步顶栏统计，避免用户已经在孤儿视图看到结果而顶栏仍为 0
        _set_orphan_count(len(records), generation)
        return records

    return _cached_scan("orphans", produce)


def _build_filters(
    *,
    keyword: str = "",
    source: str = "全部",
    category: str = "全部",
    pdf_filter: str = "全部",
    fix_filter: str = "全部",
    exclude: Optional[str] = None,
) -> Tuple[str, str, List[Any], str]:
    """构建 JOIN / WHERE / 参数 / 重复分组字段，语义对齐旧版 DBReader。"""
    conditions: List[str] = []
    params: List[Any] = []
    join = ""
    dup_field = ""

    # 不再 strip()：转义修复后关键词按字面量精确匹配，首尾空格是用户输入的
    # 一部分，裁掉会让 " foo " 之类的查询偏离语义。
    kw = "" if exclude == "keyword" else keyword
    src = "全部" if exclude == "source" else source
    cat = "全部" if exclude == "category" else category
    pdf = "全部" if exclude == "pdf_filter" else pdf_filter
    fix = "全部" if exclude == "fix_filter" else fix_filter

    if kw:
        # 先转义反斜杠本身，再转义 % 与 _，避免关键词被当作 LIKE 通配符
        # （例如 "%"/"_" 会命中全库）；SQL 侧统一用 ESCAPE '\' 声明转义符。
        escaped = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        conditions.append(
            "(r.title LIKE ? ESCAPE '\\' OR r.url LIKE ? ESCAPE '\\' "
            "OR r.resource_link LIKE ? ESCAPE '\\' OR r.pikpak_link LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like, like])

    if src != "全部":
        conditions.append("r.source = ?")
        params.append(src)

    if cat != "全部":
        conditions.append("r.category = ?")
        params.append(cat)

    if pdf in ("本地 PDF 正常存在", "本地物理 PDF 缺失", "损坏/微小 PDF (<20KB)"):
        states = _scan_pdf_states()
        if pdf == "本地 PDF 正常存在":
            # 「正常存在」必须同时排除物理缺失与损坏小文件，否则同一批 <20KB
            # 文件会同时出现在「正常存在」和「损坏/微小 PDF」两个互斥筛选项里。
            bad_ids = sorted(set(states["missing"]) | set(states["tiny"]))
            if bad_ids:
                conditions.append(
                    "(r.pdf_path IS NOT NULL AND r.pdf_path != '' "
                    "AND r.id NOT IN (SELECT value FROM json_each(?)))"
                )
                params.append(json.dumps(bad_ids))
            else:
                conditions.append("(r.pdf_path IS NOT NULL AND r.pdf_path != '')")
        else:
            ids = states["tiny"] if pdf == "损坏/微小 PDF (<20KB)" else states["missing"]
            if ids:
                conditions.append("r.id IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(list(ids)))
            else:
                conditions.append("1 = 0")
    elif pdf == "数据库未关联 PDF":
        conditions.append("(r.pdf_path IS NULL OR r.pdf_path = '')")
    elif pdf == "未知年份/日期":
        conditions.append("(r.pdf_path LIKE '%Unknown_Year%' OR r.pdf_path LIKE '%Unknown_Date%')")

    if fix in DUP_FIELD_BY_FIX:
        dup_field = DUP_FIELD_BY_FIX[fix]
        join = f"""
            INNER JOIN (
                SELECT {dup_field} AS dup_value, MIN(id) AS min_id, MAX(id) AS max_id,
                       COUNT(*) AS dup_cnt
                FROM resources
                WHERE {dup_field} IS NOT NULL AND {dup_field} != ''
                GROUP BY {dup_field} HAVING COUNT(*) > 1
            ) d ON r.{dup_field} = d.dup_value
        """
    elif fix == "日本番号资源":
        ids = _fanhao_ids()
        if ids:
            conditions.append("r.id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(list(ids)))
        else:
            conditions.append("1 = 0")
    elif fix == "资源链接为空":
        conditions.append("(r.resource_link IS NULL OR r.resource_link = '')")
    elif fix == "文件大小缺失":
        # 历史数据中还存在字符串 'None'（早期把 None 直接 str 落库），同样视为缺失
        conditions.append(
            "(r.size IS NULL OR r.size = '' OR r.size = '-' "
            "OR LOWER(TRIM(r.size)) = 'none')"
        )
    elif fix == "含推广广告噪声":
        ids = _noisy_link_ids()
        if ids:
            conditions.append("r.id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(list(ids)))
        else:
            conditions.append("1 = 0")

    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    return join, where, params, dup_field


def _order_clause(sort_by: str, dup_field: str) -> str:
    """重复分组模式下强制同组相邻排布（对齐旧版行为）。"""
    if not dup_field:
        return SORT_CLAUSES.get(sort_by, "r.id DESC")
    if sort_by == "最早入库 (ID)":
        return f"d.min_id ASC, r.{dup_field} ASC, r.id ASC"
    if sort_by == "发布时间 (新到旧)":
        return (
            "CASE WHEN r.publish_time IS NULL OR r.publish_time = '' THEN 1 ELSE 0 END, "
            f"r.publish_time DESC, r.{dup_field} ASC, r.id ASC"
        )
    if sort_by == "发布时间 (旧到新)":
        return (
            "CASE WHEN r.publish_time IS NULL OR r.publish_time = '' THEN 1 ELSE 0 END, "
            f"r.publish_time ASC, r.{dup_field} ASC, r.id ASC"
        )
    if sort_by == "标题名称 (Z到A)":
        return "r.title DESC, r.id DESC"
    if sort_by in ("标题名称 (A到Z)", "标题分组/重复相邻"):
        return "r.title ASC, r.id ASC"
    if sort_by == "磁力链接分组/重复相邻":
        return (
            "CASE WHEN r.resource_link IS NULL OR r.resource_link = '' THEN 1 ELSE 0 END, "
            "r.resource_link ASC, r.id ASC"
        )
    if sort_by == "PDF路径分组/重复相邻":
        return (
            "CASE WHEN r.pdf_path IS NULL OR r.pdf_path = '' THEN 1 ELSE 0 END, "
            "r.pdf_path ASC, r.id ASC"
        )
    return f"d.max_id DESC, r.{dup_field} ASC, r.id ASC"


def _refresh_orphan_count() -> None:
    """后台线程：重新扫描磁盘孤儿并更新缓存。"""
    # 扫描前记录代次：若扫描期间发生 invalidate_scans()，本次结果过期，
    # 由 _set_orphan_count 的代次比较拦截写入。
    with _SCAN_GEN_LOCK:
        generation = _SCAN_GENERATION
    try:
        _set_orphan_count(len(_orphan_records()), generation)
    except Exception:
        pass
    finally:
        with _ORPHAN_COUNT_LOCK:
            _ORPHAN_COUNT_STATE["running"] = False


def _orphan_count() -> int:
    """顶栏展示的磁盘孤儿数：立即返回缓存值，过期后在后台刷新，绝不阻塞请求。"""
    now = time.monotonic()
    with _ORPHAN_COUNT_LOCK:
        value = int(_ORPHAN_COUNT_STATE["value"] or 0)
        fresh = (
            _ORPHAN_COUNT_STATE["ts"] > 0
            and now - _ORPHAN_COUNT_STATE["ts"] < _ORPHAN_COUNT_TTL
        )
        if fresh or _ORPHAN_COUNT_STATE["running"]:
            return value
        _ORPHAN_COUNT_STATE["running"] = True
    try:
        threading.Thread(
            target=_refresh_orphan_count, name="orphan-count-refresh", daemon=True
        ).start()
    except Exception:
        # 线程启动失败时恢复标志，否则 running 永久为 True，孤儿数再不刷新（M25）
        with _ORPHAN_COUNT_LOCK:
            _ORPHAN_COUNT_STATE["running"] = False
    return value


def get_stats() -> Dict[str, Any]:
    db_path = get_db_path()
    if not os.path.exists(db_path):
        return {
            "total": 0, "has_pdf_record": 0, "sources": [], "categories": [],
            "db_path": db_path, "db_size_mb": 0.0, "pdf_dir": get_pdf_base_dir(),
            "orphan_count": 0,
        }
    with connect() as conn:
        total = conn.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
        has_pdf = conn.execute(
            "SELECT COUNT(*) FROM resources WHERE pdf_path IS NOT NULL AND pdf_path != ''"
        ).fetchone()[0]
        sources = [r[0] for r in conn.execute(
            "SELECT DISTINCT source FROM resources WHERE source IS NOT NULL AND source != ''"
        )]
        categories = [r[0] for r in conn.execute(
            "SELECT DISTINCT category FROM resources WHERE category IS NOT NULL AND category != ''"
        )]
    return {
        "total": total,
        "has_pdf_record": has_pdf,
        "sources": sorted(sources),
        "categories": sorted(categories),
        "db_path": db_path,
        "db_size_mb": round(os.path.getsize(db_path) / (1024 * 1024), 2),
        "pdf_dir": get_pdf_base_dir(),
        "orphan_count": _orphan_count(),
    }


def _distinct_values(
    column: str,
    *,
    keyword: str,
    source: str,
    category: str,
    pdf_filter: str,
    fix_filter: str,
    exclude: str,
) -> List[str]:
    """按「排除自身筛选条件」的方式计算某一列的有效取值（旧版级联语义）。"""
    join, where, params, _ = _build_filters(
        keyword=keyword,
        source=source,
        category=category,
        pdf_filter=pdf_filter,
        fix_filter=fix_filter,
        exclude=exclude,
    )
    extra = f"r.{column} IS NOT NULL AND r.{column} != ''"
    clause = f"{where} AND {extra}" if where else f" WHERE {extra}"
    with connect() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT r.{column} FROM resources r {join} {clause} ORDER BY r.{column}",
            params,
        ).fetchall()
    return [str(row[0]) for row in rows]


def _orphan_filter_options(
    keyword: str, category: str, source: str
) -> Tuple[List[str], List[str], int]:
    """磁盘孤儿模式下，来源/分类只能来自孤儿文件本身（对齐旧版）。"""
    kw = keyword.strip().lower()
    sources = set()
    matched = 0
    for record in _orphan_records():
        if kw and not any(
            kw in str(record.get(field) or "").lower()
            for field in ("title", "pdf_path", "source")
        ):
            continue
        if category not in ("全部", "磁盘孤儿") and record.get("category") != category:
            continue
        value = str(record.get("source") or "").strip()
        if value:
            sources.add(value)
        if source == "全部" or value == source:
            matched += 1
    return ["全部", *sorted(sources)], ["全部", "磁盘孤儿"], matched


def get_filter_options(
    *,
    keyword: str = "",
    source: str = "全部",
    category: str = "全部",
    pdf_filter: str = "全部",
    fix_filter: str = "全部",
) -> Dict[str, Any]:
    """按当前筛选条件实时计算级联来源/分类，剔除无结果的选项。"""
    _ensure_indexes()
    base = {
        "pdf_filters": list(PDF_FILTERS),
        "fix_filters": list(FIX_FILTERS),
        "sorts": list(SORT_CLAUSES),
        "page_sizes": list(PAGE_SIZES),
        "orphan_count": 0,
    }
    if not os.path.exists(get_db_path()):
        return {**base, "sources": ["全部"], "categories": ["全部"]}

    if pdf_filter == ORPHAN_PDF_FILTER:
        sources, categories, count = _orphan_filter_options(keyword, category, source)
        return {
            **base,
            "sources": sources,
            "categories": categories,
            "fix_filters": ["全部"],
            "orphan_count": count,
        }

    sources = _distinct_values(
        "source", keyword=keyword, source=source, category=category,
        pdf_filter=pdf_filter, fix_filter=fix_filter, exclude="source",
    )
    categories = _distinct_values(
        "category", keyword=keyword, source=source, category=category,
        pdf_filter=pdf_filter, fix_filter=fix_filter, exclude="category",
    )
    # 磁盘孤儿不属于 resources.category，由独立的 PDF 筛选器查询
    return {
        **base,
        "sources": ["全部", *sources],
        "categories": ["全部", *sorted(categories)],
    }


def _to_item(row: sqlite3.Row) -> Dict[str, Any]:
    def text(key: str) -> str:
        value = row[key]
        return "" if value is None else str(value)

    def metric_text(key: str) -> str:
        """size / resource_format 历史上存在字符串 'None'，直接展示会出现 'None' 徽标。"""
        value = text(key).strip()
        return "" if value.lower() == "none" else value

    raw_pdf = text("pdf_path")
    resolved = resolve_pdf_path(raw_pdf)
    try:
        dup_cnt = int(row["dup_cnt"])
    except (IndexError, KeyError, TypeError, ValueError):
        dup_cnt = 1
    return {
        "id": row["id"],
        "title": text("title"),
        "category": text("category"),
        "source": text("source"),
        "size": metric_text("size"),
        "format": metric_text("resource_format"),
        "url": text("url"),
        "resource_link": text("resource_link"),
        "pikpak_link": text("pikpak_link"),
        "pdf_path": raw_pdf,
        "resolved_path": resolved,
        "publish_time": text("publish_time"),
        "has_pdf": bool(resolved),
        "pdf_status": "已存在" if resolved else ("路径缺失" if raw_pdf else "无文件"),
        "dup_cnt": dup_cnt,
    }


def _query_orphans(
    *,
    keyword: str,
    source: str,
    category: str,
    sort_by: str,
    page: int,
    page_size: int,
) -> Dict[str, Any]:
    records = _orphan_records()
    kw = keyword.strip().lower()
    filtered = []
    for record in records:
        if kw and not any(
            kw in str(record[field]).lower()
            for field in ("title", "pdf_path", "source")
        ):
            continue
        if source != "全部" and record["source"] != source:
            continue
        if category not in ("全部", "磁盘孤儿") and record["category"] != category:
            continue
        filtered.append(record)

    def key(value: Dict[str, Any], field: str) -> str:
        return str(value.get(field) or "").lower()

    def seq(value: Dict[str, Any]) -> int:
        """ORPHAN-n 的数字序号；字符串排序会把 ORPHAN-10 排在 ORPHAN-2 前面。"""
        try:
            return int(str(value.get("id", "")).split("-")[-1])
        except ValueError:
            return 0

    def has_publish_time(value: Dict[str, Any]) -> bool:
        """孤儿记录的未知日期用 '-' 占位，日期排序时必须排在真实日期之后。"""
        text = str(value.get("publish_time") or "").strip().lower()
        return bool(text) and text not in ("-", "unknown_date", "unknown", "未知日期")

    if sort_by == "最早入库 (ID)":
        filtered.sort(key=seq)
    elif sort_by in ("发布时间 (新到旧)", "发布时间 (旧到新)"):
        # 与 query_records 的 SQL 语义保持一致：未知日期永远排在最后，
        # 而不是因为 '-' / 'Unknown_Date' 的 ASCII 顺序被顶到最前面。
        known = [r for r in filtered if has_publish_time(r)]
        unknown = [r for r in filtered if not has_publish_time(r)]
        known.sort(key=lambda r: (key(r, "publish_time"), seq(r)), reverse=sort_by == "发布时间 (新到旧)")
        unknown.sort(key=seq)
        filtered = known + unknown
    elif sort_by in ("标题名称 (A到Z)", "标题分组/重复相邻"):
        filtered.sort(key=lambda r: (key(r, "title"), seq(r)))
    elif sort_by == "标题名称 (Z到A)":
        filtered.sort(key=lambda r: (key(r, "title"), seq(r)), reverse=True)
    elif sort_by == "磁力链接分组/重复相邻":
        filtered.sort(key=lambda r: (key(r, "resource_link"), seq(r)))
    elif sort_by == "PDF路径分组/重复相邻":
        filtered.sort(key=lambda r: (key(r, "pdf_path"), seq(r)))
    else:
        filtered.sort(key=seq, reverse=True)

    total = len(filtered)
    offset = (page - 1) * page_size
    items = []
    for record in filtered[offset: offset + page_size]:
        item = {k: v for k, v in record.items() if not k.startswith("_")}
        items.append(item)
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
        "items": items,
    }


def query_records(
    *,
    keyword: str = "",
    source: str = "全部",
    category: str = "全部",
    pdf_filter: str = "全部",
    fix_filter: str = "全部",
    sort_by: str = "最新入库 (ID)",
    page: int = 1,
    page_size: int = 20,
) -> Dict[str, Any]:
    _ensure_indexes()
    if pdf_filter == ORPHAN_PDF_FILTER:
        return _query_orphans(
            keyword=keyword,
            source=source,
            category=category,
            sort_by=sort_by,
            page=page,
            page_size=page_size,
        )

    join, where, params, dup_field = _build_filters(
        keyword=keyword,
        source=source,
        category=category,
        pdf_filter=pdf_filter,
        fix_filter=fix_filter,
    )
    order = _order_clause(sort_by, dup_field)
    offset = (page - 1) * page_size

    db_path = get_db_path()
    if not os.path.exists(db_path):
        return {"total": 0, "page": page, "page_size": page_size, "total_pages": 1, "items": []}

    dup_cnt_select = "d.dup_cnt AS dup_cnt" if dup_field else "1 AS dup_cnt"
    with connect() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM resources r {join} {where}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"""
            SELECT r.id, r.title, r.category, r.source, r.size, r.resource_format,
                   r.url, r.resource_link, r.pikpak_link, r.pdf_path, r.publish_time,
                   {dup_cnt_select}
            FROM resources r
            {join}
            {where}
            ORDER BY {order}
            LIMIT ? OFFSET ?
            """,
            params + [page_size, offset],
        ).fetchall()

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
        "items": [_to_item(row) for row in rows],
    }


def _path_variants(raw_pdf_path: str, abs_path: str = "") -> List[str]:
    """列出同一 PDF 文件在数据库里可能出现的各种路径写法。"""
    variants = set()

    def add(value: str) -> None:
        if not value:
            return
        variants.add(value)
        variants.add(value.replace("/", "\\"))
        variants.add(value.replace("\\", "/"))
        clean = value.replace("\\", "/").lstrip("/")
        variants.add(clean)
        if clean.startswith("pdf/"):
            tail = clean[4:]
            variants.add(tail)
            variants.add("pdf/" + tail)
            variants.add("pdf\\" + tail.replace("/", "\\"))

    add(raw_pdf_path)
    add(abs_path)
    if abs_path:
        # 同一文件可能同时存在「绝对路径」与「pdf/年份/文件名.pdf」两种写法，
        # 必须都纳入比对，否则会低估共享引用数并在删除时误删文件。
        try:
            rel_base = os.path.relpath(abs_path, get_pdf_base_dir()).replace("\\", "/")
            if not rel_base.startswith("../"):
                add(rel_base)
                add(f"pdf/{rel_base}")
        except ValueError:
            pass
        try:
            add(os.path.relpath(abs_path, PROJECT_ROOT))
        except ValueError:
            pass
    return [v for v in variants if v]


def count_other_pdf_references(record_id: Any, raw_pdf_path: str = "", abs_path: str = "") -> int:
    """统计除当前记录外，还有多少条记录引用了同一个 PDF 文件。"""
    if not os.path.exists(get_db_path()):
        return 0
    variants = _path_variants(raw_pdf_path, abs_path)
    if not variants:
        return 0
    # Windows 路径大小写不敏感，数据库里的历史记录也可能大小写不一致，
    # 因此统一按小写比对，避免漏算共享引用后误删物理文件。
    lowered = sorted({value.lower() for value in variants})
    placeholders = ",".join("?" for _ in lowered)
    with connect() as conn:
        if str(record_id).startswith("ORPHAN-"):
            return int(conn.execute(
                f"SELECT COUNT(*) FROM resources WHERE LOWER(pdf_path) IN ({placeholders})",
                lowered,
            ).fetchone()[0])
        return int(conn.execute(
            f"SELECT COUNT(*) FROM resources WHERE id != ? AND LOWER(pdf_path) IN ({placeholders})",
            [record_id, *lowered],
        ).fetchone()[0])


def delete_record(record_id: Any, pdf_path: str = "") -> Dict[str, Any]:
    """删除单条记录，并在无其他引用时安全级联删除本地 PDF（对齐旧版行为）。"""
    db_path = get_db_path()
    is_orphan = str(record_id).startswith("ORPHAN-")
    messages: List[str] = []
    db_deleted = False
    pdf_deleted = False

    target_pdf = ""
    if is_orphan:
        # 孤儿 ID 是扫描序号，目录内文件增删后同一个 ORPHAN-n 可能指向别的
        # 文件。删除时只允许命中该 ID 自己在扫描结果中的精确绝对路径
        # （resolved_path），不做"属于任一孤儿集合"的宽松校验，避免借
        # 过期/移花接木的 ID 删除仍被数据库引用的其它 PDF。
        provided = str(pdf_path or "").strip()
        orphan_map: Dict[str, str] = {}
        for record in _orphan_records():
            abs_path = record.get("resolved_path") or record.get("_abs_path") or (
                resolve_pdf_path(record["pdf_path"]) if record.get("pdf_path") else ""
            )
            if abs_path:
                orphan_map[str(record["id"])] = os.path.normcase(os.path.realpath(abs_path))
        expected = orphan_map.get(str(record_id))
        if not expected:
            return {
                "ok": False, "record_id": str(record_id), "db_deleted": False,
                "pdf_deleted": False, "other_refs": 0,
                "message": "该孤儿 ID 已失效（扫描结果已刷新），请刷新列表后重试",
            }
        if provided:
            target_pdf = resolve_pdf_path(provided)
            if not target_pdf or os.path.normcase(os.path.realpath(target_pdf)) != expected:
                return {
                    "ok": False, "record_id": str(record_id), "db_deleted": False,
                    "pdf_deleted": False, "other_refs": 0,
                    "message": "PDF 路径与该孤儿记录不匹配或不在允许的目录内",
                }
            # 保持原有逻辑：记录按传入路径展示的 pdf_path
            pdf_path = provided
        else:
            for record in _orphan_records():
                if record["id"] == str(record_id):
                    target_pdf = record.get("resolved_path") or record.get("_abs_path") or resolve_pdf_path(record["pdf_path"])
                    pdf_path = record["pdf_path"]
                    break
            if not target_pdf:
                target_pdf = resolve_pdf_path(pdf_path)
    else:
        if not os.path.exists(db_path):
            return {
                "ok": False, "record_id": str(record_id), "db_deleted": False,
                "pdf_deleted": False, "other_refs": 0, "message": "数据库中未找到该记录",
            }
        try:
            with connect() as conn:
                row = conn.execute("SELECT pdf_path FROM resources WHERE id = ?", (record_id,)).fetchone()
        except sqlite3.Error as exc:
            return {
                "ok": False, "record_id": str(record_id), "db_deleted": False,
                "pdf_deleted": False, "other_refs": 0, "message": f"数据库查询失败: {exc}",
            }
        if row is None:
            return {
                "ok": False, "record_id": str(record_id), "db_deleted": False,
                "pdf_deleted": False, "other_refs": 0, "message": "数据库中未找到该记录",
            }
        # 以数据库记录为准，避免客户端传入其它 PDF 路径导致误删。
        pdf_path = row["pdf_path"] or ""
        target_pdf = resolve_pdf_path(pdf_path)

    other_refs = 0
    if target_pdf or pdf_path:
        other_refs = count_other_pdf_references(record_id, pdf_path, target_pdf)

    # 先删除数据库记录，再删物理文件：
    # 若数据库删除失败仍保留文件，避免出现「文件已删、记录残留」的死链。
    db_error = ""
    if is_orphan:
        if target_pdf:
            messages.append("磁盘孤儿已清理")
    elif os.path.exists(db_path):
        try:
            with connect() as conn:
                cursor = conn.execute("DELETE FROM resources WHERE id = ?", (record_id,))
                conn.commit()
                db_deleted = cursor.rowcount > 0
            messages.append("数据库记录已删除" if db_deleted else "数据库中未找到该记录")
        except sqlite3.Error as exc:
            db_error = str(exc)
            messages.append(f"数据库删除失败: {db_error}，已保留本地 PDF")

    if not db_error:
        if target_pdf and os.path.isfile(target_pdf):
            if not _is_allowed_pdf_path(target_pdf):
                messages.append("PDF 路径不在允许的目录内，已拒绝删除物理文件")
            elif other_refs > 0:
                messages.append(f"本地 PDF 仍被其他 {other_refs} 条记录引用，已安全保留物理文件")
            else:
                try:
                    os.remove(target_pdf)
                    pdf_deleted = True
                    messages.append("PDF 文件已删除（无其他引用）")
                except OSError as exc:
                    messages.append(f"PDF 删除失败: {exc}")
        elif pdf_path:
            messages.append("本地 PDF 物理文件不存在")
        else:
            messages.append("无关联 PDF")

    invalidate_scans()
    return {
        "ok": db_deleted or pdf_deleted,
        "record_id": str(record_id),
        "db_deleted": db_deleted,
        "pdf_deleted": pdf_deleted,
        "other_refs": other_refs,
        "message": "，".join(messages),
    }


def list_backups() -> List[Dict[str, Any]]:
    """列出与主库同目录的历史 .bak 备份（对齐旧版维护中心的备份清单）。"""
    db_path = get_db_path()
    folder = os.path.dirname(os.path.abspath(db_path))
    items: List[Dict[str, Any]] = []
    # backup_db 生成的是 all_data.db.bak_<tag>_<timestamp>，只匹配 *.bak
    # 会让所有真实备份都从清单中消失；但也不能把同目录任意 .bak 文件
    # （配置/凭证备份）当作数据库备份暴露出去。
    for path in glob.glob(os.path.join(folder, "*.bak*")):
        if not os.path.isfile(path):
            continue
        name = os.path.basename(path).lower()
        if ".db.bak" not in name and ".sqlite.bak" not in name:
            continue
        try:
            stat = os.stat(path)
        except OSError:
            continue
        items.append({
            "name": os.path.basename(path),
            "size_mb": round(stat.st_size / (1024 * 1024), 2),
            "mtime": int(stat.st_mtime),
            "path": path,
        })
    return sorted(items, key=lambda item: item["mtime"], reverse=True)


def get_cache_overview() -> Dict[str, Any]:
    """PDF 缩略缓存预热覆盖率（对齐旧版「缓存预热」页签的只读统计）。"""
    thumb_dir = os.path.join(PROJECT_ROOT, "cache", "pdf_thumbs")
    done_flags = 0
    page_images = 0
    if os.path.isdir(thumb_dir):
        for name in os.listdir(thumb_dir):
            if name.endswith("_done.flag"):
                done_flags += 1
            elif name.endswith(".jpg"):
                page_images += 1

    pdf_records = 0
    if os.path.exists(get_db_path()):
        with connect() as conn:
            pdf_records = conn.execute(
                "SELECT COUNT(*) FROM resources WHERE pdf_path IS NOT NULL AND pdf_path != ''"
            ).fetchone()[0]
    coverage = round(done_flags / pdf_records * 100, 1) if pdf_records else 0.0
    return {
        "pdf_records": pdf_records,
        "warm_units": done_flags,
        "page_images": page_images,
        "coverage": coverage,
        "cache_dir": thumb_dir,
    }


def get_analytics() -> Dict[str, Any]:
    """统计大盘数据，复刻 viewer.py 的 get_dashboard_analytics_data 查询语义。"""
    db_path = get_db_path()
    if not os.path.exists(db_path):
        return {}
    with connect() as conn:
        total_records = conn.execute("SELECT COUNT(*) FROM resources").fetchone()[0]
        has_pdf_records = conn.execute(
            "SELECT COUNT(*) FROM resources WHERE pdf_path IS NOT NULL AND pdf_path != ''"
        ).fetchone()[0]

        source_data = [
            {"source": row[0] or "未知", "count": row[1]}
            for row in conn.execute(
                "SELECT source, COUNT(*) AS cnt FROM resources GROUP BY source ORDER BY cnt DESC"
            )
        ]
        cat_data = [
            {"category": row[0], "count": row[1]}
            for row in conn.execute(
                "SELECT category, COUNT(*) AS cnt FROM resources "
                "WHERE category IS NOT NULL AND category != '' "
                "GROUP BY category ORDER BY cnt DESC LIMIT 12"
            )
        ]
        timeline_rows = conn.execute(
            "SELECT substr(publish_time, 1, 7) AS ym, COUNT(*) AS cnt "
            "FROM resources "
            # 历史数据的未知日期哨兵是 'Unknown_Date' 而不是 'Unknown'，
            # 只按 !='Unknown' 过滤会把 29k+ 条记录聚成名为 "Unknown" 的月份，
            # 且其排序在 "YYYY-MM" 之后，会顶到趋势图最右侧，这里改用严格日期前缀匹配。
            "WHERE publish_time GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]*' "
            "GROUP BY ym ORDER BY ym DESC LIMIT 16"
        ).fetchall()
        timeline_data = [
            {"month": row[0], "count": row[1]} for row in reversed(timeline_rows)
        ]
        matrix_data = []
        for row in conn.execute(
            "SELECT source, COUNT(*) AS total, "
            "SUM(CASE WHEN pdf_path IS NOT NULL AND pdf_path != '' THEN 1 ELSE 0 END) AS pdf_count "
            "FROM resources GROUP BY source ORDER BY total DESC"
        ):
            src = row[0] or "未知"
            total = row[1]
            pdfs = row[2] or 0
            matrix_data.append({
                "source": src,
                "total": total,
                "pdf_count": pdfs,
                "rate": round(pdfs / total * 100, 1) if total else 0.0,
            })

        categories_count = conn.execute(
            "SELECT COUNT(DISTINCT category) FROM resources "
            "WHERE category IS NOT NULL AND category != ''"
        ).fetchone()[0]

    db_size_mb = round(os.path.getsize(db_path) / (1024 * 1024), 1)
    return {
        "total_records": total_records,
        "has_pdf_records": has_pdf_records,
        "pdf_rate": round(has_pdf_records / total_records * 100, 1) if total_records else 0.0,
        "db_size_mb": db_size_mb,
        "sources_count": len(source_data),
        "categories_count": categories_count,
        "source_data": source_data,
        "cat_data": cat_data,
        "timeline_data": timeline_data,
        "matrix_data": matrix_data,
    }
