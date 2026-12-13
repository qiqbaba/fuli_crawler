# -*- coding: utf-8 -*-
"""工作台产物文件（备份 / 导出库 / 审计表 / 报告）的清单与下载白名单。

旧版 Streamlit 工作台的导出结果只把落盘路径打印在日志里，用户需要自己去
目录里找。新工作台提供清单、下载与「打开所在目录」，同时把可访问路径严格
限定在产物目录 + 允许的扩展名内，避免 HTTP 接口变成任意本地文件读取。
"""
from __future__ import annotations

import glob
import os
import threading
import time
from typing import Any, Dict, List, Optional

from config import PROJECT_ROOT

from . import db

# list_artifacts(limit=None) 需要遍历所有白名单根目录并逐个 stat 产物文件；
# 下载/定位接口每次校验路径白名单都会调用它，高频下载时重复全量 I/O 代价明显。
# 对全量结果加短 TTL 缓存，并用锁避免并发请求重复扫描同一批目录。
_ARTIFACTS_ALL_TTL = 5.0
# None 表示"未缓存"，空列表 [] 表示"已缓存且确实没有产物"。
# 旧实现用 [] 初始化并以真值判断，导致空结果缓存永远不命中、每次请求都全扫。
_ARTIFACTS_ALL_CACHE: Optional[List[Dict[str, Any]]] = None
_ARTIFACTS_ALL_TS = 0.0
_ARTIFACTS_ALL_LOCK = threading.Lock()

# 备份文件名为 <db>.bak_<tag>_<timestamp>，必须用 *.bak* 才能一并匹配
_SUFFIXES = ("*.bak*", "*.db", "*.sqlite", "*.csv", "*.md", "*.json", "*.log")
_KINDS = {
    ".bak": "备份",
    ".db": "导出库",
    ".sqlite": "导出库",
    ".csv": "审计表",
    ".md": "报告",
    ".json": "结果",
    ".log": "日志",
}
_ALLOWED_EXT = frozenset(_KINDS)
MAX_ITEMS = 60


def _export_dir() -> str:
    """与 fixes 侧所有导出任务共用同一个目录解析规则（默认 fuli_export 子目录）。"""
    try:
        from fixes.db_utils import get_export_dir

        return get_export_dir()
    except Exception:
        return os.path.join(PROJECT_ROOT, "temp_profiles", "fuli_export")


def _db_dir() -> str:
    return os.path.dirname(os.path.abspath(db.get_db_path()))


def allowed_roots() -> List[str]:
    """返回明确的产物根目录（保留真实大小写，便于前端展示）。

    旧实现把整个 PROJECT_ROOT 当作准入根，配合扩展名扫描会把项目根下的普通
    配置/日志/临时 DB 也列入可下载清单。这里只保留导出目录、缓存目录与数据库
    同目录（后者仅扫 *.bak* 备份），不能只靠扩展名判断（M22）。
    """
    roots = [
        _export_dir(),
        os.path.join(PROJECT_ROOT, "cache"),
        # db-backup 的备份写在数据库同目录（可能就是项目根，也可能在项目之外）。
        # list_artifacts 对该目录只扫描 *.bak*，不会把主库同级的其它文件暴露。
        _db_dir(),
    ]
    unique: List[str] = []
    seen = set()
    for root in roots:
        real = os.path.realpath(root)
        key = os.path.normcase(real)
        if key not in seen:
            seen.add(key)
            unique.append(real)
    return unique


def _under(root: str, path: str) -> bool:
    """Windows 大小写不敏感，统一 normcase 后再比较。"""
    try:
        normalized_root = os.path.normcase(os.path.realpath(root))
    except OSError:
        return False
    try:
        return os.path.commonpath(
            [normalized_root, os.path.normcase(os.path.realpath(path))]
        ) == normalized_root
    except ValueError:
        return False


def _kind_for(path: str) -> str:
    name = os.path.basename(path).lower()
    if ".bak" in name:
        return "备份"
    return _KINDS.get(os.path.splitext(name)[1], "其他")


def _is_allowed_artifact_name(path: str) -> bool:
    name = os.path.basename(path).lower()
    if name.endswith(".bak") or ".bak_" in name:
        # 只允许数据库备份（<db>.db.bak_... / <db>.db.bak），避免把
        # 数据库同目录下任意 .bak 文件（配置/凭证备份等）暴露为可下载产物。
        return ".db.bak" in name or ".sqlite.bak" in name
    return os.path.splitext(name)[1] in _ALLOWED_EXT


