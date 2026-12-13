#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
PDF 预览缩略图全量预热工具 (PDF Thumbnail Cache Warmup)
用于批量/离线并发将数据库中所有 PDF 文件的预览缩略图光栅化并写入 cache/pdf_thumbs，
使得在 Web 界面 (viewer.py) 浏览时 100% 命中缓存，实现 0 毫秒秒开。
"""

import os
import sys
import sqlite3
import hashlib
import time
import uuid
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor, as_completed
import pymupdf

# 确保项目根目录在 sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from config import get_db_path
from utils.logger import get_logger

logger = get_logger("warmup_pdf_cache")

_BRIDGE_RESOLVE_PDF_PATH = None

PDF_THUMB_CACHE_DIR = os.path.join(PROJECT_ROOT, "cache", "pdf_thumbs")


def _atomic_replace(src: str, dst: str) -> bool:
    """原子替换临时文件到目标路径，返回是否真正落盘成功。

    H30: PermissionError 等失败必须显式返回 False，绝不能吞异常后让调用方
    误以为替换成功——否则陈旧/损坏文件会被 done.flag 标记为完整。
    """
    try:
        os.replace(src, dst)
        return True
    except Exception as exc:
        logger.warning("[-] 原子替换失败 src=%s dst=%s: %s", src, dst, exc)
        return False


def _is_valid_jpeg(path: str) -> bool:
    """H30: 内容校验——文件非空且带 JPEG 文件头，避免空壳/截断图冒充完整缓存。"""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) < 4:
            return False
        with open(path, "rb") as f:
            return f.read(3) == b"\xff\xd8\xff"
    except OSError:
        return False


def _verify_jpeg_file(path: str, expected_bytes: bytes) -> bool:
    """H30: 校验目标文件内容与本次渲染字节完全一致，防止 PermissionError 时旧图冒充新图。"""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) != len(expected_bytes):
            return False
        with open(path, "rb") as f:
            return f.read() == expected_bytes
    except OSError:
        return False


def resolve_pdf_path(raw_path: str) -> str:
    """复用 bridge.db.resolve_pdf_path，确保预热端与浏览端路径解析规则完全一致。

    函数内延迟导入，避免 fixes 包与 bridge 包在模块加载阶段形成循环依赖。
    """
    global _BRIDGE_RESOLVE_PDF_PATH
    if _BRIDGE_RESOLVE_PDF_PATH is None:
        try:
            from bridge.db import resolve_pdf_path as bridge_resolve_pdf_path
        except Exception as exc:
            logger.error("[-] 加载 bridge.db.resolve_pdf_path 失败: %s", exc, exc_info=True)
            return ""
        _BRIDGE_RESOLVE_PDF_PATH = bridge_resolve_pdf_path
    return _BRIDGE_RESOLVE_PDF_PATH(raw_path)


def _thumb_key(real_path: str, mtime: float, dpi: int, quality: int) -> str:
    """缓存键统一使用 normcase 后的绝对路径，避免 Windows 大小写/分隔符差异。"""
    normalized_path = os.path.normcase(os.path.abspath(real_path))
    return hashlib.md5(f"{normalized_path}_{mtime}_{dpi}_{quality}".encode("utf-8")).hexdigest()


def _is_cache_complete(real_path: str, key: str) -> bool:
    """仅存在 done.flag 不足以判定命中，必须确认每页图均落盘且内容有效。"""
    done_flag = os.path.join(PDF_THUMB_CACHE_DIR, f"{key}_done.flag")
    if not os.path.isfile(done_flag):
        return False
    try:
        with pymupdf.open(real_path) as doc:
            for i in range(len(doc)):
                if not _is_valid_jpeg(os.path.join(PDF_THUMB_CACHE_DIR, f"{key}_{i}.jpg")):
                    return False
        return True
    except Exception as exc:
        logger.debug("[-] 校验缩略缓存完整性失败 path=%s key=%s: %s", real_path, key, exc)
        return False


def render_single_pdf(file_path: str, mtime: float, dpi: int = 105, quality: int = 75) -> bool:
    """底层光栅化与持久化磁盘缓存处理函数"""
    try:
        os.makedirs(PDF_THUMB_CACHE_DIR, exist_ok=True)
        key = _thumb_key(file_path, mtime, dpi, quality)
        done_flag = os.path.join(PDF_THUMB_CACHE_DIR, f"{key}_done.flag")

        if _is_cache_complete(file_path, key):
            return True

        with pymupdf.open(file_path) as doc:
            for i, page in enumerate(doc):
                cpath = os.path.join(PDF_THUMB_CACHE_DIR, f"{key}_{i}.jpg")
                pix = page.get_pixmap(dpi=dpi)
                img_bytes = pix.tobytes("jpeg", quality)
                tmp_path = f"{cpath}.{uuid.uuid4().hex}.tmp"
                try:
                    with open(tmp_path, "wb") as f:
                        f.write(img_bytes)
                    # H30: 替换必须成功且落盘内容与本次渲染字节一致，才允许继续
                    if not _atomic_replace(tmp_path, cpath):
                        logger.warning("[-] 第 %s 页缩略图替换失败，放弃写 done.flag: %s", i, cpath)
                        return False
                    if not _verify_jpeg_file(cpath, img_bytes):
                        logger.warning("[-] 第 %s 页缩略图内容校验失败，放弃写 done.flag: %s", i, cpath)
                        return False
                finally:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)

        # H30: 只有全部页图替换成功并通过内容校验后，才允许写 done.flag；
        # 任一步失败都会提前 return，绝不会把陈旧/损坏缓存标记为完整。
        tmp_flag = f"{done_flag}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp_flag, "w", encoding="utf-8") as f:
                f.write("1")
            if not _atomic_replace(tmp_flag, done_flag):
                logger.warning("[-] done.flag 替换失败，本次缓存不标记完整: %s", done_flag)
                return False
        finally:
            if os.path.exists(tmp_flag):
                os.remove(tmp_flag)
        return True
    except Exception as exc:
        logger.warning("[-] 渲染 PDF 缩略图失败 path=%s: %s", file_path, exc, exc_info=True)
        return False


def warmup_all_pdf_cache(max_workers: int = None, dpi: int = 105, quality: int = 75):
    db_path = get_db_path()
    if not os.path.exists(db_path):
        print(f"❌ 找不到数据库文件: {db_path}")
        return

    print("📊 正在从数据库读取 PDF 记录...")
    with closing(sqlite3.connect(db_path)) as conn:
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT id, title, pdf_path FROM resources WHERE pdf_path IS NOT NULL AND pdf_path != ''")
            rows = cursor.fetchall()
        finally:
            cursor.close()

    print(f"📋 共找到 {len(rows)} 条含 PDF 路径的记录。")
    if not rows:
        return

    os.makedirs(PDF_THUMB_CACHE_DIR, exist_ok=True)
    
    valid_tasks = []
    seen_task_keys = set()
    skipped_count = 0
    missing_count = 0
    duplicate_count = 0

    for item_id, title, raw_path in rows:
        resolved = resolve_pdf_path(raw_path)
        if not resolved or not os.path.exists(resolved):
            missing_count += 1
            continue
        try:
            mtime = os.path.getmtime(resolved)
            key = _thumb_key(resolved, mtime, dpi, quality)
            if key in seen_task_keys:
                duplicate_count += 1
                continue
            seen_task_keys.add(key)
            if _is_cache_complete(resolved, key):
                skipped_count += 1
            else:
                valid_tasks.append((resolved, mtime, title))
        except Exception as exc:
            missing_count += 1
            logger.warning("[-] 扫描 PDF 缩略图任务异常 id=%s title=%s path=%s: %s",
                           item_id, title, raw_path, exc, exc_info=True)

    print(f"⚡ 已有缓存 (跳过): {skipped_count} 个")
    print(f"⚠️ 路径失效 (跳过): {missing_count} 个")
    print(f"🔁 重复路径 (跳过): {duplicate_count} 个")
    print(f"🚀 待预热生成: {len(valid_tasks)} 个 PDF")

    if not valid_tasks:
        print("✅ 所有有效 PDF 均已完成缓存预热！")
        return

    workers = max_workers or min(16, (os.cpu_count() or 4) * 2)
    print(f"⚙️ 启动 {workers} 个线程并发光栅化处理...")

    t0 = time.perf_counter()
    success_count = 0
    fail_count = 0

    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(render_single_pdf, path, mtime, dpi, quality): title
            for path, mtime, title in valid_tasks
        }
        
        total_tasks = len(future_map)
        completed = 0
        
        for future in as_completed(future_map):
            completed += 1
            try:
                res = future.result()
                if res:
                    success_count += 1
                else:
                    fail_count += 1
            except Exception as exc:
                fail_count += 1
                logger.warning("[-] 预热任务异常 title=%s: %s", future_map[future], exc, exc_info=True)
                
            if completed % 10 == 0 or completed == total_tasks:
                pct = completed / total_tasks * 100
                sys.stdout.write(f"\r progress: [{completed}/{total_tasks}] ({pct:.1f}%) | 成功: {success_count} | 失败: {fail_count}")
                sys.stdout.flush()

    t1 = time.perf_counter()
    print(f"\n\n🎉 预热完成！总耗时: {t1 - t0:.2f} 秒，平均每个 PDF: {(t1 - t0)/total_tasks*1000:.1f}ms")
    print(f"✅ 成功缓存: {success_count} 个，❌ 失败: {fail_count} 个")


if __name__ == "__main__":
    warmup_all_pdf_cache()
