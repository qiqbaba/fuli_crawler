"""Cloudflare R2 对象存储 PDF 同步、断点续传与生命周期管理中心 (sync/r2_sync.py)

本脚本负责 Cloudflare R2 对象存储与本地磁盘之间 PDF 文件的双向流转、并发下载、断点续传、本地副本安全比对及云端空间清理。

包含以下核心功能特性：

1. 多线程并发下载与智能断点续传:
   - 目录并行扫描: 自动按年份前缀 (pdf/2024/、pdf/2025/ 等) 开启多线程并行检索清单，极大加速海量对象列举过程。
   - 智能断点续传: 默认开启 --resume，下载前比对本地文件与云端文件大小，自动跳过已完整下载的文件，节省带宽与时间。
   - 实时进度监控: 独立后台监控线程按采样窗口输出已下载/跳过/失败数、实时传输速率 (文件数/秒 与 MB/s) 及动态预估剩余时间 (ETA)。
   - 自定义并发与路径: 支持通过 --workers 调节下载并发数（默认 30 并发），支持通过 --output 指定本地存储目标路径。

2. 本地副本比对与安全批量删除:
   - 高效批量删除: 采用 S3 delete_objects API（单批次最多 1000 个对象）结合多线程并发批量删除，处理数万文件仅需数秒。
   - 副本安全保护:
     * 自动删除安全文件: 扫描候选删除列表，检测到本地已存在有效副本的文件自动批量删除，安全释放 R2 10GB 免费存储额度。
     * 孤本确认提示: 检测到本地尚无副本的文件时，主动列出清单并请求人工二次确认，防止误删唯一数据。
   - 灵活删除策略: 支持下载完成后联动删除 (--delete)、纯删除模式 (--delete-only)、按指定年份/前缀删除 (--delete-prefix)、模拟运行预览 (--dry-run) 及免确认强制模式 (--delete-force)。

3. 全局共享客户端与连接池:
   - 导出 get_r2_client 工厂函数供全项目复用，支持线程局部长连接缓存，减少频繁 SSL 握手开销。

用法与命令示例:
  python sync/r2_sync.py                              # 交互式菜单（支持下载与删除引导）
  python sync/r2_sync.py --year 2025                  # 仅同步/下载 2025 年份的 PDF 文件
  python sync/r2_sync.py --workers 50                 # 启用 50 个工作线程极速并发下载
  python sync/r2_sync.py --output D:\\pdf_backup       # 指定自定义本地输出存储路径
  python sync/r2_sync.py --no-resume                  # 强制重新下载所有文件（禁用断点续传）
  python sync/r2_sync.py --delete                     # 下载完成后提示是否清理 R2 上的文件
  python sync/r2_sync.py --delete-only                # 仅执行云端文件清理删除操作（不下载）
  python sync/r2_sync.py --delete-only --delete-prefix pdf/2024/ # 仅删除指定年份前缀的文件
  python sync/r2_sync.py --delete-only --dry-run      # 模拟删除预览（不执行物理删除）
  python sync/r2_sync.py --delete-only --delete-force # 跳过确认直接批量删除
"""

import os
import sys
import time
import argparse
import threading
import concurrent.futures

import boto3
from botocore.config import Config
from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from config import R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME, R2_ENDPOINT_URL, PDF_BASE_DIR
from utils import setup_console_utf8


def get_r2_client(max_pool=50):
    """初始化 R2 S3 客户端"""
    if not (R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY and R2_BUCKET_NAME and R2_ENDPOINT_URL):
        print("[-] 错误：R2 环境变量未配置完整，请检查 .env 文件")
        print("    需要设置: R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME, R2_ENDPOINT_URL")
        sys.exit(1)

    return boto3.client(
        "s3",
        endpoint_url=R2_ENDPOINT_URL,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(
            s3={"addressing_style": "path"},
            max_pool_connections=max_pool,
            retries={"max_attempts": 3, "mode": "standard"},
        ),
    )


_thread_local = threading.local()


def _get_thread_client():
    """每个工作线程独立复用 R2 客户端和长连接池"""
    if not hasattr(_thread_local, "client"):
        _thread_local.client = get_r2_client(max_pool=50)
    return _thread_local.client


def _list_single_prefix(client, prefix, max_keys=None):
    """单前缀检索所有 PDF 文件"""
    if client is None:
        client = _get_thread_client()
    pdfs = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix=prefix):
        if "Contents" not in page:
            continue
        for obj in page["Contents"]:
            key = obj["Key"]
            if not key.lower().endswith(".pdf"):
                continue
            pdfs.append({
                "key": key,
                "size": obj.get("Size", 0),
                "last_modified": obj.get("LastModified", ""),
                "etag": obj.get("ETag", ""),  # M15：同 size 换内容校验用
            })
            if max_keys and len(pdfs) >= max_keys:
                return pdfs[:max_keys]
    return pdfs


