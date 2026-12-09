"""AWS DynamoDB 云端去重与数据同步中心 (sync/dynamodb_sync.py)

本脚本负责本地爬虫数据与 AWS DynamoDB (fuli_resources 表) 之间的增量同步、相对路径去重键维护与本地 Bloom Filter 构建。

包含以下 2 大核心子功能与命令：

1. upload: 本地 SQLite 与云端 DynamoDB 增量比对上传
   - 功能用途:
     * 自动检测目标 DynamoDB 数据表是否存在，若不存在则以 25 RCU / 25 WCU 的预置读写容量 (Provisioned) 自动创建。
     * 全量分页扫描 DynamoDB 云端已有 URL 主键集合，与本地 SQLite 进行差集比对，精准定位云端缺失的增量数据。
     * 采用 DynamoDB batch_write_item (25 条/批次) 执行高效批量写入，内建指数退避重试机制处理 UnprocessedItems，增量同步 URL 及对应磁力链接。

2. sync-keys: 提取规范化相对路径去重键批量同步至 DynamoDB 与 Bloom Filter
   - 功能用途:
     * 跨域名去重支持: 当采集站点更换域名/镜像时，原绝对 URL 会导致去重失效。本功能通过 get_url_dedup_key 将绝对 URL 转换为站点无关的规范化相对路径键 (如 /article/12345.html)。
     * 双端同步更新: 一方面批量写入云端 DynamoDB，另一方面同步构建并持久化本地 Bloom Filter 二进制缓存 (cache/url_bloom.bin)，使爬虫端可在本地享受极速布隆过滤，降低网络开销。
     * 速率与配额保护: 支持 --qps 参数（如 --qps 24），使写入速率平滑限制在 AWS Free Tier (25 WCU) 免费额度内，彻底防止超频触发限流异常；同时亦支持无限制的多线程并发模式 (--workers)。
     * 灵活过滤: 支持 --sources 过滤特定站点来源，支持 --limit 限制同步条数。

用法与命令示例:
  python sync/dynamodb_sync.py                                    # 交互式主菜单
  python sync/dynamodb_sync.py upload                             # 增量比对并上传全部缺失记录
  python sync/dynamodb_sync.py upload --db /path/to/custom.db     # 指定本地数据库进行增量上传
  python sync/dynamodb_sync.py sync-keys                          # 极速并发同步规范化相对路径去重键
  python sync/dynamodb_sync.py sync-keys --qps 24                 # 限制写入速率为 24 QPS (适配免费层 25 WCU)
  python sync/dynamodb_sync.py sync-keys --sources datang jingpin # 仅同步指定来源的去重键
  python sync/dynamodb_sync.py sync-keys --limit 1000             # 限制处理前 1000 条记录（测试用）
"""

import argparse
import os
import sys
import time
import sqlite3
from typing import Set
from concurrent.futures import ThreadPoolExecutor

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config
from utils.logger import get_logger
from utils import setup_console_utf8
from utils.deduplication import DynamoDBDeduplicationService, get_url_dedup_key

logger = get_logger(__name__)

TABLE_NAME = "fuli_resources"
# DynamoDB 全局二级索引的分区键最大 1024 字节。resource_link-index 以
# resource_link 作为索引键，超长磁力链接会让整个 batch_write_item 请求被
# ValidationException 拒绝，导致同批其它记录一起丢失。
MAX_INDEX_KEY_BYTES = 1024


def _link_fits_index(resource_link: str) -> bool:
    return bool(resource_link) and len(resource_link.encode("utf-8")) <= MAX_INDEX_KEY_BYTES


def get_dynamodb_client():
    """获取初始化的 boto3 DynamoDB 客户端"""
    import boto3
    if not config.AWS_ACCESS_KEY_ID or not config.AWS_SECRET_ACCESS_KEY:
        raise ValueError(
            "AWS 密钥未配置！请确保 .env 文件中设置了 AWS_ACCESS_KEY_ID 和 AWS_SECRET_ACCESS_KEY。"
        )
    return boto3.client(
        "dynamodb",
        region_name=config.AWS_REGION,
        aws_access_key_id=config.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=config.AWS_SECRET_ACCESS_KEY,
    )


