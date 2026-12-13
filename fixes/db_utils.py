"""fixes/ 目录数据库与文件维护操作公共工具库 (fixes/db_utils.py)

主要用途与功能概览：
1. 模块环境引导 (setup_fixes_module):
   - 自动定位项目根目录并安全插入 sys.path，保证 fixes/ 内脚本可直接作为入口独立执行。
   - 初始化 Windows 控制台 UTF-8 编码输出，防止中文乱码。

2. 数据库连接与元数据探测:
   - get_db_path: 统一解析并返回有效的 SQLite 数据库路径（优先使用参数指定路径，缺省回退到 config.get_db_path()）。
   - get_connection: 获取标准 SQLite 数据库连接。
   - get_columns: 使用 PRAGMA table_info 探测指定数据表（默认 resources）的全部现有列名字段。
   - get_total_count: 快速统计指定数据表中的记录总行数。

3. 路径安全解析 (resolve_pdf_path):
   - 兼容处理数据库中存储的历史相对路径与绝对路径，统一转换为项目根目录下的有效绝对路径。

4. 统一导出规范与导出器 (get_export_dir / export_records_to_db / export_to_csv):
   - 导出目录优先级：优先 D:\\ 盘；若 D 盘不可用则导出至 temp_profiles/ 目录；支持 EXPORT_DIR / CSV_OUTPUT_DIR 环境变量覆盖。
   - 默认导出为 SQLite .db 独立文件，同时支持 utf-8-sig CSV 审计表与 JSON 数据导出。

5. 级联数据安全与物理文件清理 (delete_records_cascade_pdf):
   - 所有删除数据库记录操作强制且必须同步级联删除关联的物理 PDF 文件，彻底杜绝磁盘孤儿文件残留。
   - backup_db: 在执行任何破坏性写入前自动创建 .bak 副本。
   - format_size / vacuum_db: 容量易读格式化与磁盘碎片压缩。

6. 统一控制台 UI 与交互循环支持:
   - print_banner / print_section / print_step / print_success / print_warning / print_error
   - confirm_action / pause_for_user / ask_choice
"""

import csv
import json
import os
import re
import sqlite3
import sys
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union


# 安全表名白名单正则：仅允许字母、数字与下划线，杜绝 SQL 注入
_TABLE_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

def _safe_table_name(table_name: str, default: str = "resources") -> str:
    """校验并返回安全的 SQLite 表名（防止 SQL 注入）"""
    if not table_name:
        return default
    if _TABLE_NAME_RE.match(table_name):
        return table_name
    print(f"[-] 警告: 检测到非法表名 {table_name!r}，已回退为默认表 {default!r}")
    return default


# 安全列名白名单正则：仅允许字母、数字与下划线，杜绝注入与结构破坏
_COLUMN_NAME_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def _safe_column_name(name: str) -> str:
    """校验列名，非法列名直接抛出 ValueError（由调用方决定是否中断导出）"""
    if not isinstance(name, str) or not _COLUMN_NAME_RE.match(name):
        raise ValueError(f"非法列名: {name!r}")
    return name


def _quote_identifier(name: str) -> str:
    """用双引号包裹 SQLite 标识符，并转义内部双引号"""
    safe = _safe_column_name(name)
    return '"' + safe.replace('"', '""') + '"'