def _strip_pdf_prefix(key: str) -> str:
    """去除 key 前缀中的 pdf/"""
    if key.startswith("pdf/"):
        return key[len("pdf/"):]
    return key


def _safe_join(base_dir: str, relative_path: str):
    """把对象相对路径安全地拼接到本地目录，拒绝 .. 越界"""
    base = os.path.abspath(base_dir)
    target = os.path.abspath(os.path.join(base, relative_path))
    try:
        if os.path.commonpath([base, target]) != base:
            return None
    except ValueError:
        return None
    return target


def list_all_pdfs(client, prefix="pdf/", max_keys=None):
    """列出 R2 中的所有 PDF 文件（支持按年份/子目录并行并发检索）"""
    root_pdfs = []
    common_prefixes = []
    listing_incomplete = False  # M16：列举异常时禁止走部分前缀的并行分支
    try:
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix=prefix, Delimiter="/"):
            common_prefixes.extend(cp["Prefix"] for cp in page.get("CommonPrefixes", []))
            for obj in page.get("Contents", []):
                key = obj["Key"]
                if key.lower().endswith(".pdf"):
                    root_pdfs.append({
                        "key": key,
                        "size": obj.get("Size", 0),
                        "last_modified": obj.get("LastModified", ""),
                        # M15：保留 ETag 供「同 size 换内容」校验；R2 单部件上传
                        # 的 ETag 即内容 MD5，可用于判定云端对象是否被更新。
                        "etag": obj.get("ETag", ""),
                    })
    except Exception as e:
        # M16 修复：异常页之后的前缀可能根本没进入 common_prefixes，部分列举
        # 结果不能代表完整目录树。标记 listing_incomplete 后回退到无 Delimiter
        # 的全量递归列举（完整但较慢），避免漏对象；保留异常日志供排查。
        listing_incomplete = True
        print(f"  [!] 根目录列举异常（仅获取 {len(root_pdfs)} 个结果，回退全量递归列举）: {e}")

    if len(common_prefixes) > 1 and not listing_incomplete and not max_keys:
        print(f"  [*] 检测到 {len(common_prefixes)} 个目录前缀，开启多线程并行检索清单...")
        all_pdfs = list(root_pdfs)
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(common_prefixes))) as executor:
            future_to_prefix = {
                executor.submit(_list_single_prefix, None, p): p
                for p in common_prefixes
            }
            for future in concurrent.futures.as_completed(future_to_prefix):
                sub_p = future_to_prefix[future]
                try:
                    res = future.result()
                    if res:
                        all_pdfs.extend(res)
                    print(f"  [进度] 前缀 '{sub_p}' 检索完成，找到 {len(res) if res else 0} 个 PDF")
                except Exception as e:
                    # 任一子前缀失败都意味着 all_pdfs 不是完整清单。原实现仅打印
                    # 日志后继续，下载流程会把部分清单当全量，删除流程更可能漏判本地副本。
                    listing_incomplete = True
                    print(f"  [-] 前缀 '{sub_p}' 检索失败: {e}")
        if listing_incomplete:
            raise RuntimeError("R2 子前缀列举失败，清单不完整；已终止，未执行下载/删除。")
        return all_pdfs
    else:
        res = _list_single_prefix(client, prefix=prefix, max_keys=max_keys)
        return res if res is not None else []


def format_size(size_bytes):
    """按二进制单位格式化文件体积 (B / KiB / MiB / GiB / TiB)"""
    for unit, factor in (("TiB", 1024 ** 4), ("GiB", 1024 ** 3),
                         ("MiB", 1024 ** 2), ("KiB", 1024)):
        if size_bytes >= factor:
            return f"{size_bytes / factor:.1f} {unit}"
    return f"{int(size_bytes)} B"


def format_rate(bytes_per_sec):
    """按 SI 十进制单位格式化传输速率 (B/s / kB/s / MB/s / GB/s)"""
    for unit, factor in (("GB/s", 1e9), ("MB/s", 1e6), ("kB/s", 1e3)):
        if bytes_per_sec >= factor:
            return f"{bytes_per_sec / factor:.1f} {unit}"
    return f"{bytes_per_sec:.0f} B/s"


def format_eta(seconds):
    """格式化剩余时间"""
    if seconds <= 0 or seconds > 86400 * 30:
        return "计算中..."
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}小时{minutes}分{secs}秒"
    elif minutes > 0:
        return f"{minutes}分{secs}秒"
    else:
        return f"{secs}秒"