def ensure_dynamodb_table(client=None, table_name=TABLE_NAME, key_name="url") -> bool:
    """检查并自动创建 DynamoDB 表（若不存在）。

    返回 True 表示表可用；返回 False 表示检查/创建失败（如权限不足），
    调用方应终止后续云端写入，不再静默吞掉建表异常。
    """
    from botocore.exceptions import ClientError
    client = client or get_dynamodb_client()
    try:
        # list_tables 单次最多返回 100 张表，必须翻页判断，否则账号表多时
        # 会把已存在的表误判为不存在并反复尝试创建。
        paginator = client.get_paginator("list_tables")
        existing_tables = {
            name
            for page in paginator.paginate()
            for name in page.get("TableNames", [])
        }
        if table_name in existing_tables:
            return True
        print(f"[*] 表 {table_name} 不存在，正在创建 (25 RCU / 25 WCU)...")
        client.create_table(
            TableName=table_name,
            AttributeDefinitions=[{"AttributeName": key_name, "AttributeType": "S"}],
            KeySchema=[{"AttributeName": key_name, "KeyType": "HASH"}],
            BillingMode="PROVISIONED",
            ProvisionedThroughput={
                "ReadCapacityUnits": 25,
                "WriteCapacityUnits": 25,
            }
        )
        waiter = client.get_waiter("table_exists")
        waiter.wait(TableName=table_name)
        print(f"[+] 表 {table_name} 创建成功！")
        return True
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code", "")
        if error_code == "ResourceInUseException":
            # 并发场景下另一进程正在创建同一张表：视为建表成功，但仍需
            # describe_table 确认表确实存在且可见，确认失败按建表失败处理。
            print(f"[*] 表 {table_name} 正在被其它进程创建，正在确认表状态...")
            try:
                client.describe_table(TableName=table_name)
                print(f"[+] 表 {table_name} 已存在（并发创建场景），继续执行。")
                return True
            except ClientError as confirm_err:
                print(f"[-] 并发创建确认失败: {confirm_err}")
                return False
        # 其它 ClientError（权限不足、网络配额等）：明确报错并返回失败
        print(f"[-] 检查/创建表失败: {e}")
        return False


# ===================================================================
# 1. upload: 全量对比本地与云端，增量上传缺失的 URL 与磁力
# ===================================================================

def get_cloud_keys(client, table_name: str, key_name: str) -> Set[str]:
    """全量扫描 DynamoDB 返回云端所有的 key 集合"""
    cloud_keys = set()
    last_evaluated_key = None
    while True:
        kwargs = {
            "TableName": table_name,
            "ProjectionExpression": "#key",
            "ExpressionAttributeNames": {"#key": key_name},
        }
        if last_evaluated_key:
            kwargs["ExclusiveStartKey"] = last_evaluated_key
        response = client.scan(**kwargs)
        for item in response.get("Items", []):
            key_val = item.get(key_name, {})
            if "S" in key_val and key_val["S"]:
                cloud_keys.add(key_val["S"])
        last_evaluated_key = response.get("LastEvaluatedKey")
        if not last_evaluated_key:
            break
    return cloud_keys