def setup_fixes_module() -> str:
    """将项目根目录加入 sys.path 并配置 UTF-8 控制台

    供 fixes/ 下各脚本在模块顶部调用。
    Returns:
        项目根目录绝对路径
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)

    # 配置 UTF-8 控制台
    from utils import setup_console_utf8  # noqa: E402
    setup_console_utf8()
    return root


# ===================================================================
# 1. 数据库连接、探测与路径解析
# ===================================================================

def get_connection(db_path: str) -> sqlite3.Connection:
    """打开 SQLite 数据库连接"""
    return sqlite3.connect(db_path)


def get_columns(cursor: sqlite3.Cursor, table_name: str = "resources") -> List[str]:
    """获取指定表所有列名（默认 resources 表）"""
    table_name = _safe_table_name(table_name)
    cursor.execute(f"PRAGMA table_info({table_name})")
    return [row[1] for row in cursor.fetchall()]


def get_total_count(conn: sqlite3.Connection, table_name: str = "resources") -> int:
    """获取指定表的记录总数"""
    table_name = _safe_table_name(table_name)
    cursor = conn.cursor()
    cursor.execute(f"SELECT COUNT(*) FROM {table_name}")
    row = cursor.fetchone()
    return row[0] if row else 0


def get_db_path(db_path: Optional[str] = None) -> str:
    """获取数据库路径，若未指定则使用 config 中的默认路径

    Args:
        db_path: 可选的自定义路径，若提供则直接返回

    Returns:
        有效的数据库文件绝对路径
    """
    if db_path:
        return db_path
    from config import get_db_path as _get_default_path  # noqa: E402
    return _get_default_path()


def resolve_pdf_path(pdf_path: str, project_root: Optional[str] = None) -> str:
    """将可能为相对路径的 pdf_path 转换为绝对路径

    数据库历史路径多为「pdf/YYYY/文件名.pdf」相对写法，而实际 PDF 根目录由
    config.PDF_BASE_DIR 决定（Windows 下默认位于项目外的 E:\\hide\\fuli_pdf）。
    因此按 PDF_BASE_DIR（含剥离 pdf/ 前缀）→ 项目根目录的顺序依次探测，
    返回第一个真实存在的文件；全部不存在时才回退为项目根目录拼接结果。

    Args:
        pdf_path: 数据库中存储的 pdf_path
        project_root: 可选项目根目录，未提供时自动计算

    Returns:
        绝对路径；若为空则返回空字符串
    """
    if not pdf_path:
        return ""
    raw = str(pdf_path)
    # M31/H31: 绝对路径仅在文件真实存在时才直接返回；路径失效时不能一刀切放行，
    # 否则级联删除 / 清理保护会绕过「PDF_BASE_DIR + 项目内 pdf/」白名单校验。
    # 文件不存在时继续走下方候选路径探测，兼容库内残留的陈旧绝对路径。
    if os.path.isabs(raw) and os.path.isfile(raw):
        return os.path.abspath(raw)
    root = project_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    fallback = os.path.join(root, raw)

    try:
        from config import PDF_BASE_DIR
    except Exception:
        PDF_BASE_DIR = ""

    clean_rel = raw.replace("\\", "/").lstrip("/")
    stripped = clean_rel[4:] if clean_rel.startswith("pdf/") else None
    candidates: List[str] = []
    if PDF_BASE_DIR:
        if stripped:
            candidates.append(os.path.join(PDF_BASE_DIR, stripped))
        candidates.append(os.path.join(PDF_BASE_DIR, clean_rel))
    candidates.append(fallback)
    candidates.append(os.path.join(root, "pdf", clean_rel))
    if stripped:
        candidates.append(os.path.join(root, "pdf", stripped))

    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    return fallback


# ===================================================================
# 2. 统一导出路径与导出处理器 (默认 DB，支持 CSV/JSON)
# ===================================================================

def get_export_dir(sub_dir: Optional[str] = "fuli_export") -> str:
    """获取统一的导出目录路径

    规则：
    1. 优先读取环境变量 EXPORT_DIR 或 CSV_OUTPUT_DIR
    2. 优先使用 D:\\ 盘根目录（若 D 盘存在）
    3. 若 D 盘不存在，则使用项目根目录下的 temp_profiles 目录
    4. 默认在基准目录下使用 fuli_export 专用子目录，避免工作台产物清单
       扫描到盘符根目录并暴露任意本地文件；指定 sub_dir 可覆盖子目录名

    Returns:
        已确保存在的导出目录绝对路径
    """
    export_env = os.environ.get("EXPORT_DIR") or os.environ.get("CSV_OUTPUT_DIR")
    if export_env:
        base_dir = export_env
    elif os.path.exists("D:\\"):
        base_dir = "D:\\"
    else:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        base_dir = os.path.join(root, "temp_profiles")

    if sub_dir:
        base_dir = os.path.join(base_dir, sub_dir)

    try:
        os.makedirs(base_dir, exist_ok=True)
    except Exception as e:
        print(f"[-] 创建导出目录失败 {base_dir}: {e}，回退到当前工作目录")
        base_dir = os.getcwd()

    return base_dir


def get_timestamp() -> str:
    """生成标准时间戳字符串 (YYYYMMDD_HHMMSS)"""
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _ensure_export_file_dir(out_dir: Optional[str], filepath: str) -> str:
    """确保自定义导出目录及目标文件父目录存在，避免 open/connect 时直接失败。"""
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    parent = os.path.dirname(os.path.abspath(filepath))
    if parent:
        os.makedirs(parent, exist_ok=True)
    return filepath


def export_records_to_db(
    records: List[Dict[str, Any]],
    filename: str,
    table_name: str = "resources",
    output_dir: Optional[str] = None,
    unique_col: Optional[str] = "url",
) -> str:
    """将记录列表无损导出为独立的 SQLite .db 数据库文件（默认导出格式）

    Args:
        records: 字典记录列表
        filename: 导出文件名（如 'fanhao_export_20260826.db'，若无 .db 后缀会自动补充）
        table_name: 数据表名，默认 'resources'
        output_dir: 指定导出目录，缺省时使用 get_export_dir()
        unique_col: 唯一索引字段，默认 'url'

    Returns:
        导出的数据库文件绝对路径
    """
    if not records:
        print("[-] 待导出的记录列表为空，未生成数据库文件。")
        return ""

    if not filename.lower().endswith(".db") and not filename.lower().endswith(".sqlite"):
        filename = f"{filename}.db"

    out_dir = output_dir or get_export_dir()
    filepath = filename if os.path.isabs(filename) else os.path.join(out_dir, filename)
    _ensure_export_file_dir(out_dir, filepath)

    if os.path.exists(filepath):
        backup_db(filepath, prefix_tag="export_overwrite")
        # H27: 只备份不清理会让新审计库在旧文件上 CREATE TABLE IF NOT EXISTS /
        # INSERT OR IGNORE，混入旧数据且沿用旧 schema。备份后删除旧文件，
        # 删除失败则改用 UUID 文件名，确保本次导出是干净的独立库。
        try:
            os.remove(filepath)
        except OSError as e:
            stem, ext = os.path.splitext(filepath)
            filepath = f"{stem}_{uuid.uuid4().hex}{ext}"
            print(f"[-] 删除旧导出文件失败({e})，改用唯一文件名: {filepath}")

    # 提取字段列表（过滤内部下划线私有字段）
    all_keys = []
    for r in records:
        for k in r.keys():
            if not k.startswith("_") and k not in all_keys:
                all_keys.append(k)

    table_name = _safe_table_name(table_name)
    # 所有进入 DDL/DML 的列名与唯一索引列必须先校验，非法值直接拒绝
    all_keys = [_safe_column_name(k) for k in all_keys]
    if unique_col is not None:
        unique_col = _safe_column_name(unique_col)

    quoted_table = _quote_identifier(table_name)
    quoted_cols = [_quote_identifier(c) for c in all_keys]

    if "id" not in all_keys:
        col_defs = ['"id" INTEGER PRIMARY KEY AUTOINCREMENT'] + [f"{_quote_identifier(col)} TEXT" for col in all_keys]
    else:
        col_defs = [f"{_quote_identifier(col)} TEXT" if col != "id" else '"id" INTEGER PRIMARY KEY' for col in all_keys]

    conn = sqlite3.connect(filepath)
    cursor = conn.cursor()
    cursor.execute(f"CREATE TABLE IF NOT EXISTS {quoted_table} ({', '.join(col_defs)})")

    if unique_col and unique_col in all_keys:
        index_name = _quote_identifier(f"idx_{table_name}_{unique_col}")
        cursor.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} ON {quoted_table}({_quote_identifier(unique_col)})")

    col_list = ", ".join(quoted_cols)
    placeholders = ", ".join(["?" for _ in all_keys])
    sql = f"INSERT OR IGNORE INTO {quoted_table} ({col_list}) VALUES ({placeholders})"

    rows_data = []
    for r in records:
        rows_data.append([r.get(k) for k in all_keys])

    cursor.executemany(sql, rows_data)
    conn.commit()
    conn.close()

    print(f"[+] 数据库导出完成: {filepath} (共 {len(records)} 条记录)")
    return filepath


def export_to_csv(
    records: List[Dict[str, Any]],
    filename: str,
    fieldnames: Optional[List[str]] = None,
    header_map: Optional[Dict[str, str]] = None,
    output_dir: Optional[str] = None,
) -> str:
    """将记录导出为带 UTF-8 BOM 的 CSV 审计文件

    Args:
        records: 字典记录列表
        filename: 导出文件名（若无 .csv 后缀会自动补充）
        fieldnames: 输出字段顺序，缺省时自动提取
        header_map: 英文键名到中文列名的映射字典（可选）
        output_dir: 指定导出目录，缺省时使用 get_export_dir()

    Returns:
        导出的 CSV 文件绝对路径
    """
    if not records:
        print("[-] 待导出的记录列表为空，未生成 CSV 文件。")
        return ""

    if not filename.lower().endswith(".csv"):
        filename = f"{filename}.csv"

    out_dir = output_dir or get_export_dir()
    filepath = filename if os.path.isabs(filename) else os.path.join(out_dir, filename)
    _ensure_export_file_dir(out_dir, filepath)

    if fieldnames is None:
        raw_keys = []
        for r in records:
            for k in r.keys():
                if not k.startswith("_") and k not in raw_keys:
                    raw_keys.append(k)
        fieldnames = raw_keys

    with open(filepath, "w", newline="", encoding="utf-8-sig") as f:
        if header_map:
            headers = [header_map.get(k, k) for k in fieldnames]
            writer = csv.writer(f)
            writer.writerow(headers)
            for rec in records:
                writer.writerow([rec.get(k, "") for k in fieldnames])
        else:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            for rec in records:
                clean = {k: v for k, v in rec.items() if not k.startswith("_")}
                writer.writerow(clean)

    print(f"[+] CSV 审计表导出完成: {filepath} (共 {len(records)} 条记录)")
    return filepath


def export_to_json(data: Any, filename: str, output_dir: Optional[str] = None) -> str:
    """将数据导出为格式化的 JSON 文件"""
    if not filename.lower().endswith(".json"):
        filename = f"{filename}.json"

    out_dir = output_dir or get_export_dir()
    filepath = filename if os.path.isabs(filename) else os.path.join(out_dir, filename)
    _ensure_export_file_dir(out_dir, filepath)

    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

    print(f"[+] JSON 文件导出完成: {filepath}")
    return filepath


# ===================================================================
# 3. 级联数据安全与物理文件清理 (删除记录时强制删除 PDF)
# ===================================================================

def _is_allowed_pdf_file(path: str, project_root: str) -> bool:
    """只允许删除 PDF_BASE_DIR 或项目内 pdf/ 目录下的 .pdf 文件。

    数据库中的 pdf_path 若被历史数据/手工修改为任意绝对路径，级联删除
    不应成为删除本地任意文件的入口；因此这里同时做「后缀必须为 .pdf」
    和「必须位于允许根目录」两道校验，并且不放行整个项目根目录。
    """
    # H3: 级联删除前强制 .pdf 后缀，非 PDF 文件一律拒绝
    if not str(path).lower().endswith(".pdf"):
        return False
    real = os.path.realpath(path)
    try:
        from config import PDF_BASE_DIR
        # H3: 允许根目录收窄为 PDF_BASE_DIR 与项目内 pdf/，不得放行整个项目根
        roots = [
            os.path.realpath(PDF_BASE_DIR),
            os.path.realpath(os.path.join(project_root, "pdf")),
        ]
    except Exception:
        roots = [os.path.realpath(os.path.join(project_root, "pdf"))]
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root:
                return True
        except (ValueError, OSError):
            continue
    return False


def _write_delete_compensation_manifest(
    root: str,
    table_name: str,
    record_ids: Sequence[Union[int, str]],
    pdf_paths: Sequence[str],
) -> str:
    """在级联删除前写补偿清单，供中断或物理删除失败时人工/脚本补偿。"""
    manifest_dir = os.path.join(root, "logs")
    os.makedirs(manifest_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    manifest_path = os.path.join(
        manifest_dir,
        f"cascade_delete_compensation_{stamp}_{uuid.uuid4().hex[:8]}.json",
    )
    payload = {
        "created_at": datetime.now().isoformat(timespec="milliseconds"),
        "status": "pending",
        "table": table_name,
        "record_ids": [str(i) for i in record_ids],
        "pdf_paths": list(pdf_paths),
        "failed_pdf_paths": [],
    }
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return manifest_path


def delete_records_cascade_pdf(
    conn: sqlite3.Connection,
    record_ids: Sequence[Union[int, str]],
    table_name: str = "resources",
    project_root: Optional[str] = None,
    is_run: bool = True,
) -> Tuple[int, int, int, int]:
    """批量删除数据库记录，并在无其他活跃记录引用时安全级联删除对应的物理 PDF 文件（共享 PDF 安全保护）

    Args:
        conn: 数据库连接
        record_ids: 要删除的记录 ID 列表
        table_name: 表名，默认 'resources'
        project_root: 项目根目录
        is_run: 是否正式执行删除；False 时为 Dry Run 预览模式，仅统计不删除

    Returns:
        (deleted_records, deleted_pdfs, failed_pdfs, freed_bytes)
        Dry Run 模式下返回 (待删除记录数, 将删除的 PDF 数, 0, 将释放的字节数)
    """
    if not record_ids:
        return 0, 0, 0, 0

    root = project_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    table_name = _safe_table_name(table_name)
    cursor = conn.cursor()

    id_list = [str(i) for i in record_ids]
    id_set = set(id_list)
    id_int_set = set(int(i) for i in record_ids if str(i).isdigit())

    # 1. 查询待删除记录对应的 pdf_path 及其物理文件
    norm_to_abs: Dict[str, str] = {}
    norm_to_raws: Dict[str, set] = {}
    all_raw_paths = set()

    batch_size = 500
    for i in range(0, len(id_list), batch_size):
        batch = id_list[i : i + batch_size]
        placeholders = ",".join("?" for _ in batch)
        cursor.execute(
            f"SELECT pdf_path FROM {table_name} WHERE id IN ({placeholders}) AND pdf_path IS NOT NULL AND pdf_path != ''",
            batch,
        )
        for (p,) in cursor.fetchall():
            if not p:
                continue
            all_raw_paths.add(p)
            abs_p = resolve_pdf_path(p, root)
            if abs_p and os.path.exists(abs_p):
                if not _is_allowed_pdf_file(abs_p, root):
                    print(f"  [-] 跳过不在允许目录内的 PDF（拒绝级联删除）: {abs_p}")
                    continue
                norm_key = abs_p.lower().replace("\\", "/")
                norm_to_abs[norm_key] = abs_p
                norm_to_raws.setdefault(norm_key, set()).add(p)

    # 2. 检查是否有不在待删除列表中的记录依然引用这些 PDF（共享引用保护）
    safe_to_delete_pdf_keys = set(norm_to_abs.keys())
    raw_path_list = list(all_raw_paths)
    for i in range(0, len(raw_path_list), batch_size):
        raw_batch = raw_path_list[i : i + batch_size]
        placeholders = ",".join("?" for _ in raw_batch)
        cursor.execute(
            f"SELECT id, pdf_path FROM {table_name} WHERE pdf_path IN ({placeholders})",
            raw_batch,
        )
        for rid, p_val in cursor.fetchall():
            if str(rid) not in id_set and int(rid) not in id_int_set:
                for norm_key, raws in norm_to_raws.items():
                    if p_val in raws:
                        safe_to_delete_pdf_keys.discard(norm_key)

    # 2.1 兼容绝对/相对路径、斜杠方向、大小写等不同写法：按文件名回查后归一化比对
    basenames = sorted({
        os.path.basename(p.replace("\\", "/"))
        for p in all_raw_paths
        if p and os.path.basename(p.replace("\\", "/"))
    })
    for i in range(0, len(basenames), 100):
        name_batch = basenames[i : i + 100]
        like_clause = " OR ".join("pdf_path LIKE ? ESCAPE '\\'" for _ in name_batch)
        like_params = []
        for name in name_batch:
            # 文件名中的 \ % _ 是字面量，必须转义后再放入 LIKE 模式；
            # 否则 %/_ 会被当成通配符，令共享 PDF 被误判为仍有引用而过度保护。
            escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_params.append(f"%{escaped}")
        cursor.execute(
            f"SELECT id, pdf_path FROM {table_name} WHERE {like_clause}",
            like_params,
        )
        for rid, p_val in cursor.fetchall():
            if str(rid) in id_set or (str(rid).isdigit() and int(rid) in id_int_set):
                continue
            abs_p = resolve_pdf_path(p_val, root)
            if not abs_p:
                continue
            norm_key = abs_p.lower().replace("\\", "/")
            if norm_key in safe_to_delete_pdf_keys:
                safe_to_delete_pdf_keys.discard(norm_key)

    pdf_paths_to_delete = [norm_to_abs[k] for k in safe_to_delete_pdf_keys if k in norm_to_abs]

    # 3. 物理删除无其他引用的 PDF 文件
    deleted_pdfs = 0
    failed_pdfs = 0
    freed_bytes = 0

    if not is_run:
        # Dry Run 预览模式：仅统计将删除的 PDF 与可释放空间，不做任何删除
        for pdf_path in pdf_paths_to_delete:
            try:
                freed_bytes += os.path.getsize(pdf_path)
                deleted_pdfs += 1
            except Exception:
                pass
        print(f"[*] [Dry Run] 预览模式：将删除 {len(id_list)} 条数据库记录，"
              f"级联清理 {deleted_pdfs} 个无共享引用的 PDF（未实际执行）")
        return len(id_list), deleted_pdfs, 0, freed_bytes

    # 4. 先写补偿清单，再删除数据库记录并提交，最后清理物理文件。
    #    中途中断或物理删除失败时，清单保留完整记录 ID 与 PDF 路径，可据此补偿。
    manifest_path = ""
    if pdf_paths_to_delete:
        try:
            manifest_path = _write_delete_compensation_manifest(
                root, table_name, id_list, pdf_paths_to_delete
            )
        except Exception as e:
            print_error(f"写级联删除补偿清单失败，已取消删除: {e}")
            return 0, 0, 0, 0

    total_deleted_records = 0
    for i in range(0, len(id_list), batch_size):
        batch = id_list[i : i + batch_size]
        placeholders = ",".join("?" for _ in batch)
        cursor.execute(f"DELETE FROM {table_name} WHERE id IN ({placeholders})", batch)
        total_deleted_records += cursor.rowcount

    conn.commit()

    failed_pdf_paths: List[str] = []
    for pdf_path in pdf_paths_to_delete:
        try:
            sz = os.path.getsize(pdf_path)
            os.remove(pdf_path)
            deleted_pdfs += 1
            freed_bytes += sz
        except Exception as e:
            failed_pdfs += 1
            failed_pdf_paths.append(pdf_path)
            print(f"  [-] 级联删除物理 PDF 失败 {pdf_path}: {e}")

    if manifest_path:
        try:
            if failed_pdf_paths:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                manifest["status"] = "partial"
                manifest["failed_pdf_paths"] = failed_pdf_paths
                with open(manifest_path, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, indent=2)
                print_error(f"级联删除存在 {failed_pdfs} 个物理文件失败，补偿清单已保留: {manifest_path}")
            else:
                os.remove(manifest_path)
        except Exception as e:
            print_error(f"更新补偿清单失败 {manifest_path}: {e}")

    return total_deleted_records, deleted_pdfs, failed_pdfs, freed_bytes


def backup_db(db_path: str, prefix_tag: str = "") -> str:
    """正式执行写入前备份 SQLite 数据库

    Args:
        db_path: 数据库文件路径
        prefix_tag: 备份文件名可选标记

    Returns:
        备份文件的完整路径
    """
    # 毫秒 + UUID 后缀，避免同一秒内多次备份互相覆盖
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    timestamp = f"{stamp}_{uuid.uuid4().hex[:8]}"
    tag = f"_{prefix_tag}" if prefix_tag else ""
    backup_path = f"{db_path}.bak{tag}_{timestamp}"
    try:
        # resources 库使用 WAL 模式，最近提交的数据可能还在 -wal 文件里。
        # 直接 copy2 主库文件会丢失这部分事务，恢复后等于丢数据。
        # 使用 SQLite 官方 backup API 生成一致性快照（自动包含 WAL 内容）。
        src = sqlite3.connect(db_path, timeout=30)
        try:
            dst = sqlite3.connect(backup_path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()
        print(f"[+] 数据库备份成功: {backup_path}")
        return backup_path
    except Exception as e:
        print(f"[-] 备份数据库失败: {e}")
        raise


def format_size(num_bytes: float) -> str:
    """将字节数格式化为易读的大小字符串"""
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} GB"
    if num_bytes >= 1024 ** 2:
        return f"{num_bytes / (1024 ** 2):.2f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes:.0f} B"


def vacuum_db(conn: sqlite3.Connection) -> bool:
    """执行 VACUUM 释放已删除记录占用的数据库磁盘空间"""
    print("[*] 正在执行 VACUUM 压缩数据库以回收磁盘空间...")
    try:
        conn.commit()
    except Exception:
        pass
    old_iso = conn.isolation_level
    try:
        conn.isolation_level = None
        conn.execute("VACUUM")
        print("[+] 数据库压缩完成！")
        return True
    except Exception as e:
        print(f"[-] VACUUM 执行失败: {e}")
        return False
    finally:
        try:
            conn.isolation_level = old_iso
        except Exception:
            pass


# ===================================================================
# 4. 统一控制台 UI、提示符与交互循环辅助函数
# ===================================================================

def print_banner(title: str, width: int = 60) -> None:
    """打印标准风格的主标题 Banner"""
    print("\n" + "=" * width)
    print(title.center(width))
    print("=" * width)


def print_section(title: str, width: int = 60) -> None:
    """打印标准风格的子分节标题"""
    print("\n" + "─" * width)
    print(f"  {title}")
    print("─" * width)


def print_step(msg: str) -> None:
    """打印步骤/常规信息"""
    print(f"[*] {msg}")


def print_success(msg: str) -> None:
    """打印成功状态信息"""
    print(f"[+] {msg}")


def print_warning(msg: str) -> None:
    """打印警告信息"""
    print(f"[!] {msg}")


def print_error(msg: str) -> None:
    """打印错误信息"""
    print(f"[-] {msg}")


def confirm_action(prompt: str, default: bool = False) -> bool:
    """统一的交互式确认提示

    Args:
        prompt: 提示文本
        default: 回车时的默认值 (True 为 Y, False 为 N)

    Returns:
        用户是否确认 (True/False)
    """
    tag = "[Y/n]" if default else "[y/N]"
    full_prompt = f"{prompt} {tag}: "
    try:
        ans = input(full_prompt).strip().lower()
        if not ans:
            return default
        return ans in ("y", "yes", "true", "1")
    except (KeyboardInterrupt, EOFError):
        print()
        return False


def pause_for_user(msg: str = "按回车键继续...") -> None:
    """暂停并等待用户回车，防止控制台直接退出"""
    try:
        input(f"\n{msg}")
    except (KeyboardInterrupt, EOFError):
        print()


def resolve_run_mode(args, allow_yes: bool = True) -> bool:
    """统一解析「正式执行」开关，--dry-run 永远拥有最高优先级。

    Args:
        args: argparse / SimpleNamespace 参数对象
        allow_yes: 是否把 --yes 也视为正式执行（部分子命令仅用 -y 跳过确认）

    Returns:
        True 表示允许写库/删文件；False 表示预览

    历史实现各脚本写法不一致：有的用 args.run，有的用 args.run or args.yes，
    且都未检查 --dry-run。用户同时传入 --run 与 --dry-run 时仍会真实写库，
    与「--dry-run 显式指定预览模式」的语义冲突。
    """
    if getattr(args, "dry_run", False):
        return False
    run = bool(getattr(args, "run", False))
    if allow_yes:
        run = run or bool(getattr(args, "yes", False))
    return run