def format_duration(seconds):
    """格式化总耗时"""
    if seconds < 0:
        return "0.0秒"
    if seconds < 60:
        return f"{seconds:.2f}秒" if seconds < 10 else f"{seconds:.1f}秒"
    seconds_int = int(seconds)
    hours, remainder = divmod(seconds_int, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours}小时{minutes}分{secs}秒"
    else:
        return f"{minutes}分{secs}秒"


_counter_lock = threading.Lock()
_counter = {"success": 0, "skipped": 0, "failed": 0, "total_bytes": 0, "done": 0}

_REPORT_INTERVAL = 5.0   # 进度采样窗口 (秒)
_RATE_SMOOTHING = 0.5    # 实时速率 EMA 权重，越大越贴近最新窗口


def _download_one(pdf, output_dir, resume):
    """下载单个文件"""
    key = pdf["key"]
    relative_path = _strip_pdf_prefix(key)
    local_path = _safe_join(output_dir, relative_path)
    if local_path is None:
        with _counter_lock:
            _counter["failed"] += 1
            _counter["done"] += 1
        return "fail", f"{relative_path} (非法对象路径)", 0
    local_dir = os.path.dirname(local_path)

    if resume and os.path.exists(local_path):
        try:
            local_size = os.path.getsize(local_path)
        except OSError:
            local_size = None
        # M7 修复：断点续传跳过条件除大小相等外，还必须通过 PDF magic
        # 头校验（复用 _looks_like_pdf）。大小相等只能排除截断，无法排除
        # 损坏/非 PDF 的同名文件；校验失败则走正常重新下载覆盖流程。
        # M15 修复：若本地有 ETag 伴随文件且云端 ETag 已知，还必须一致，
        # 否则「同 size 换内容」的云端对象会被永久当作完整副本跳过。
        remote_etag = pdf.get("etag", "")
        local_etag = _read_local_etag(local_path)
        # 云端 ETag 已知但本地无伴随文件时保守视为未验证：同 size 的历史副本
        # 可能是换内容后的旧版本，必须重新下载并刷新伴随文件，不能直接跳过。
        etag_ok = (not remote_etag) or (bool(local_etag) and remote_etag == local_etag)
        if (local_size is not None and local_size == pdf["size"]
                and _looks_like_pdf(local_path) and etag_ok):
            with _counter_lock:
                _counter["skipped"] += 1
                _counter["done"] += 1
            return "skipped", relative_path, 0

    try:
        os.makedirs(local_dir, exist_ok=True)
    except OSError as e:
        # M7 修复：建目录失败（权限/磁盘异常）不再抛出打断线程池，按
        # 单文件失败计入统计，与其它失败路径口径一致。
        with _counter_lock:
            _counter["failed"] += 1
            _counter["done"] += 1
        return "fail", f"{relative_path} (创建目录失败: {e})", 0
    client = _get_thread_client()
    try:
        client.download_file(R2_BUCKET_NAME, key, local_path)
        # H2 修复：下载成功侧统一做 PDF 内容校验，与续传跳过（:246）和删除
        # 判定（:573）口径一致。云端若为错误页/HTML 存成 .pdf key，旧实现会
        # 计入 success 但续传每轮重下、删除时又被判无有效副本，闭环失效。
        if not _looks_like_pdf(local_path):
            try:
                os.remove(local_path)
            except OSError:
                pass
            with _counter_lock:
                _counter["failed"] += 1
                _counter["done"] += 1
            return "fail", f"{relative_path} (云端对象非有效 PDF，已丢弃)", 0
        # M15：记录云端 ETag，供后续续传判定「同 size 换内容」
        _write_local_etag(local_path, pdf.get("etag", ""))
        # 以实际落盘字节数统计吞吐，避免云端元数据与实际写入不一致
        try:
            written = os.path.getsize(local_path)
        except OSError:
            written = pdf["size"]
        with _counter_lock:
            _counter["success"] += 1
            _counter["total_bytes"] += written
            _counter["done"] += 1
        return "ok", relative_path, written
    except Exception as e:
        with _counter_lock:
            _counter["failed"] += 1
            _counter["done"] += 1
        return "fail", f"{relative_path} ({e})", 0