def run_upload(args=None):
    """对比本地 SQLite 和云端 DynamoDB，增量上传缺失的数据"""
    from botocore.exceptions import ClientError
    db_path = getattr(args, "db", None) or config.get_db_path()

    print("=" * 60)
    print("        AWS DynamoDB 增量数据同步（本地 → 云端）")
    print("=" * 60)
    print(f"[*] 本地数据库: {db_path}")
    print(f"[*] DynamoDB 目标表: {TABLE_NAME}")
    print("=" * 60)

    if not os.path.exists(db_path):
        print(f"[-] 错误: 本地数据库文件不存在: {db_path}")
        return

    client = get_dynamodb_client()
    if not ensure_dynamodb_table(client, TABLE_NAME, "url"):
        # 建表失败（权限不足/网络异常等）：云端表不可用，终止上传流程，
        # 不再继续 get_cloud_keys / batch_write_item，避免后续调用全部失败。
        print(f"[-] 错误: DynamoDB 表 {TABLE_NAME} 不可用，终止上传。请检查 AWS 权限与配置后重试。")
        return

    # 读取本地所有记录
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("SELECT url, resource_link FROM resources WHERE url IS NOT NULL AND url != ''")
    local_rows = cur.fetchall()
    local_items = {row[0]: row[1] if row[1] else "" for row in local_rows}
    conn.close()

    local_keys = set(local_items.keys())
    print(f"[+] 本地共有 {len(local_keys)} 条有效 URL 记录")

    if not local_keys:
        print("[+] 本地无数据，无需上传。")
        return

    print("[*] 正在扫描云端 DynamoDB 获取现有 URL 集合...")
    cloud_keys = get_cloud_keys(client, TABLE_NAME, "url")
    print(f"[+] 云端现有 {len(cloud_keys)} 条记录")

    missing_keys = local_keys - cloud_keys
    missing_list = sorted(missing_keys)
    total = len(missing_list)
    print(f"[+] 本地有但云端缺失的记录: {total} 条")

    if total == 0:
        print("[✓] 本地与云端数据完全一致，无需上传！")
        return

    BATCH_SIZE = 25
    inserted = 0
    skipped = 0
    batch = []
    batch_keys = []

    for i, key in enumerate(missing_list, 1):
        item = {"url": {"S": key}}
        magnet = local_items.get(key, "")
        # 超长磁力链接不写入 GSI 键，但仍写入 url 主键，避免整批被拒绝。
        if _link_fits_index(magnet):
            item["resource_link"] = {"S": magnet}
        batch.append({"PutRequest": {"Item": item}})
        batch_keys.append(key)

        if len(batch) == BATCH_SIZE or i == total:
            try:
                response = client.batch_write_item(RequestItems={TABLE_NAME: batch})
                unprocessed = response.get("UnprocessedItems", {}).get(TABLE_NAME, [])
                retry_count = 0
                while unprocessed and retry_count < 3:
                    time.sleep(2 ** retry_count * 0.5)
                    response = client.batch_write_item(RequestItems={TABLE_NAME: unprocessed})
                    unprocessed = response.get("UnprocessedItems", {}).get(TABLE_NAME, [])
                    retry_count += 1

                unprocessed_keys = set()
                if unprocessed:
                    for u_item in unprocessed:
                        ukey = u_item.get("PutRequest", {}).get("Item", {}).get("url", {}).get("S")
                        if ukey:
                            unprocessed_keys.add(ukey)
                    skipped += len(unprocessed_keys)

                success_keys = [k for k in batch_keys if k not in unprocessed_keys]
                inserted += len(success_keys)
                if inserted % 200 == 0 or i == total:
                    print(f"[*] 进度: 已上传 {inserted}/{total} 条" + (f" (跳过/未处理: {skipped} 条)" if skipped else ""))
            except ClientError as e:
                print(f"[-] 写入批次失败: {e}")
                skipped += len(batch)
            except Exception as e:
                print(f"[-] 写入批次异常: {e}")
                skipped += len(batch)

            batch = []
            batch_keys = []

    print(f"\n[✓] 上传完成！成功写入: {inserted} 条，跳过/失败: {skipped} 条")


# ===================================================================
# 2. sync-keys: 提取相对路径键并同步至 DynamoDB 与 Bloom Filter
# ===================================================================

