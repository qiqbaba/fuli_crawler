"""跨平台多云存储与数据库用量统计监控工具 (sync/stats.py)

本脚本用于实时查询和汇总爬虫系统连接的 3 大云端存储/数据库的资源用量、记录规模与存储占用，协助开发者掌控云端免费额度使用情况。

监控与统计的 3 大云平台指标：

1. Supabase (PostgreSQL 关系型数据库):
   - 总记录数: 统计 resources 表中的有效记录总数。
   - 来源分布: 按采集源站点 (source) 统计各渠道抓取数量分布排行榜。
   - 表物理大小: 优先通过 RPC 函数 (get_table_size) 获取 PostgreSQL 底层 pg_total_relation_size 真实占用；若未创建 RPC 则给出基于平均行大小的预估及 SQL 创建指南。
   - PDF 记录数: 统计已关联 PDF 路径 (pdf_path) 的记录数量。
   - 配额对照: 提供 Supabase Free Tier (500 MB 数据库存储) 阈值参考。

2. Cloudflare R2 (S3 兼容对象存储):
   - 对象总数与大小: 递归扫描 pdf/ 目录下的全部 PDF，计算总文件数与总字节容量（以 B/KB/MB/GB/TB 人类可读格式呈现）。
   - 年份分布统计: 细分并统计各年份文件夹（如 2024、2025、Unknown_Year 等）的文件数量与占用体积占比。
   - 局部过滤: 支持通过 --year 参数定向统计某一年份。
   - 配额对照: 提供 Cloudflare R2 Free Tier (10 GB 存储 + 每月 100 万次 Class A 操作) 阈值参考。

3. AWS DynamoDB (NoSQL 键值去重数据库):
   - 表元数据: 查询 fuli_resources 表的状态 (TableStatus) 与创建时间。
   - 数据规模: 查询云端总条目数 (ItemCount) 与表总大小 (TableSizeBytes)。
   - 吞吐模式: 查看当前分配的预置读写容量 (Provisioned RCU / WCU) 或按量计费模式。
   - 配额对照: 提供 AWS DynamoDB Free Tier (25 GB 存储 + 25 RCU / 25 WCU) 阈值参考。

用法与命令示例:
  python sync/stats.py                          # 一键全量查询并输出所有云平台统计报告
  python sync/stats.py --supabase               # 仅查询 Supabase (PostgreSQL) 统计
  python sync/stats.py --r2                     # 仅查询 Cloudflare R2 对象存储统计
  python sync/stats.py --r2 --year 2025         # 仅查询 Cloudflare R2 指定年份统计
  python sync/stats.py --dynamodb               # 仅查询 AWS DynamoDB 统计
"""
import os
import sys
import argparse
import time
from datetime import datetime

# 加载 .env
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# 确保能加载项目根目录的模块
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
from utils.logger import get_logger

# 不在导入时修改全局运行模式；查询函数直接按凭证判断云端是否可用


logger = get_logger(__name__)


def format_size(size_bytes):
    """格式化字节数为人类可读格式"""
    if size_bytes >= 1024 ** 4:
        return f"{size_bytes / 1024 ** 4:.2f} TB"
    elif size_bytes >= 1024 ** 3:
        return f"{size_bytes / 1024 ** 3:.2f} GB"
    elif size_bytes >= 1024 ** 2:
        return f"{size_bytes / 1024 ** 2:.2f} MB"
    elif size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes} B"


