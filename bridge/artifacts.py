# -*- coding: utf-8 -*-
"""工作台产物文件（备份 / 导出库 / 审计表 / 报告）的清单与下载白名单。

旧版 Streamlit 工作台的导出结果只把落盘路径打印在日志里，用户需要自己去
目录里找。新工作台提供清单、下载与「打开所在目录」，同时把可访问路径严格
限定在产物目录 + 允许的扩展名内，避免 HTTP 接口变成任意本地文件读取。
"""
from __future__ import annotations

import glob
import os
from typing import Any, Dict, List, Optional

from config import PROJECT_ROOT

from . import db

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


def allowed_roots() -> List[str]:
    """返回产物根目录（保留真实大小写，便于前端展示）。"""
    roots = [
        # 数据库可能位于项目外（如 ../seju/all_data.db），审计报告仍写在项目根目录。
        # 不直接暴露数据库所在目录，避免把主库同级的所有文件都纳入产物清单。
        PROJECT_ROOT,
        _export_dir(),
        os.path.join(PROJECT_ROOT, "cache"),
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
        return True
    return os.path.splitext(name)[1] in _ALLOWED_EXT


def list_artifacts(limit: int = MAX_ITEMS) -> List[Dict[str, Any]]:
    """按修改时间倒序列出备份 / 导出产物，供前端直接下载或定位。"""
    seen = set()
    items: List[Dict[str, Any]] = []
    # 正在使用的 SQLite 主库不是「产物」，避免在清单里被误当作导出库下载
    live_db = os.path.normcase(os.path.realpath(db.get_db_path()))
    for root in allowed_roots():
        if not os.path.isdir(root):
            continue
        for pattern in _SUFFIXES:
            for path in glob.glob(os.path.join(root, pattern)):
                if not os.path.isfile(path):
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
    return sorted(items, key=lambda item: item["mtime"], reverse=True)[:limit]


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
        # 白名单根目录可能是整个导出盘（如 D:\），若不限制为清单内文件，
        # 接口会变成任意 .md/.json/.log 的本地文件下载器。
        known_files = {
            os.path.normcase(os.path.realpath(item["path"]))
            for item in list_artifacts()
        }
        if norm not in known_files:
            return None
        return real
    if os.path.isdir(real):
        # 只允许打开产物根目录或清单中文件所在的目录，避免借「打开目录」
        # 访问导出盘下的任意子目录
        known_dirs = {
            os.path.normcase(os.path.realpath(item["dir"]))
            for item in list_artifacts()
        }
        root_dirs = {
            os.path.normcase(os.path.realpath(root)) for root in allowed_roots()
        }
        if norm in known_dirs or norm in root_dirs:
            return real
    return None