def run_sync_keys(args=None):
    """提取规范化相对路径去重键批量同步写入 DynamoDB 与本地 Bloom Filter"""
    db_path = getattr(args, "db", None) or config.get_db_path()
    batch_size = getattr(args, "batch_size", 25)
    max_workers = getattr(args, "workers", 10)
    limit = getattr(args, "limit", None)
    sources = getattr(args, "sources", None)
    qps = getattr(args, "qps", None)

    if not os.path.exists(db_path):
        logger.error("[-] SQLite 数据库文件不存在: %s", db_path)
        return

    logger.info("[*] 正在连接 SQLite 数据库: %s", db_path)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    where_clauses = ["url IS NOT NULL", "url != ''"]
    params = []
    if sources:
        placeholders = ','.join(['?'] * len(sources))
        where_clauses.append(f"source IN ({placeholders})")
        params.extend(sources)
    where_str = " AND ".join(where_clauses)

    cur.execute(f"SELECT COUNT(*) FROM resources WHERE {where_str}", params)
    total_count = cur.fetchone()[0]
    logger.info("[*] 数据库中共有 %s 条待处理 URL 记录 (指定来源: %s)", total_count, sources or '全部')

    service = DynamoDBDeduplicationService()
    query = f"SELECT source, url, resource_link FROM resources WHERE {where_str}"
    if limit:
        query += f" LIMIT {limit}"
    cur.execute(query, params)

    items_to_put = []
    seen_keys = set()
    start_time = time.time()

    logger.info("[*] 正在生成相对路径规范化键...")
    while True:
        rows = cur.fetchmany(5000)
        if not rows:
            break
        for source, url, resource_link in rows:
            rel_key = get_url_dedup_key(url, source)
            if rel_key and rel_key not in seen_keys:
                seen_keys.add(rel_key)
                items_to_put.append((rel_key, resource_link or ""))

    conn.close()
    logger.info("[+] 提取完成，共生成 %s 个独立的相对路径去重键", len(items_to_put))

    def _write_batch_chunk(chunk):
        pending = list(chunk)
        # 跨重试累计真正写入成功的键：原实现重试成功后直接 return pending，
        # 只把「最后一轮待重试的少量键」当作成功数，导致进度/汇总严重偏小。
        succeeded = []
        max_retries = 5
        for attempt in range(max_retries):
            if not pending:
                break
            request_items = {
                service.table_name: [
                    {
                        "PutRequest": {
                            "Item": {
                                "url": {"S": k},
                                **({"resource_link": {"S": r}} if _link_fits_index(r) else {})
                            }
                        }
                    }
                    for k, r in pending
                ]
            }
            try:
                resp = service.client.batch_write_item(RequestItems=request_items)
                unprocessed = resp.get("UnprocessedItems", {}).get(service.table_name, [])
                if not unprocessed:
                    succeeded.extend(pending)
                    return succeeded

                unprocessed_pairs = [
                    (
                        item.get("PutRequest", {}).get("Item", {}).get("url", {}).get("S", ""),
                        item.get("PutRequest", {}).get("Item", {}).get("resource_link", {}).get("S", ""),
                    )
                    for item in unprocessed
                ]
                unprocessed_pairs = [(k, r) for k, r in unprocessed_pairs if k]
                if not unprocessed_pairs:
                    # UnprocessedItems 结构异常时保守处理：整批留待下一次重试
                    time.sleep(0.5 * (attempt + 1))
                    continue

                unprocessed_keys = {k for k, _ in unprocessed_pairs}
                succeeded.extend([(k, r) for k, r in pending if k not in unprocessed_keys])
                pending = unprocessed_pairs
                time.sleep(0.5 * (attempt + 1))
            except Exception as e:
                if attempt == max_retries - 1:
                    logger.warning("写入 DynamoDB 批次异常: %s", e)
                time.sleep(1.0)
        # 重试耗尽后仍未确认的键视为失败，不再计入成功数
        return succeeded

    chunks = [items_to_put[i:i + batch_size] for i in range(0, len(items_to_put), batch_size)]
    total_batches = len(chunks)
    logger.info("[*] 开始写入 DynamoDB（共 %s 个批次, %s 个键, 并发数 %s, 速率限制 QPS: %s）...", 
                total_batches, len(items_to_put), max_workers, qps or '无限制')

    written_count = 0
    if qps and qps > 0:
        interval = batch_size / qps
        for idx, chunk in enumerate(chunks, 1):
            t_chunk_start = time.time()
            ok_keys = _write_batch_chunk(chunk)
            written_count += len(ok_keys)
            for k, _ in ok_keys:
                service._url_bloom.add(k)
            if ok_keys:
                service._bloom_dirty = True
            if idx % 10 == 0 or idx == total_batches:
                elapsed = time.time() - start_time
                pct = (idx / total_batches) * 100
                speed = written_count / elapsed if elapsed > 0 else 0
                remaining_batches = total_batches - idx
                eta_sec = (remaining_batches * batch_size) / speed if speed > 0 else 0
                msg = f"[{pct:5.1f}%] 批次 {idx}/{total_batches} | 已同步 {written_count}/{len(items_to_put)} 键 | 速度: {speed:5.1f} 键/秒 | 预估剩余: {int(eta_sec)}秒"
                print(f"[进度] {msg}", flush=True)
                if idx % 50 == 0 or idx == total_batches:
                    logger.info(msg)
            t_used = time.time() - t_chunk_start
            if t_used < interval:
                time.sleep(interval - t_used)
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(_write_batch_chunk, c) for c in chunks]
            for idx, fut in enumerate(futures, 1):
                ok_keys = fut.result()
                written_count += len(ok_keys)
                for k, _ in ok_keys:
                    service._url_bloom.add(k)
                if ok_keys:
                    service._bloom_dirty = True
                if idx % 50 == 0 or idx == total_batches:
                    elapsed = time.time() - start_time
                    pct = (idx / total_batches) * 100
                    speed = written_count / elapsed if elapsed > 0 else 0
                    remaining_batches = total_batches - idx
                    eta_sec = (remaining_batches * batch_size) / speed if speed > 0 else 0
                    msg = f"[{pct:5.1f}%] 批次 {idx}/{total_batches} | 已同步 {written_count}/{len(items_to_put)} 键 | 速度: {speed:5.1f} 键/秒 | 预估剩余: {int(eta_sec)}秒"
                    print(f"[进度] {msg}", flush=True)
                    if idx % 200 == 0 or idx == total_batches:
                        logger.info(msg)

    service._save_bloom_filter_sync()
    service.shutdown()

    total_time = time.time() - start_time
    logger.info("[🎉] 同步完成！总耗时: %.1f 秒，成功写入 %s 个规范化相对路径键至 DynamoDB 和 Bloom Filter 缓存！", 
                total_time, written_count)