def query_supabase():
    """查询 Supabase 数据库的记录数和表大小"""
    logger.info("=" * 50)
    logger.info("📊 Supabase (PostgreSQL) 统计")
    logger.info("=" * 50)

    if not (config.SUPABASE_URL and config.SUPABASE_KEY):
        logger.info("[-] Supabase 未配置，跳过")
        return

    from supabase import create_client
    from urllib.parse import urlparse

    url = config.SUPABASE_URL.strip()
    key = config.SUPABASE_KEY.strip()
    parsed = urlparse(url)
    clean_url = f"{parsed.scheme}://{parsed.netloc}"
    client = create_client(clean_url, key)

    # 1. 获取总记录数（只取 1 行，避免为了 count 把整表数据拉回本地）
    logger.info("[*] 正在查询 Supabase 记录数...")
    # M20 修复：总记录数查询失败不再 return 中断整段统计。
    # 后续「来源分组 / 表大小 / PDF 记录数」三项并不依赖该值，应各自独立容错；
    # resp.count 为 None 时也不能直接参与 : 格式化（f"{None:,}" 抛 TypeError）。
    total_count = None
    try:
        resp = client.table("resources").select("id", count="exact").limit(1).execute()
        total_count = resp.count
        logger.info("[+] 总记录数: %s", f"{total_count:,}" if total_count is not None else "未知")
    except Exception as e:
        logger.error("[-] 查询记录数失败（其余统计继续进行）: %s", e)

    # 2. 按 source 分组统计（获取所有 source 后在客户端计数）
    logger.info("[*] 正在按来源分组统计...")
    try:
        # PostgREST 不支持在 select 中使用 count() 聚合函数，
        # 改为获取所有 source 后在 Python 中计数
        from collections import Counter

        page_size = 1000
        all_sources = []
        offset = 0

        while True:
            # 必须带稳定排序，否则相同 source 值跨页时可能重复/漏行
            resp = (
                client.table("resources")
                .select("source")
                .not_.is_("source", "null")
                .order("id")
                .range(offset, offset + page_size - 1)
                .execute()
            )
            batch = resp.data
            if not batch:
                break
            all_sources.extend([row["source"] for row in batch if row.get("source")])
            if len(batch) < page_size:
                break
            offset += page_size

        sources = dict(Counter(all_sources))

        logger.info("  按来源分布:")
        for src, cnt in sorted(sources.items(), key=lambda x: -x[1]):
            logger.info("    %s: %s 条", src, f"{cnt:,}")
    except Exception as e:
        logger.error("[-] 按来源分组失败: %s", e)

    # 3. 查询表大小（通过 RPC 函数 / 估算 fallback）
    logger.info("[*] 正在查询表大小...")

    # 辅助函数：通过 RPC 调用 pg_total_relation_size
    def _try_rpc_table_size(clean_url, key):
        """尝试通过 RPC 方式获取表大小（需要先在 Supabase 中创建 get_table_size 函数）"""
        import requests
        # M19 修复：网络层异常（超时/DNS/连接拒绝）必须在 RPC 内部就地吞掉
        # 并返回 None，让外层 fallback 估算能执行。原实现把异常抛到外层
        # try，导致「RPC 不可用则估算」的保护范围失效。
        try:
            rpc_resp = requests.post(
                f"{clean_url}/rest/v1/rpc/get_table_size",
                headers={
                    "apikey": key,
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json"
                },
                timeout=10
            )
        except Exception as e:
            logger.warning("[-] RPC 表大小查询网络异常，改用估算: %s", e)
            return None
        if rpc_resp.status_code == 200:
            try:
                return rpc_resp.json()
            except Exception:
                return None
        return None

    try:

        # 方式 A: 尝试通过 RPC 函数获取表大小
        # 这是 Supabase 推荐的方式（/rest/v1/sql 端点在新项目中已被移除）
        rpc_result = _try_rpc_table_size(clean_url, key)
        if rpc_result:
            # RPC 返回形如 [{"size": "122 MB"}]，直接打印会让前端指标卡显示一坨 JSON
            size_text = ""
            if isinstance(rpc_result, list) and rpc_result and isinstance(rpc_result[0], dict):
                size_text = str(rpc_result[0].get("size") or "")
            elif isinstance(rpc_result, dict):
                size_text = str(rpc_result.get("size") or "")
            logger.info("[+] 表大小 (RPC): %s", size_text or rpc_result)
            logger.info("    💡 免费额度: 500 MB 数据库存储 (Supabase Free Tier)")
        else:
            # 方式 B: RPC 也不可用，用记录数和平均行大小估算
            logger.info("[*] RPC 函数不存在，尝试基于记录数估算表大小...")
            logger.info("")
            logger.info("  ⚠️  无法直接获取表大小，请在 Supabase SQL Editor 中执行以下语句创建函数：")
            logger.info("     ```sql")
            logger.info("     CREATE OR REPLACE FUNCTION get_table_size()")
            logger.info("     RETURNS TABLE(size TEXT) LANGUAGE plpgsql AS $$")
            logger.info("     BEGIN")
            logger.info("         RETURN QUERY SELECT pg_size_pretty(pg_total_relation_size('resources'));")
            logger.info("     END;")
            logger.info("     $$;")
            logger.info("     ```")
            logger.info("")
            # 使用记录数做粗略估算（limit(1) 只为拿 count，不拉回整表数据）
            logger.info("  📊 基于总记录数的粗略估算:")
            try:
                resp2 = client.table("resources").select("id", count="exact").limit(1).execute()
                rec_count = resp2.count or 0
                # PostgreSQL 每行平均约 500-800 字节（含索引），这里保守估计 600 字节
                est_size = rec_count * 600
                logger.info("     记录数: %s", f"{rec_count:,}")
                logger.info("     估算表大小: ~%s (%s 字节)", format_size(est_size), f"{est_size:,}")
                logger.info("     ⚠️  此为粗略估算，仅供参考（不含索引和 TOAST 数据）")
            except Exception:
                pass

    except Exception as e:
        logger.error("[-] 查询表大小失败: %s", e)

    # 4. 查询 PDF 文件数（有 pdf_path 的记录）
    # 注意：不能在上面的表大小分支里 return，否则此处永远不会执行。
    # SQL 中 pdf_path != '' 对 NULL 为 unknown，单用 neq 会漏掉 NULL 行；
    # 组合 not_.is_(..., "null") 同时排除 NULL 与空字符串。
    logger.info("[*] 正在查询 PDF 文件数...")
    try:
        resp = (
            client.table("resources")
            .select("id", count="exact")
            .not_.is_("pdf_path", "null")
            .neq("pdf_path", "")
            .limit(1)
            .execute()
        )
        pdf_count = resp.count
        logger.info("[+] 有 PDF 路径的记录: %s", f"{pdf_count:,}" if pdf_count is not None else "未知")
    except Exception as e:
        logger.error("[-] 查询 PDF 记录数失败: %s", e)