def _scan_artifacts() -> List[Dict[str, Any]]:
    """实际遍历白名单根目录，返回按修改时间倒序的全量产物清单。"""
    seen = set()
    items: List[Dict[str, Any]] = []
    # 正在使用的 SQLite 主库不是「产物」，避免在清单里被误当作导出库下载
    live_db = os.path.normcase(os.path.realpath(db.get_db_path()))
    export_root = os.path.normcase(os.path.realpath(_export_dir()))
    cache_root = os.path.normcase(os.path.realpath(os.path.join(PROJECT_ROOT, "cache")))
    db_root = os.path.normcase(os.path.realpath(_db_dir()))
    for root in allowed_roots():
        if not os.path.isdir(root):
            continue
        root_key = os.path.normcase(os.path.realpath(root))
        # 数据库目录只列出 .bak 备份（即便它就是项目根），避免暴露主库同级的
        # 其他 .db/.json/.log 文件；导出/缓存目录才按完整产物类型扫描。
        if root_key == db_root and root_key not in (export_root, cache_root):
            patterns = ("*.bak*",)
        else:
            patterns = _SUFFIXES
        for pattern in patterns:
            for path in glob.glob(os.path.join(root, pattern)):
                if not os.path.isfile(path):
                    continue
                if path.lower().endswith(("-wal", "-shm")):
                    continue
                if not _is_allowed_artifact_name(path):
                    continue
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                if stat.st_size == 0:
                    continue
                key = os.path.normcase(os.path.realpath(path))
                if key == live_db:
                    continue
                if key in seen:
                    continue
                seen.add(key)
                real = os.path.realpath(path)
                items.append({
                    "name": os.path.basename(real),
                    "path": real,
                    "dir": os.path.dirname(real),
                    "kind": _kind_for(real),
                    "size_mb": round(stat.st_size / (1024 * 1024), 2),
                    "mtime": int(stat.st_mtime),
                })
    return sorted(items, key=lambda item: item["mtime"], reverse=True)


def _all_artifacts() -> List[Dict[str, Any]]:
    """带短 TTL 的全量清单，供路径白名单校验复用，避免每次下载重复全量扫描。"""
    global _ARTIFACTS_ALL_CACHE, _ARTIFACTS_ALL_TS
    now = time.monotonic()
    with _ARTIFACTS_ALL_LOCK:
        if _ARTIFACTS_ALL_CACHE is not None and now - _ARTIFACTS_ALL_TS < _ARTIFACTS_ALL_TTL:
            return list(_ARTIFACTS_ALL_CACHE)
        scanned = _scan_artifacts()
        _ARTIFACTS_ALL_CACHE = scanned
        _ARTIFACTS_ALL_TS = time.monotonic()
        return list(scanned)


def list_artifacts(limit: Optional[int] = MAX_ITEMS) -> List[Dict[str, Any]]:
    """按修改时间倒序列出备份 / 导出产物，供前端直接下载或定位。"""
    if limit is None:
        return _all_artifacts()
    return _scan_artifacts()[:limit]


def resolve_for_request(raw: str) -> Optional[str]:
    """只接受产物清单内的文件，或产物根目录 / 清单文件所在目录。"""
    if not raw:
        return None
    real = os.path.realpath(raw)
    norm = os.path.normcase(real)
    if not any(_under(root, real) for root in allowed_roots()):
        return None
    if os.path.isfile(real):
        if not _is_allowed_artifact_name(real):
            return None
        # 白名单根目录虽收窄到产物子目录，仍须限制为清单内文件，
        # 否则目录内新增的任意 .md/.json/.log 都会被当成可下载产物。
        # 白名单必须覆盖全部产物，不能只取展示用的前 60 条，否则产物
        # 超过上限后旧文件的下载/定位链接会莫名 404。
        known_files = {
            os.path.normcase(os.path.realpath(item["path"]))
            for item in list_artifacts(limit=None)
        }
        if norm not in known_files:
            # 缓存只是候选集合优化，不能当最终存在性判定：产物在 TTL 窗口内
            # 刚落盘时旧快照还没有它，直接返回 None 会造成新产物短暂 404。
            # 未命中时绕过缓存实时重扫一次，既补齐陈旧窗口，又不放宽白名单。
            known_files = {
                os.path.normcase(os.path.realpath(item["path"]))
                for item in _scan_artifacts()
            }
        # 最终存在性以文件系统当前状态为准（缓存/实时清单只作候选优化），
        # 产物刚被删除时立即失效，不会返回已不存在的路径。
        if norm not in known_files or not os.path.isfile(real):
            return None
        return real
    if os.path.isdir(real):
        # 只允许打开产物根目录或清单中文件所在的目录，避免借「打开目录」
        # 访问导出盘下的任意子目录
        known_dirs = {
            os.path.normcase(os.path.realpath(item["dir"]))
            for item in list_artifacts(limit=None)
        }
        if norm not in known_dirs:
            known_dirs = {
                os.path.normcase(os.path.realpath(item["dir"]))
                for item in _scan_artifacts()
            }
        root_dirs = {
            os.path.normcase(os.path.realpath(root)) for root in allowed_roots()
        }
        if (norm in known_dirs or norm in root_dirs) and os.path.isdir(real):
            return real
    return None