def _progress_reporter(total, stop_event, start_time):
    """后台进度报告: 按采样窗口增量计算实时速率，速度口径统一为成功下载的文件"""
    last_time = start_time
    last_done = 0
    last_success = 0
    last_bytes = 0
    rate_files = 0.0       # 实时下载速率 (成功文件数/秒)
    rate_bytes = 0.0       # 实时有效吞吐 (字节/秒)
    rate_processed = 0.0   # 实时处理速率 (含跳过/失败，仅用于 ETA)
    has_rate = False

    while not stop_event.is_set():
        if stop_event.wait(_REPORT_INTERVAL):
            break

        now = time.time()
        dt = now - last_time
        with _counter_lock:
            done = _counter["done"]
            s = _counter["success"]
            sk = _counter["skipped"]
            f = _counter["failed"]
            tb = _counter["total_bytes"]

        delta_done = max(done - last_done, 0)
        delta_success = max(s - last_success, 0)
        delta_bytes = max(tb - last_bytes, 0)
        last_time, last_done, last_success, last_bytes = now, done, s, tb

        # 只用本窗口新增量，不再用全程累计平均；EMA 平滑抑制单窗口抖动，
        # 无新增完成时按 0 参与平滑，使停滞也能如实反映为速率衰减
        if dt > 0 and (delta_done > 0 or has_rate):
            inst_files = delta_success / dt
            inst_bytes = delta_bytes / dt
            inst_processed = delta_done / dt
            if not has_rate:
                rate_files, rate_bytes, rate_processed = inst_files, inst_bytes, inst_processed
                has_rate = True
            else:
                a = _RATE_SMOOTHING
                rate_files = a * inst_files + (1 - a) * rate_files
                rate_bytes = a * inst_bytes + (1 - a) * rate_bytes
                rate_processed = a * inst_processed + (1 - a) * rate_processed

        if done >= total:
            break

        pct = done / total * 100
        if has_rate:
            speed_str = f"{rate_files:.1f} 个/秒 ({format_rate(rate_bytes)})"
            # 剩余文件中可能包含会被快速跳过/失败的对象，故 ETA 用实际处理速率
            eta_secs = (total - done) / rate_processed if rate_processed > 0 else 0
            eta_str = format_eta(eta_secs)
        else:
            speed_str = "计算中..."
            eta_str = "计算中..."

        print(f"  [{done}/{total}] ✅ {s} | ⏭ {sk} | ❌ {f} ({pct:.0f}%) | 速度: {speed_str} | 预计剩余: {eta_str}")

    with _counter_lock:
        s = _counter["success"]
        sk = _counter["skipped"]
        f = _counter["failed"]
    print(f"  [{total}/{total}] ✅ {s} | ⏭ {sk} | ❌ {f} (100%)")


def download_all_pdfs(output_dir, pdfs, resume=True, workers=30):
    """并发下载所有 PDF 到本地目录"""
    total = len(pdfs)
    if total == 0:
        print("[*] 没有找到 PDF 文件")
        return

    print(f"\n[*] 共找到 {total} 个 PDF 文件，开始下载到: {output_dir}")
    print(f"[*] 并发数: {workers} | 断点续传: {'启用' if resume else '禁用'}\n")

    global _counter
    _counter = {"success": 0, "skipped": 0, "failed": 0, "total_bytes": 0, "done": 0}

    start_time = time.time()
    stop_event = threading.Event()
    reporter = threading.Thread(target=_progress_reporter, args=(total, stop_event, start_time), daemon=True)
    reporter.start()

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(_download_one, pdf, output_dir, resume) for pdf in pdfs]
        for fut in concurrent.futures.as_completed(futures):
            try:
                fut.result()
            except Exception as e:
                print(f"  [-] 下载任务异常: {e}")

    stop_event.set()
    reporter.join(timeout=1)

    with _counter_lock:
        s = _counter["success"]
        sk = _counter["skipped"]
        f = _counter["failed"]
        tb = _counter["total_bytes"]

    elapsed = time.time() - start_time
    print(f"\n{'=' * 50}")
    print("下载完成！")
    print(f"  成功: {s}")
    print(f"  跳过: {sk}")
    print(f"  失败: {f}")
    print(f"  总大小: {format_size(tb)}")
    print(f"  耗时: {format_duration(elapsed)}")
    print(f"  保存路径: {output_dir}")
    print(f"{'=' * 50}")