def query_r2(year=None):
    """查询 Cloudflare R2 的 PDF 文件数和大小"""
    logger.info("=" * 50)
    logger.info("📊 Cloudflare R2 统计")
    logger.info("=" * 50)

    if not (config.R2_ACCESS_KEY_ID and config.R2_SECRET_ACCESS_KEY and config.R2_BUCKET_NAME and config.R2_ENDPOINT_URL):
        logger.info("[-] R2 未配置，跳过")
        return

    import boto3
    from botocore.config import Config

    client = boto3.client(
        "s3",
        endpoint_url=config.R2_ENDPOINT_URL,
        aws_access_key_id=config.R2_ACCESS_KEY_ID,
        aws_secret_access_key=config.R2_SECRET_ACCESS_KEY,
        region_name="auto",
        config=Config(s3={"addressing_style": "path"}),
    )

    # 构建前缀列表
    if year:
        prefixes = [f"pdf/{year}/"]
    else:
        prefixes = ["pdf/"]

    total_count = 0
    total_size = 0
    year_stats = {}
    scan_complete = True  # M21：分页列举是否完整（未被异常中断）

    for prefix in prefixes:
        logger.info("[*] 正在扫描 R2 前缀: %s", prefix)
        try:
            paginator = client.get_paginator("list_objects_v2")
            page_count = 0

            for page in paginator.paginate(Bucket=config.R2_BUCKET_NAME, Prefix=prefix):
                page_count += 1
                if "Contents" not in page:
                    continue

                for obj in page["Contents"]:
                    key = obj["Key"]
                    if not key.lower().endswith(".pdf"):
                        continue

                    size = obj.get("Size", 0)
                    total_count += 1
                    total_size += size

                    # L16 修复：根目录 PDF（如 pdf/foo.pdf，parts[1] 是文件名）与
                    # Unknown_Year 等非数字目录也要归入统计，保证年份分布之和
                    # 等于文件总数。无法识别年份的统一归入 Unknown_Year。
                    parts = key.split("/")
                    y = "Unknown_Year"
                    if len(parts) >= 3 and parts[1].isdigit():
                        y = parts[1]
                    year_stats[y] = year_stats.get(y, {"count": 0, "size": 0})
                    year_stats[y]["count"] += 1
                    year_stats[y]["size"] += size

            logger.info("  [进度] 已扫描 %s 页", page_count)
        except Exception as e:
            # M21：标记扫描不完整，避免部分累计值被当作完整总量输出
            scan_complete = False
            logger.error("[-] 查询 R2 失败 (%s): %s（本次统计为部分结果）", prefix, e)
            break

    # 输出结果
    logger.info("[+] PDF 文件总数: %s" + ("（部分扫描，可能不完整）" if not scan_complete else ""), f"{total_count:,}")
    logger.info("[+] PDF 总大小: %s (%s bytes)" + ("（部分扫描，可能不完整）" if not scan_complete else ""), format_size(total_size), f"{total_size:,}")
    logger.info("    💡 免费额度: 10 GB 存储 + 1,000,000 次 Class A 操作/月 (R2 Free Tier)")

    if year_stats:
        logger.info("  按年份分布:")
        for y in sorted(year_stats.keys()):
            s = year_stats[y]
            logger.info("    %s: %s 个文件, %s", y, f"{s['count']:,}", format_size(s['size']))


