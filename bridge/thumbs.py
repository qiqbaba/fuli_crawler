# -*- coding: utf-8 -*-
"""PDF 封面页按需光栅化与磁盘缓存。

复用 viewer.py 中 PDFRequestHandler 的思路，但对请求路径做白名单校验，
避免 HTTP 接口被用作任意本地文件读取。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from typing import Optional, Tuple

from config import PROJECT_ROOT, get_pdf_base_dir

from .db import resolve_pdf_path

THUMB_CACHE_DIR = os.path.join(PROJECT_ROOT, "cache", "pdf_thumbs")


def _allowed_roots() -> Tuple[str, ...]:
    """每次请求都重新解析 PDF 根目录，避免 cloud 模式切换后沿用旧白名单。"""
    return tuple(
        os.path.normcase(os.path.realpath(root))
        for root in (get_pdf_base_dir(), PROJECT_ROOT)
    )


def resolve_for_request(raw_path: str) -> Optional[str]:
    """把数据库中的 pdf_path 解析为受允许的本地 PDF 绝对路径。"""
    resolved = resolve_pdf_path(raw_path)
    if not resolved:
        return None
    real = os.path.normcase(os.path.realpath(resolved))
    if not real.lower().endswith(".pdf"):
        return None
    for root in _allowed_roots():
        if real == root:
            return resolved
        # 盘符根（如 E:\）已自带尾部分隔符，直接 + os.sep 会得到 E:\\，
        # 导致该根下所有文件都被判为不在白名单。
        prefix = root if root.endswith(os.sep) else root + os.sep
        if real.startswith(prefix):
            return resolved
    return None


def render_page(real_path: str, page: int, dpi: int, quality: int) -> Optional[bytes]:
    """缓存键与 fixes/warmup_pdf_cache.render_single_pdf 完全一致：

    key = md5(路径_修改时间_DPI_质量)，单页文件名 {key}_{页码}.jpg，
    这样「缓存预热」任务写出的 {key}_done.flag 与全部页图能被浏览页直接命中。
    """
    os.makedirs(THUMB_CACHE_DIR, exist_ok=True)
    mtime = os.path.getmtime(real_path)
    # 缓存键必须与 fixes/warmup_pdf_cache._thumb_key 完全一致：
    # 统一用 normcase(abspath(path))，避免 Windows 大小写/分隔符差异导致
    # 预热写入的键与浏览端读取的键不匹配、预热失效。
    normalized_path = os.path.normcase(os.path.abspath(real_path))
    key = hashlib.md5(f"{normalized_path}_{mtime}_{dpi}_{quality}".encode("utf-8")).hexdigest()
    cache_path = os.path.join(THUMB_CACHE_DIR, f"{key}_{page}.jpg")

    if os.path.isfile(cache_path):
        with open(cache_path, "rb") as f:
            return f.read()

    import pymupdf

    with pymupdf.open(real_path) as doc:
        if not 0 <= page < len(doc):
            return None
        pix = doc[page].get_pixmap(dpi=dpi)
        try:
            data = pix.tobytes("jpeg", jpg_quality=quality)
        except TypeError:
            data = pix.tobytes("jpeg", quality)

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            dir=THUMB_CACHE_DIR, prefix=f"{key}_{page}.", suffix=".tmp", delete=False
        ) as f:
            tmp_path = f.name
            f.write(data)
        os.replace(tmp_path, cache_path)
    except PermissionError:
        # Windows 下其它请求可能正在读取已生成的缓存，此时直接复用该文件。
        if not os.path.isfile(cache_path):
            raise
        with open(cache_path, "rb") as f:
            return f.read()
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
    return data