def list_all_objects(client, prefix=""):
    """列出 R2 桶中所有对象"""
    root_objects = []
    common_prefixes = []
    listing_incomplete = False  # M16：列举异常时禁止走部分前缀的并行分支
    try:
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix=prefix, Delimiter="/"):
            common_prefixes.extend(cp["Prefix"] for cp in page.get("CommonPrefixes", []))
            for obj in page.get("Contents", []):
                root_objects.append({
                    "key": obj["Key"],
                    "size": obj.get("Size", 0),
                    "last_modified": obj.get("LastModified", ""),
                    "etag": obj.get("ETag", ""),  # M15：同 size 换内容校验用
                })
    except Exception as e:
        # M16 修复：异常页之后的前缀可能未进入 common_prefixes，部分列举会漏对象。
        # 标记 listing_incomplete 后回退到无 Delimiter 的全量列举（完整但较慢）。
        listing_incomplete = True
        print(f"  [!] 根目录对象列举异常（仅获取 {len(root_objects)} 个结果，回退全量列举）: {e}")

    if len(common_prefixes) > 1 and not listing_incomplete:
        all_objects = list(root_objects)
        def _fetch_objs(p):
            objs = []
            c = _get_thread_client()
            paginator = c.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix=p):
                if "Contents" not in page:
                    continue
                for obj in page["Contents"]:
                    objs.append({
                        "key": obj["Key"],
                        "size": obj.get("Size", 0),
                        "last_modified": obj.get("LastModified", ""),
                        "etag": obj.get("ETag", ""),  # M15：同 size 换内容校验用
                    })
            return objs

        with concurrent.futures.ThreadPoolExecutor(max_workers=min(10, len(common_prefixes))) as executor:
            futures = [executor.submit(_fetch_objs, p) for p in common_prefixes]
            for future in concurrent.futures.as_completed(futures):
                try:
                    all_objects.extend(future.result())
                except Exception as e:
                    # 同上：不完整的对象清单绝不能进入批量删除流程。
                    listing_incomplete = True
                    print(f"  [-] 目录列举失败: {e}")
        if listing_incomplete:
            raise RuntimeError("R2 目录对象列举失败，清单不完整；已终止，未执行下载/删除。")
        return all_objects
    else:
        objects = []
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=R2_BUCKET_NAME, Prefix=prefix):
            if "Contents" not in page:
                continue
            for obj in page["Contents"]:
                objects.append({
                    "key": obj["Key"],
                    "size": obj.get("Size", 0),
                    "last_modified": obj.get("LastModified", ""),
                    "etag": obj.get("ETag", ""),  # M15：同 size 换内容校验用
                })
        return objects


def _delete_batch(batch):
    """单批次删除（最多 1000 个文件）"""
    delete_keys = [{"Key": obj["key"]} for obj in batch]
    client = _get_thread_client()
    try:
        resp = client.delete_objects(
            Bucket=R2_BUCKET_NAME,
            Delete={"Objects": delete_keys, "Quiet": True}
        )
        errors = resp.get("Errors", [])
        ok_count = len(batch) - len(errors)
        fail_count = len(errors)
        return ok_count, fail_count
    except Exception as e:
        print(f"  [-] 批次删除异常: {e}")
        return 0, len(batch)