# ===================================================================
# 3. 交互式菜单与 CLI 入口
# ===================================================================

def interactive_menu():
    """DynamoDB 交互式同步菜单"""
    print(f"\n{'=' * 60}")
    print("             AWS DynamoDB 同步中心")
    print(f"{'=' * 60}")
    print("  1. upload    - 对比本地与云端，增量上传缺失的 URL 与磁力链接")
    print("  2. sync-keys - 批量生成规范化相对路径去重键并同步 (含 Bloom Filter)")
    print()
    print("  0. 退出")
    print("=" * 60)

    try:
        choice = input("请输入序号 [0-2] (直接回车退出): ").strip()
    except (KeyboardInterrupt, EOFError):
        print("\n[*] 操作已取消。")
        return

    if choice == "1":
        run_upload()
    elif choice == "2":
        qps_str = input("请输入限速 QPS (免费 Provisioned 模式请输入 24, 直接回车为极速并发模式): ").strip()
        qps = float(qps_str) if qps_str else None
        ns = argparse.Namespace(
            db=None,
            batch_size=25,
            workers=10,
            limit=None,
            sources=None,
            qps=qps
        )
        run_sync_keys(ns)
    else:
        print("[*] 已退出。")


def main():
    setup_console_utf8()
    parser = argparse.ArgumentParser(description="AWS DynamoDB 数据同步中心 (增量上传 / 相对路径去重键同步)")
    subparsers = parser.add_subparsers(dest="command", help="可用的子命令")

    # upload
    p_up = subparsers.add_parser("upload", help="对比本地 SQLite 与 DynamoDB，增量上传缺失的 URL 与磁力")
    p_up.add_argument("--db", type=str, default=None, help="SQLite 数据库路径")
    p_up.set_defaults(func=run_upload)

    # sync-keys
    p_keys = subparsers.add_parser("sync-keys", help="提取相对路径去重键批量同步到 DynamoDB 与 Bloom Filter")
    p_keys.add_argument("--db", type=str, default=None, help="SQLite 数据库路径")
    p_keys.add_argument("--sources", nargs="+", default=None, help="指定来源过滤 (如 datang jingpin taose)")
    p_keys.add_argument("--workers", type=int, default=10, help="并发写入线程数 (默认 10)")
    p_keys.add_argument("--qps", type=float, default=None, help="写入速率上限 QPS (例: 24)")
    p_keys.add_argument("--limit", type=int, default=None, help="限制同步条数 (测试用)")
    p_keys.set_defaults(func=run_sync_keys)

    args = parser.parse_args()

    if args.command is None:
        interactive_menu()
    else:
        args.func(args)


if __name__ == "__main__":
    main()