def query_dynamodb():
    """查询 AWS DynamoDB 的记录数和表大小"""
    logger.info("=" * 50)
    logger.info("📊 AWS DynamoDB 统计")
    logger.info("=" * 50)

    aws_key = config.AWS_ACCESS_KEY_ID
    aws_secret = config.AWS_SECRET_ACCESS_KEY
    aws_region = config.AWS_REGION

    if not aws_key or not aws_secret:
        logger.info("[-] AWS 凭证未配置，跳过")
        return

    import boto3
    from botocore.exceptions import ClientError

    client = boto3.client(
        "dynamodb",
        region_name=aws_region,
        aws_access_key_id=aws_key,
        aws_secret_access_key=aws_secret,
    )

    table_name = "fuli_resources"

    # 1. 获取表描述（包含近似计数和表大小）
    logger.info("[*] 正在查询 DynamoDB 表: %s", table_name)
    try:
        response = client.describe_table(TableName=table_name)
        table = response["Table"]

        item_count = table.get("ItemCount", 0)
        table_size = table.get("TableSizeBytes", 0)
        status = table.get("TableStatus", "N/A")

        logger.info("[+] 表状态: %s", status)
        logger.info("[+] 近似记录数: %s", f"{item_count:,}")
        logger.info("[+] 表大小: %s (%s bytes)", format_size(table_size), f"{table_size:,}")
        logger.info("    💡 免费额度: 25 GB 存储 + 25 RCUs + 25 WCUs (AWS Free Tier)")

        # 2. 精确计数（消耗读取容量，仅当近似计数为 0 或用户需要时）
        if item_count == 0:
            logger.info("[*] 近似计数为 0，正在执行精确计数...")
            try:
                # Scan 默认单次最多返回 1MB，必须用 LastEvaluatedKey 翻页累加，
                # 否则大表只会统计到第一页而给出错误的「精确」记录数。
                exact_count = 0
                last_key = None
                while True:
                    scan_kwargs = {"TableName": table_name, "Select": "COUNT"}
                    if last_key:
                        scan_kwargs["ExclusiveStartKey"] = last_key
                    scan_resp = client.scan(**scan_kwargs)
                    exact_count += int(scan_resp.get("Count", 0))
                    last_key = scan_resp.get("LastEvaluatedKey")
                    if not last_key:
                        break
                logger.info("[+] 精确记录数: %s", f"{exact_count:,}")
            except Exception as e:
                logger.error("[-] 精确计数失败: %s", e)

    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code", "")
        if error_code == "ResourceNotFoundException":
            logger.info("[-] 表 %s 不存在", table_name)
        else:
            logger.error("[-] 查询失败: %s", e)


def main():
    parser = argparse.ArgumentParser(description="统计三个平台的数据量和大小")
    parser.add_argument("--supabase", action="store_true", help="查询 Supabase")
    parser.add_argument("--r2", action="store_true", help="查询 Cloudflare R2")
    parser.add_argument("--dynamodb", action="store_true", help="查询 AWS DynamoDB")
    parser.add_argument("--year", type=str, help="R2 查询指定年份")

    args = parser.parse_args()

    # 如果没有指定任何平台，则查询所有
    if not (args.supabase or args.r2 or args.dynamodb):
        args.supabase = True
        args.r2 = True
        args.dynamodb = True

    logger.info("=" * 50)
    logger.info("📊 多平台数据统计工具")
    logger.info("   运行时间: %s", datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
    logger.info("=" * 50)

    t0 = time.time()

    if args.supabase:
        query_supabase()

    if args.r2:
        query_r2(year=args.year)

    if args.dynamodb:
        query_dynamodb()

    elapsed = time.time() - t0
    logger.info("=" * 50)
    logger.info("✅ 统计完成，耗时 %.2f 秒", elapsed)
    logger.info("=" * 50)


if __name__ == "__main__":
    main()