def delete_all_objects(client, objects, dry_run=False, max_workers=10):
    """多线程并发批量删除所有对象"""
    total = len(objects)
    if total == 0:
        print("[*] 没有找到需要删除的文件")
        return 0, 0

    if dry_run:
        print(f"\n[*] 模拟运行模式，以下文件将被删除（共 {total} 个）：")
        # 前缀下可能有十万级对象，逐行输出会把父进程日志缓冲区里的统计结论全部冲掉
        for obj in objects[:200]:
            print(f"  {obj['key']}  ({format_size(obj['size'])})")
        if total > 200:
            print(f"  ... 其余 {total - 200} 个文件已省略")
        return 0, 0

    batch_size = 1000
    batches = [objects[i:i + batch_size] for i in range(0, total, batch_size)]

    deleted = 0
    failed = 0
    done_count = 0
    last_reported = 0
    report_interval = 5000
    start_time = time.time()
    last_report_time = start_time
    last_report_count = 0

    workers = min(max_workers, max(1, len(batches)))
    print(f"[*] 开始多线程批量删除 ({len(batches)} 个批次, 并发线程数: {workers})...")

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_batch = {executor.submit(_delete_batch, batch): len(batch) for batch in batches}
        for future in concurrent.futures.as_completed(future_to_batch):
            b_len = future_to_batch[future]
            try:
                ok, fail = future.result()
                deleted += ok
                failed += fail
            except Exception as exc:
                failed += b_len
                print(f"  [-] 批次删除任务异常: {exc}")

            done_count += b_len
            if (done_count // report_interval > last_reported // report_interval) or (done_count == total):
                pct = done_count / total * 100
                now = time.time()
                window = now - last_report_time
                # 仅统计距上次上报这段窗口内的删除量，避免全程平均掩盖实时速率
                rate = (done_count - last_report_count) / window if window > 0 else 0
                last_report_time, last_report_count = now, done_count
                remaining = total - done_count
                eta = remaining / rate if rate > 0 else 0
                eta_str = format_eta(eta) if (remaining > 0 and eta > 0) else "0秒"
                print(f"  [{done_count}/{total}] 🗑️ 已删 {deleted} | ❌ 失败 {failed} "
                      f"({pct:.0f}%) | 速度: {rate:.0f} 个/秒 | 预计剩余: {eta_str}")
                last_reported = done_count

    return deleted, failed


def _looks_like_pdf(path: str) -> bool:
    """粗校验本地文件确实是 PDF（至少包含 PDF magic header）。

    大小相等只能排除截断文件，无法排除同名不同内容或伪装文件；在自动
    删除云端唯一副本前增加文件头校验，降低误删风险。
    """
    try:
        with open(path, "rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def _etag_sidecar(local_path: str) -> str:
    """本地 PDF 的云端 ETag 伴随文件路径（隐藏子目录，不混入 PDF 文件目录）"""
    return os.path.join(
        os.path.dirname(local_path), ".r2etag",
        os.path.basename(local_path) + ".json",
    )


def _read_local_etag(local_path: str) -> str:
    """读取下载时记录的云端 ETag；历史文件无伴随文件返回空串"""
    try:
        with open(_etag_sidecar(local_path), "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _write_local_etag(local_path: str, etag: str) -> None:
    """下载成功后原子写入 ETag 伴随文件"""
    if not etag:
        return
    sidecar = _etag_sidecar(local_path)
    # 伴随文件改存到隐藏子目录，写入前必须确保该目录存在。
    try:
        os.makedirs(os.path.dirname(sidecar), exist_ok=True)
    except OSError as e:
        print(f"  [!] 创建 ETag 伴随目录失败: {e}")
        return
    tmp = f"{sidecar}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(etag)
        os.replace(tmp, sidecar)
    except OSError:
        pass
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def classify_delete_candidates(delete_candidates, output_dir, extra_search_dirs=None):
    """按本地是否存在有效副本，把待删除对象拆分为 (local_have, local_missing)。

    CLI 删除流程与 Web 预检交互共用同一份比对逻辑，避免两处判定不一致。
    """
    local_have = []
    local_missing = []
    search_dirs = [output_dir]
    if extra_search_dirs:
        search_dirs.extend(extra_search_dirs)

    for obj in delete_candidates:
        relative_path = _strip_pdf_prefix(obj["key"])
        expected_size = obj.get("size")
        found_local = False
        for sd in search_dirs:
            local_path = _safe_join(sd, relative_path)
            if not local_path or not os.path.exists(local_path):
                continue
            try:
                local_size = os.path.getsize(local_path)
            except OSError:
                continue
            # 只有本地文件大小与云端对象完全一致、且文件头确为 PDF 才算
            # 有效副本；下载中断留下的残缺文件或同名非 PDF 文件不能作为
            # 从 R2 删除唯一完整副本的依据。云端对象缺少 Size 时同样保守
            # 归入 local_missing。
            # M15：若双方 ETag 均已知则必须一致，避免本地旧副本（同 size
            # 换内容）导致云端新对象被误判为「已有副本」而删除。
            remote_etag = obj.get("etag", "")
            local_etag = _read_local_etag(local_path)
            # 无 ETag 伴随文件的本地副本无法证明与云端同版本；即使 size 相同
            # 也保守归 local_missing，绝不据此删除云端唯一新内容。
            etag_ok = (not remote_etag) or (bool(local_etag) and remote_etag == local_etag)
            if (
                expected_size is not None
                and local_size == expected_size
                and _looks_like_pdf(local_path)
                and etag_ok
            ):
                found_local = True
                break
        if found_local:
            local_have.append(obj)
        else:
            local_missing.append(obj)

    return local_have, local_missing


def run_delete_flow(client, output_dir, delete_candidates, del_prefix, args,
                    show_details=True, extra_search_dirs=None, missing_decision=None):
    """执行删除流程。

    missing_decision: 预留的显式决策参数 (True=删除本地无副本文件 / False=跳过)。
    当前调用方均未传入；非 None 时按该决策执行，完全跳过终端 input()。
    """
    flow_start_time = time.time()
    total_size = sum(obj["size"] for obj in delete_candidates)

    print(f"\n{'=' * 50}")
    print(f"找到 {len(delete_candidates)} 个文件")
    print(f"总大小: {format_size(total_size)}")
    print(f"{'=' * 50}")

    # M17 修复：提前做本地副本分类，使 dry-run 预览口径与实际执行一致。
    # 原实现 dry-run 直接返回「将删除全部 N 个」，但实际执行只自动删 local_have，
    # local_missing 默认跳过，用户据预览数决策会产生系统性偏差。
    local_have, local_missing = classify_delete_candidates(delete_candidates, output_dir, extra_search_dirs)

    if args.dry_run:
        print(f"\n[*] 模拟运行：前缀 '{del_prefix}' 共 {len(delete_candidates)} 个文件")
        print(f"    本地已有副本、将自动删除 : {len(local_have)} 个")
        print(f"    本地无副本、默认跳过     : {len(local_missing)} 个"
              + ("（除非显式 --delete-force）" if not args.delete_force else "（--delete-force 已开启，将一并删除）"))
        delete_all_objects(client, local_have, dry_run=True)
        if args.delete_force and local_missing:
            delete_all_objects(client, local_missing, dry_run=True)
        print(f"\n[*] 模拟运行完成，未执行任何实际删除。")
        return


    if local_have:
        print(f"\n[*] 检测到 {len(local_have)} 个文件在本地已有副本，自动从 R2 删除...")
        deleted_ok, deleted_fail = delete_all_objects(client, local_have)
        if deleted_ok > 0:
            print(f"  ✅ 已自动删除 {deleted_ok} 个本地已有副本的文件")
        if deleted_fail > 0:
            print(f"  ❌ {deleted_fail} 个文件删除失败")
    else:
        print("\n[*] 未检测到本地已有副本的文件")
        deleted_ok = 0
        deleted_fail = 0

    if local_missing:
        missing_size = sum(obj["size"] for obj in local_missing)
        print(f"\n{'=' * 50}")
        print(f"以下 {len(local_missing)} 个文件在本地没有副本（总计 {format_size(missing_size)}）：")
        if show_details:
            for obj in local_missing:
                local_part = _strip_pdf_prefix(obj["key"])
                print(f"  📄 {local_part}  ({format_size(obj['size'])})")
        else:
            print("  (文件列表已隐藏)")
        print(f"{'=' * 50}")

        should_delete_missing = False
        if missing_decision is not None:
            # 预留的显式参数（当前全库暂无调用方传入），一旦显式传入即按其决策执行，
            # 绝不阻塞等待终端输入；未传入时才走下方 --delete-force / TTY 交互分支
            should_delete_missing = bool(missing_decision)
            action = "删除" if should_delete_missing else "跳过"
            print(f"\n[*] 已按显式交互决策{action} {len(local_missing)} 个本地无副本的文件")
        elif args.delete_force:
            should_delete_missing = True
        elif not sys.stdin.isatty():
            # M18：非 TTY 环境（CI / Web worker）明确默认「跳过孤本」，
            # 不再依赖 worker 对 input() 的全局猴子补丁这一脆弱巧合。
            print("\n[*] 非交互环境，默认跳过本地无副本的文件（如需删除请显式 --delete-force）")
        else:
            try:
                answer = input(f"\n❓ 本地没有上述 {len(local_missing)} 个文件的副本，是否仍从 R2 删除？(y/N): ").strip().lower()
                if answer in ("y", "yes"):
                    should_delete_missing = True
            except (EOFError, KeyboardInterrupt):
                print("\n[*] 输入不可用，默认跳过本地无副本的文件")

        if should_delete_missing:
            print(f"\n[*] 开始从 R2 删除 {len(local_missing)} 个本地无副本的文件...")
            deleted_missing_ok, deleted_missing_fail = delete_all_objects(client, local_missing)
            deleted_ok += deleted_missing_ok
            deleted_fail += deleted_missing_fail
        else:
            print(f"[*] 已跳过 {len(local_missing)} 个本地无副本的文件")
    else:
        print("[*] 所有文件在本地均有副本，无需额外确认")

    flow_elapsed = time.time() - flow_start_time
    print(f"\n{'=' * 50}")
    print("删除操作完成！")
    print(f"  成功: {deleted_ok}")
    print(f"  失败: {deleted_fail}")
    if deleted_fail > 0:
        print(f"  ⚠️  有 {deleted_fail} 个文件删除失败，请重试")
    print(f"  耗时: {format_duration(flow_elapsed)}")
    print(f"{'=' * 50}")


def _confirm_listing(prefix, args):
    if args.delete_force:
        return True
    try:
        hint = f"前缀 '{prefix}' 下文件数量可能很大"
        answer = input(f"\n❓ {hint}，是否显示文件详细列表？(Y/n): ").strip().lower()
        return answer not in ("n", "no")
    except (EOFError, KeyboardInterrupt):
        return False


def _list_or_abort(list_fn, **kwargs):
    """列举清单不完整时以非零状态终止，绝不把部分清单当完整清单使用。"""
    try:
        return list_fn(**kwargs)
    except RuntimeError as e:
        print(f"[-] {e}")
        sys.exit(1)


def main():
    setup_console_utf8()
    script_start_time = time.time()
    parser = argparse.ArgumentParser(description="Cloudflare R2 对象存储数据同步与管理工具")
    parser.add_argument("--output", "-o", default=None,
                        help="本地输出目录 (默认: config.PDF_BASE_DIR，Windows 下为 E:\\hide\\fuli_pdf)")
    parser.add_argument("--year", "-y", default=None,
                        help="只操作指定年份 (如 2025)")
    parser.add_argument("--max", "-m", type=int, default=None,
                        help="最多处理的文件数")
    parser.add_argument("--resume", "-r", action="store_true", default=True,
                        help="启用断点续传（默认已自动启用）")
    parser.add_argument("--no-resume", action="store_true",
                        help="禁用断点续传（强制重新下载所有文件）")
    parser.add_argument("--workers", "-w", type=int, default=30,
                        help="并发下载数 (默认 30)")
    parser.add_argument("--delete", "-d", action="store_true",
                        help="下载完成后询问是否从 R2 删除已下载的文件")
    parser.add_argument("--delete-force", "-df", action="store_true",
                        help="删除时跳过确认提示直接删除")
    parser.add_argument("--dry-run", "-n", action="store_true",
                        help="只列出要删除的文件，不实际删除")
    parser.add_argument("--delete-prefix", default=None,
                        help="删除时仅删除指定前缀的文件（如 pdf/2025/）")
    parser.add_argument("--delete-only", action="store_true",
                        help="仅执行删除操作，不下载")
    args = parser.parse_args()

    pdf_dir = PDF_BASE_DIR
    output_dir = args.output if args.output else pdf_dir

    # S2 修复：只有「交互式 TTY 且未显式指定任何业务参数」时才弹菜单。
    # 原实现在任何非 delete 参数组合下都强制 input()，CI/计划任务等无 TTY
    # 环境抛 EOFError 后直接 return，零操作却以退出码 0「静默成功」。
    _explicit_action_args = any([
        getattr(args, 'year', None), getattr(args, 'max', None),
        getattr(args, 'output', None),
        getattr(args, 'no_resume', False), getattr(args, 'dry_run', False),
    ])
    if (not args.delete_only and not args.delete
            and sys.stdin.isatty() and not _explicit_action_args):
        try:
            print(f"\n{'=' * 50}")
            print("请选择操作：")
            print("  1. 下载 PDF（默认）")
            print("  2. 删除 R2 文件")
            print(f"{'=' * 50}")
            choice = input("请输入选项 (1/2)，回车默认下载: ").strip()
            if choice == "2":
                args.delete_only = True
        except (EOFError, KeyboardInterrupt):
            # 非交互输入不可用时不取消任务，按「回车默认下载」继续
            print("\n[*] 无法读取交互输入，按默认「下载 PDF」继续。")

    print("[*] 初始化 R2 客户端...")
    client = get_r2_client()

    prefix = "pdf/"
    if args.year:
        prefix = f"pdf/{args.year}/"
        print(f"[*] 仅操作 {args.year} 年的文件")

    if args.delete_only:
        del_prefix = args.delete_prefix if args.delete_prefix else prefix
        print(f"[*] 仅删除模式，前缀: {del_prefix}")
        show_details = _confirm_listing(del_prefix, args)
        print("[*] 正在列出 R2 中的文件...")
        delete_candidates = _list_or_abort(list_all_objects, client=client, prefix=del_prefix)
        print(f"[*] 找到 {len(delete_candidates)} 个文件")
        run_delete_flow(client, output_dir, delete_candidates, del_prefix, args,
                        show_details=show_details, extra_search_dirs=[pdf_dir])
        total_elapsed = time.time() - script_start_time
        print(f"\n✨ 脚本运行结束，总计耗时: {format_duration(total_elapsed)}\n")
        return

    show_details = _confirm_listing(prefix, args)
    print(f"[*] 正在列出 R2 中的 PDF 文件 (前缀: {prefix})...")
    pdfs = _list_or_abort(list_all_pdfs, client=client, prefix=prefix, max_keys=args.max)
    print(f"[*] 找到 {len(pdfs)} 个 PDF 文件")

    resume = not args.no_resume
    download_all_pdfs(output_dir, pdfs, resume=resume, workers=args.workers)

    if args.delete and len(pdfs) > 0:
        del_prefix = args.delete_prefix if args.delete_prefix else prefix
        if args.delete_prefix:
            print(f"[*] 正在列出前缀 '{del_prefix}' 下的所有文件...")
            delete_candidates = _list_or_abort(list_all_objects, client=client, prefix=del_prefix)
        else:
            delete_candidates = pdfs

        run_delete_flow(client, output_dir, delete_candidates, del_prefix, args,
                        show_details=show_details, extra_search_dirs=[pdf_dir])

    total_elapsed = time.time() - script_start_time
    print(f"\n✨ 脚本运行结束，总计耗时: {format_duration(total_elapsed)}\n")


if __name__ == "__main__":
    main()
