"""AWS DynamoDB 云端去重与数据同步中心 (sync/dynamodb_sync.py)

本脚本负责本地爬虫数据与 AWS DynamoDB (fuli_resources 表) 之间的增量同步、相对路径去重键维护与本地 Bloom Filter 构建。

包含以下 2 大核心子功能与命令：

1. upload: 本地 SQLite 与云端 DynamoDB 增量比对上传
   - 功能用途:
     * 自动检测目标 DynamoDB 数据表是否存在；建表与 sync-keys 共用唯一实现，
       统一为按量计费 (PAY_PER_REQUEST) 并同时创建 resource_link GSI，已有旧表也会就地校准。
      * 全量分页扫描 DynamoDB 云端已有主键与磁力，采用 get_url_dedup_keys 的「绝对 URL + 带 source 相对键 + 通用相对键」全部候选键比对，
        历史绝对 URL 记录可直接命中；云端已有磁力为空时补齐本地磁力，非空时不覆盖，避免磁力来回翻转。
     * 采用 DynamoDB batch_write_item (25 条/批次) 执行高效批量写入，内建指数退避重试机制处理 UnprocessedItems，失败数汇总并以非零退出码结束。

2. sync-keys: 提取规范化相对路径去重键批量同步至 DynamoDB 与 Bloom Filter
   - 功能用途:
      * 跨域名去重支持: 当采集站点更换域名/镜像时，原绝对 URL 会导致去重失效。本功能通过 get_url_dedup_keys 将绝对 URL 展开为全部候选键 (绝对 URL / 带 source 相对键 / 站点无关相对键)。
     * 双端同步更新: 一方面批量写入云端 DynamoDB，另一方面同步构建并持久化本地 Bloom Filter 缓存 (cache/bloom_filter.json)，使爬虫端可在本地享受极速布隆过滤，降低网络开销。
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
import threading
from typing import Set
from concurrent.futures import ThreadPoolExecutor

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config
from utils.logger import get_logger
from utils import setup_console_utf8
from utils.deduplication import DynamoDBDeduplicationService, get_url_dedup_keys

logger = get_logger(__name__)

TABLE_NAME = "fuli_resources"
# DynamoDB 分区键（含 GSI 分区键）最大 2048 字节，排序键才是 1024 字节。
# resource_link-index 以 resource_link 作为 GSI 分区键（KeyType=HASH），
# 因此上限是 2048 字节；误用 1024 会让 1025~2048 字节的磁力链接跳过 GSI
# 写入，造成磁力去重漏检。超长磁力链接会让整个 batch_write_item 请求被
# ValidationException 拒绝，导致同批其它记录一起丢失。
MAX_INDEX_KEY_BYTES = 2048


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


def _ensure_table_contract(client, table_name: str, key_name: str) -> bool:
    """校准已存在表的契约：统一 PAY_PER_REQUEST 计费并补齐磁力 GSI。

    两套建表定义曾分别出现在 upload 与去重服务中，旧表可能缺 GSI 或仍是
    PROVISIONED。这里在共用入口里就地修正，保证 upload / sync-keys 使用
    同一套表结构，避免磁力去重退回全表扫描。
    """
    from botocore.exceptions import ClientError
    try:
        desc = client.describe_table(TableName=table_name)["Table"]
        billing = (desc.get("BillingModeSummary") or {}).get("BillingMode")
        gsi_names = {g.get("IndexName") for g in desc.get("GlobalSecondaryIndexes", [])}

        # DynamoDB 不允许在同一条 UpdateTable 里同时改计费模式和建 GSI，分两步串行。
        if billing != "PAY_PER_REQUEST":
            print(f"[*] 表 {table_name} 当前计费模式为 {billing or 'PROVISIONED'}，正在切换为 PAY_PER_REQUEST...")
            client.update_table(TableName=table_name, BillingMode="PAY_PER_REQUEST")
            client.get_waiter("table_exists").wait(TableName=table_name)
            desc = client.describe_table(TableName=table_name)["Table"]
            gsi_names = {g.get("IndexName") for g in desc.get("GlobalSecondaryIndexes", [])}

        if "resource_link-index" not in gsi_names:
            print(f"[*] 表 {table_name} 缺少 resource_link-index，正在补建 GSI...")
            client.update_table(
                TableName=table_name,
                AttributeDefinitions=[
                    {"AttributeName": key_name, "AttributeType": "S"},
                    {"AttributeName": "resource_link", "AttributeType": "S"},
                ],
                GlobalSecondaryIndexUpdates=[{
                    "Create": {
                        "IndexName": "resource_link-index",
                        "KeySchema": [{"AttributeName": "resource_link", "KeyType": "HASH"}],
                        "Projection": {"ProjectionType": "KEYS_ONLY"},
                    }
                }],
            )
            # GSI 建成前表状态保持 UPDATING，waiter 会等待恢复 ACTIVE。
            client.get_waiter("table_exists").wait(TableName=table_name)
        return True
    except ClientError as e:
        print(f"[-] 校准表 {table_name} 计费模式/GSI 失败: {e}")
        return False
    except Exception as e:
        print(f"[-] 校准表 {table_name} 计费模式/GSI 异常: {e}")
        return False


def ensure_dynamodb_table(client=None, table_name=TABLE_NAME, key_name="url") -> bool:
    """唯一的建表/校准入口：PAY_PER_REQUEST + resource_link GSI。

    upload 与 sync-keys 都必须先走这里；返回 True 表示表满足统一契约，
    返回 False 表示检查/创建/校准失败，调用方应终止后续云端写入。
    """
    from botocore.exceptions import ClientError
    try:
        client = client or get_dynamodb_client()
    except Exception as e:
        print(f"[-] 获取 DynamoDB 客户端失败: {e}")
        return False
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
            return _ensure_table_contract(client, table_name, key_name)

        print(f"[*] 表 {table_name} 不存在，正在创建 (PAY_PER_REQUEST + resource_link GSI)...")
        client.create_table(
            TableName=table_name,
            AttributeDefinitions=[
                {"AttributeName": key_name, "AttributeType": "S"},
                {"AttributeName": "resource_link", "AttributeType": "S"},
            ],
            KeySchema=[{"AttributeName": key_name, "KeyType": "HASH"}],
            # 与去重服务的建表定义完全一致：磁力 GSI 存在时磁力去重走 Query，
            # 缺索引会退回每 5 分钟一次的全表 Scan。
            GlobalSecondaryIndexes=[{
                "IndexName": "resource_link-index",
                "KeySchema": [{"AttributeName": "resource_link", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        client.get_waiter("table_exists").wait(TableName=table_name)
        print(f"[+] 表 {table_name} 创建成功！")
        return True
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code", "")
        if error_code == "ResourceInUseException":
            # 并发场景下另一进程正在创建同一张表：describe 确认后仍需按统一契约校准。
            print(f"[*] 表 {table_name} 正在被其它进程创建，正在确认表状态...")
            try:
                client.describe_table(TableName=table_name)
                print(f"[+] 表 {table_name} 已存在（并发创建场景），继续执行。")
                return _ensure_table_contract(client, table_name, key_name)
            except ClientError as confirm_err:
                print(f"[-] 并发创建确认失败: {confirm_err}")
                return False
        # 其它 ClientError（权限不足、网络配额等）：明确报错并返回失败
        print(f"[-] 检查/创建表失败: {e}")
        return False
    except Exception as e:
        print(f"[-] 检查/创建表异常: {e}")
        return False


# ===================================================================
# 1. upload: 全量对比本地与云端，增量上传缺失的 URL 与磁力
# ===================================================================

def get_cloud_items(client, table_name: str, key_name: str = "url") -> dict:
    """全量扫描 DynamoDB，返回 {主键: 云端磁力} 映射。

    仅投影主键和 resource_link，避免把整条记录拉回本地；磁力用于判断
    「已命中但云端磁力为空」的补齐场景。
    """
    cloud_items = {}
    last_evaluated_key = None
    while True:
        kwargs = {
            "TableName": table_name,
            "ProjectionExpression": "#key, #link",
            "ExpressionAttributeNames": {"#key": key_name, "#link": "resource_link"},
        }
        if last_evaluated_key:
            kwargs["ExclusiveStartKey"] = last_evaluated_key
        response = client.scan(**kwargs)
        for item in response.get("Items", []):
            key_val = item.get(key_name, {})
            if "S" in key_val and key_val["S"]:
                link_val = item.get("resource_link", {})
                cloud_items[key_val["S"]] = link_val.get("S", "") if "S" in link_val else ""
        last_evaluated_key = response.get("LastEvaluatedKey")
        if not last_evaluated_key:
            break
    return cloud_items


def get_cloud_keys(client, table_name: str, key_name: str) -> Set[str]:
    """兼容旧调用方的键集合视图"""
    return set(get_cloud_items(client, table_name, key_name))


def run_upload(args=None) -> int:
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
        return 1

    try:
        client = get_dynamodb_client()
    except Exception as e:
        print(f"[-] 获取 DynamoDB 客户端失败: {e}")
        return 1
    if not ensure_dynamodb_table(client, TABLE_NAME, "url"):
        # 建表/校准失败（权限不足/网络异常等）：云端表不可用，终止上传流程，
        # 不再继续扫描 / batch_write_item，避免后续调用全部失败。
        print(f"[-] 错误: DynamoDB 表 {TABLE_NAME} 不可用，终止上传。请检查 AWS 权限与配置后重试。")
        return 1

    # H9 修复：本地记录按 get_url_dedup_keys 的全部候选键聚合，统一写入/比对
    # 绝对 URL、带 source 相对键与通用相对键；任一候选键命中云端即视为已同步。
    # 磁力按「非空优先」合并，避免后读到的空值覆盖。
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("SELECT source, url, resource_link FROM resources WHERE url IS NOT NULL AND url != ''")
    local_rows = cur.fetchall()
    conn.close()

    local_items = {}  # 规范化主键 -> {"magnet": str, "keys": set(全部候选键)}
    for source, url, resource_link in local_rows:
        keys = get_url_dedup_keys(url, source)
        if not keys:
            continue
        # 通用相对键位于候选键末尾，作为跨 source/镜像域名聚合的稳定主键。
        main_key = keys[-1] if len(keys) > 1 else keys[0]
        magnet = resource_link or ""
        entry = local_items.get(main_key)
        if entry is None:
            local_items[main_key] = {"magnet": magnet, "keys": set(keys)}
        else:
            entry["keys"].update(keys)
            if not entry["magnet"] and magnet:
                entry["magnet"] = magnet

    candidate_key_count = sum(len(entry["keys"]) for entry in local_items.values())
    local_keys = set(local_items.keys())
    print(f"[+] 本地共有 {len(local_keys)} 条有效 URL 记录，展开 {candidate_key_count} 个去重候选键"
          "（绝对 URL + 带 source 相对键 + 通用相对键）")

    if not local_keys:
        print("[+] 本地无数据，无需上传。")
        return 0

    print("[*] 正在扫描云端 DynamoDB 获取现有主键与磁力...")
    cloud_items = get_cloud_items(client, TABLE_NAME, "url")
    cloud_keys = set(cloud_items)
    print(f"[+] 云端现有 {len(cloud_keys)} 条记录")

    # 全候选键比对：任一候选键命中即视为已同步，不再写入其它候选键；
    # 仅当云端磁力为空时补齐，非空时不覆盖，
    # 避免同一 URL 的磁力在新旧抓取结果之间来回翻转。
    new_items = []
    fill_items = []
    fill_keys = set()
    planned_new_keys = set()
    already_synced = 0
    for main_key, entry in local_items.items():
        candidate_keys = [main_key] + sorted(k for k in entry["keys"] if k != main_key)
        matched = next((key for key in candidate_keys if key in cloud_keys), None)
        magnet = entry["magnet"]
        if matched is None:
            for key in candidate_keys:
                if key not in planned_new_keys:
                    planned_new_keys.add(key)
                    new_items.append((key, magnet))
            continue
        already_synced += 1
        if (magnet and _link_fits_index(magnet)
                and not cloud_items.get(matched, "") and matched not in fill_keys):
            fill_keys.add(matched)
            fill_items.append((matched, magnet))

    to_write = new_items + fill_items
    total = len(to_write)
    print(f"[+] 双形态比对：云端已存在 {already_synced} 条，新增主键 {len(new_items)} 条，磁力待补齐 {len(fill_items)} 条")

    if total == 0:
        print("[✓] 本地与云端数据已一致，无需上传！")
        return 0

    BATCH_SIZE = 25
    inserted = 0
    magnet_filled = 0
    skipped = 0
    batch = []
    batch_keys = []
    fill_batch_keys = set()

    def _flush_batch(position):
        """写入一批并统计确认结果；成功数只计服务端未退回的键。"""
        nonlocal inserted, skipped, magnet_filled
        # M22 修复：逐轮剔除已确认写入的键，异常时只把仍未确认的部分计入 skipped。
        confirmed = set()
        request_batch = list(batch)
        try:
            retry_count = 0
            while request_batch and retry_count < 4:
                response = client.batch_write_item(RequestItems={TABLE_NAME: request_batch})
                unprocessed = response.get("UnprocessedItems", {}).get(TABLE_NAME, [])
                unprocessed_keys = set()
                for u_item in unprocessed:
                    ukey = u_item.get("PutRequest", {}).get("Item", {}).get("url", {}).get("S")
                    if ukey:
                        unprocessed_keys.add(ukey)
                request_keys = [
                    req["PutRequest"]["Item"]["url"]["S"] for req in request_batch
                ]
                confirmed.update(k for k in request_keys if k not in unprocessed_keys)
                if not unprocessed:
                    break
                request_batch = unprocessed
                retry_count += 1
                if retry_count < 4:
                    time.sleep(2 ** (retry_count - 1) * 0.5)

            remaining = [k for k in batch_keys if k not in confirmed]
            inserted += len(confirmed)
            skipped += len(remaining)
            magnet_filled += len([k for k in confirmed if k in fill_batch_keys])
        except ClientError as e:
            print(f"[-] 写入批次失败: {e}")
            skipped += len([k for k in batch_keys if k not in confirmed])
        except Exception as e:
            print(f"[-] 写入批次异常: {e}")
            skipped += len([k for k in batch_keys if k not in confirmed])

        if inserted % 200 == 0 or position == total:
            extra = f" (跳过/未处理: {skipped} 条)" if skipped else ""
            print(f"[*] 进度: 已处理 {inserted}/{total} 条{extra}")

    for i, (key, magnet) in enumerate(to_write, 1):
        item = {"url": {"S": key}}
        # 超长磁力链接不写入 GSI 键，但仍写入主键，避免整批被 ValidationException 拒绝。
        if _link_fits_index(magnet):
            item["resource_link"] = {"S": magnet}
        batch.append({"PutRequest": {"Item": item}})
        batch_keys.append(key)
        if key in fill_keys:
            fill_batch_keys.add(key)

        if len(batch) == BATCH_SIZE or i == total:
            _flush_batch(i)
            batch = []
            batch_keys = []
            fill_batch_keys = set()

    print(f"\n[✓] 上传完成！新增主键 {inserted} 条（其中磁力补齐 {magnet_filled} 条），"
          f"云端已存在 {already_synced} 条，跳过/失败: {skipped} 条")
    return 1 if skipped else 0


# ===================================================================
# 2. sync-keys: 提取相对路径键并同步至 DynamoDB 与 Bloom Filter
# ===================================================================

def run_sync_keys(args=None) -> int:
    """提取规范化相对路径去重键批量同步写入 DynamoDB 与本地 Bloom Filter"""
    db_path = getattr(args, "db", None) or config.get_db_path()
    batch_size = getattr(args, "batch_size", 25)
    max_workers = getattr(args, "workers", 10)
    limit = getattr(args, "limit", None)
    sources = getattr(args, "sources", None)
    qps = getattr(args, "qps", None)

    if not os.path.exists(db_path):
        logger.error("[-] SQLite 数据库文件不存在: %s", db_path)
        return 1

    where_clauses = ["url IS NOT NULL", "url != ''"]
    params = []
    if sources:
        placeholders = ','.join(['?'] * len(sources))
        where_clauses.append(f"source IN ({placeholders})")
        params.extend(sources)
    where_str = " AND ".join(where_clauses)

    # 与 upload 共用唯一建表/校准入口：先按统一契约准备表，去重服务内部的
    # ensure_table_exists 只会看到表已存在，不会再用旧定义建出缺 GSI 的表。
    # M20 修复：云表检查放在 SQLite 连接之前，ensure 失败直接 return 时不会泄漏连接。
    if not ensure_dynamodb_table():
        logger.error("[-] DynamoDB 表不可用，终止 sync-keys。请检查 AWS 权限与配置后重试。")
        return 1

    logger.info("[*] 正在连接 SQLite 数据库: %s", db_path)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    cur.execute(f"SELECT COUNT(*) FROM resources WHERE {where_str}", params)
    total_count = cur.fetchone()[0]
    logger.info("[*] 数据库中共有 %s 条待处理 URL 记录 (指定来源: %s)", total_count, sources or '全部')

    service = DynamoDBDeduplicationService()
    query = f"SELECT source, url, resource_link FROM resources WHERE {where_str}"
    if limit:
        query += f" LIMIT {limit}"
    cur.execute(query, params)

    items_by_key = {}
    seen_keys = set()
    start_time = time.time()

    logger.info("[*] 正在生成相对路径规范化键...")
    while True:
        rows = cur.fetchmany(5000)
        if not rows:
            break
        for source, url, resource_link in rows:
            keys = get_url_dedup_keys(url, source)
            magnet = resource_link or ""
            for key in keys:
                if not key:
                    continue
                # H9/M32：seen_keys 覆盖全部候选键；同一键聚合磁力，非空值优先。
                seen_keys.add(key)
                if key not in items_by_key:
                    items_by_key[key] = magnet
                elif not items_by_key[key] and magnet:
                    items_by_key[key] = magnet
    items_to_put = list(items_by_key.items())

    conn.close()
    logger.info("[+] 提取完成，共生成 %s 个独立的去重候选键（seen_keys: %s）",
                len(items_to_put), len(seen_keys))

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
                    return succeeded, 0

                unprocessed_pairs = [
                    (
                        item.get("PutRequest", {}).get("Item", {}).get("url", {}).get("S", ""),
                        item.get("PutRequest", {}).get("Item", {}).get("resource_link", {}).get("S", ""),
                    )
                    for item in unprocessed
                ]
                unprocessed_pairs = [(k, r) for k, r in unprocessed_pairs if k]
                if not unprocessed_pairs:
                    # UnprocessedItems 结构异常（条目缺 url.S）时无法精确定位失败键。
                    # M23 修复：这些键未被服务端确认写入，保守地不计入 succeeded，
                    # 调用侧 Bloom 只收录已确认成功的键；宁可重复抓取也不漏抓，
                    # 避免把未确认键当成功写进 Bloom 后造成真实内容永久漏抓。
                    if attempt == max_retries - 1:
                        break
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
        # 重试耗尽后仍未确认的键视为失败，不再计入成功数；由调用方累计并以非零退出码结束。
        return succeeded, len(chunk) - len(succeeded)

    chunks = [items_to_put[i:i + batch_size] for i in range(0, len(items_to_put), batch_size)]
    total_batches = len(chunks)
    logger.info("[*] 开始写入 DynamoDB（共 %s 个批次, %s 个键, 并发数 %s, 速率限制 QPS: %s）...", 
                total_batches, len(items_to_put), max_workers, qps or '无限制')

    written_count = 0
    failed_count = 0
    # H1 修复：QPS 限速与并发不再互斥。原实现在 qps>0 时完全串行，
    # --workers 被静默忽略，吞吐被压低一个数量级。改为统一的线程池调度，
    # 限速通过共享的「令牌间隔」节流器在提交前控制请求节奏，workers 始终生效。
    # QPS 语义与菜单/help 保持一致：表示「每秒记录数」（--qps 24 适配 25 WCU），
    # 每批 batch_size 条记录，因此相邻两次批次请求的间隔为 batch_size / qps 秒；
    # 这样输入 24 时实际写入速率就是 24 条/秒，不会随 batch_size 放大而击穿免费额度。
    rate_limiter = None
    if qps and qps > 0:
        interval = batch_size / qps
        rate_lock = threading.Lock()
        next_slot = [time.monotonic()]

        def _throttle():
            """令牌间隔节流：保证任意两次 batch 请求的发起间隔 >= interval。"""
            with rate_lock:
                now = time.monotonic()
                slot = max(now, next_slot[0])
                next_slot[0] = slot + interval
            delay = slot - now
            if delay > 0:
                time.sleep(delay)

        rate_limiter = _throttle

    def _write_with_limit(chunk):
        if rate_limiter:
            rate_limiter()
        return _write_batch_chunk(chunk)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_write_with_limit, c) for c in chunks]
        for idx, fut in enumerate(futures, 1):
            try:
                ok_keys, batch_failed = fut.result()
            except Exception as e:
                # 任务级异常同样不能静默吞掉：整批按失败计数，继续收集其余批次结果。
                ok_keys, batch_failed = [], len(chunks[idx - 1])
                logger.warning("写入 DynamoDB 批次 %s/%s 任务异常: %s", idx, total_batches, e)
            written_count += len(ok_keys)
            failed_count += batch_failed
            # L9 修复：Bloom 写入与 dirty 标记必须和去重服务的定时保存线程共用同一把锁，
            # 否则并发 add 与 save 会相互干扰（OverflowError / 漏键）。
            if ok_keys:
                with service._lock:
                    for k, _ in ok_keys:
                        service._url_bloom.add(k)
                    service._bloom_dirty = True
            if idx % 10 == 0 or idx == total_batches:
                elapsed = time.time() - start_time
                pct = (idx / total_batches) * 100
                speed = written_count / elapsed if elapsed > 0 else 0
                remaining_batches = total_batches - idx
                eta_sec = (remaining_batches * batch_size) / speed if speed > 0 else 0
                msg = (f"[{pct:5.1f}%] 批次 {idx}/{total_batches} | 已同步 {written_count}/{len(items_to_put)} 键"
                       f"（失败 {failed_count}）| 速度: {speed:5.1f} 键/秒 | 预估剩余: {int(eta_sec)}秒")
                print(f"[进度] {msg}", flush=True)
                if idx % 50 == 0 or idx == total_batches:
                    logger.info(msg)

    service._save_bloom_filter_sync()
    service.shutdown()

    total_time = time.time() - start_time
    logger.info("[🎉] 同步完成！总耗时: %.1f 秒，成功写入 %s 个规范化相对路径键，失败 %s 个键；Bloom Filter 已更新。",
                total_time, written_count, failed_count)
    if failed_count:
        logger.error("[-] sync-keys 存在 %s 个未确认写入的去重键，本次以失败状态结束。", failed_count)
        return 1
    return 0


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
        code = run_upload()
    elif choice == "2":
        qps_str = input("请输入限速 QPS (按量计费建议 24, 直接回车为极速并发模式): ").strip()
        qps = None
        if qps_str:
            try:
                qps = float(qps_str)
            except ValueError:
                print(f"[-] 限速 QPS 输入无效: {qps_str!r}，已回退为极速并发模式（不限速）。")
        ns = argparse.Namespace(
            db=None,
            batch_size=25,
            workers=10,
            limit=None,
            sources=None,
            qps=qps
        )
        code = run_sync_keys(ns)
    else:
        print("[*] 已退出。")
        code = 0
    if code:
        sys.exit(code)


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
        code = args.func(args)
        if code:
            sys.exit(code)


if __name__ == "__main__":
    main()
