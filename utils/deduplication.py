import os
import threading
import time
import hashlib
import urllib.parse
import boto3
from botocore.exceptions import ClientError
from concurrent.futures import ThreadPoolExecutor, as_completed
from utils.logger import get_logger

logger = get_logger(__name__)

# M19 修复：resource_link 是 GSI resource_link-index 的分区键，字节上限为 2048
# （1024 是排序键上限）。写入 / 查询 / 补偿三处共用该常量，否则 1025-2048 字节
# 的磁力会被跳过写入又查询不到，造成去重漏检。
RESOURCE_LINK_KEY_MAX_BYTES = 2048


def extract_url_relative_path(url: str, include_query: bool = True) -> str:
    """提取 URL 的相对路径（可选包含标准化排序后的 query 参数），去除协议和域名"""
    if not url:
        return ""
    try:
        parsed = urllib.parse.urlparse(url)
        path = parsed.path or "/"
        while "//" in path:
            path = path.replace("//", "/")
        if include_query and parsed.query:
            query_parts = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            query_parts.sort(key=lambda x: x[0])
            sorted_query = urllib.parse.urlencode(query_parts)
            return f"{path}?{sorted_query}"
        return path
    except Exception:
        return url


def get_url_dedup_key(url: str, source: str = None) -> str:
    """生成用于去重的规范化键（相对路径 + 数据源命名空间）
    
    例如: 
      url = 'https://ekd.686932.xyz/html/movie/pc/guochan_123.html', source = 'jingpin'
      -> 'rel:jingpin:/html/movie/pc/guochan_123.html'
    """
    if not url:
        return ""
    if url.startswith("rel:"):
        return url
    rel_path = extract_url_relative_path(url)
    if source:
        return f"rel:{source}:{rel_path}"
    return f"rel:{rel_path}"


def get_url_dedup_keys(url: str, source: str = None) -> list:
    """生成 URL 的全部去重候选键：完整 URL + 带 source 的相对键 + 通用相对键。

    FIX 2.3: 写入端与查询端统一使用本函数。历史数据、域名轮换、调用方 source
    与 data['source'] 不一致时，仍可通过不带 source 的通用相对键命中，
    避免去重完全失效导致重复入库。
    """
    if not url:
        return []
    if url.startswith("rel:"):
        return [url]
    keys = [url]
    rel_path = extract_url_relative_path(url)
    if source:
        keys.append(f"rel:{source}:{rel_path}")
    generic_key = f"rel:{rel_path}"
    if generic_key not in keys:
        keys.append(generic_key)
    return keys


class ResourceLinkScanError(RuntimeError):
    """DynamoDB 磁力全表扫描失败，调用方需按未知状态保守处理。"""


def _is_gsi_missing_error(exc) -> bool:
    """判断是否为 resource_link-index GSI 缺失（M13 修复）。

    原判断依赖 message 含 'index'/'gsi'，英文变体 'Requested resource not found'
    （ResourceNotFoundException）不触发，导致 GSI 缺失时无法回退 Scan，整批
    磁力被误判为重复。这里结合 ClientError.Code 与 message 综合判断：
      - ResourceNotFoundException：本服务的 query 一律带
        IndexName="resource_link-index"，该错误码即表示索引不存在；
      - ValidationException：仅在 message 含索引相关关键词时视为 GSI 缺失，
        避免把普通表达式错误误判为索引缺失。
    """
    if not isinstance(exc, ClientError):
        return False
    error = exc.response.get("Error", {}) or {}
    code = str(error.get("Code", ""))
    msg = str(error.get("Message", "")).lower()
    if code == "ResourceNotFoundException":
        return True
    if code == "ValidationException":
        return (
            "index" in msg
            or "resource_link-index" in msg
            or "gsi" in msg
            or "requested resource not found" in msg
        )
    return False


class BloomFilter:
    """轻量 Bloom Filter，用于减少 DynamoDB 查询次数

    使用多个哈希函数（基于 hashlib）的位数组实现。
    存在假阳性（可配置），但不存在假阴性。
    
    支持序列化到本地文件，避免进程重启后的冷启动穿透。
    """
    def __init__(self, capacity: int = 100000, error_rate: float = 0.01):
        import math
        self.capacity = capacity
        self.error_rate = error_rate
        # 计算位数组大小和哈希函数数量
        self.bit_size = int(-capacity * math.log(error_rate) / (math.log(2) ** 2))
        self.hash_count = int(self.bit_size / capacity * math.log(2))
        self.bit_size = max(self.bit_size, 1)
        self.hash_count = max(self.hash_count, 1)
        self._bit_array = 0  # Python int 充当位数组
        self._count = 0

    def _hashes(self, item: str):
        """生成多个哈希值"""
        result = []
        h = hashlib.md5(item.encode('utf-8'))
        h1 = int(h.hexdigest(), 16)
        h = hashlib.sha1(item.encode('utf-8'))
        h2 = int(h.hexdigest(), 16)
        for i in range(self.hash_count):
            result.append((h1 + i * h2) % self.bit_size)
        return result

    def add(self, item: str):
        """添加元素到 Bloom Filter"""
        for bit in self._hashes(item):
            self._bit_array |= (1 << bit)
        self._count += 1

    def __contains__(self, item: str) -> bool:
        """检查元素是否可能在集合中（存在假阳性）"""
        for bit in self._hashes(item):
            if not (self._bit_array & (1 << bit)):
                return False
        return True

    def clear(self):
        """清空 Bloom Filter"""
        self._bit_array = 0
        self._count = 0

    def save(self, filepath: str):
        """将 Bloom Filter 以 JSON + base64 的安全格式序列化到本地文件

        不再使用 pickle：本地缓存文件即使被替换也不会触发任意代码执行。
        
        Args:
            filepath: 保存路径
        """
        import base64
        import json
        byte_len = (self._bit_array.bit_length() + 7) // 8 or 1
        data = {
            'capacity': self.capacity,
            'error_rate': self.error_rate,
            'bit_size': self.bit_size,
            'hash_count': self.hash_count,
            'bits': base64.b64encode(
                self._bit_array.to_bytes(byte_len, 'big')
            ).decode('ascii'),
            'count': self._count,
        }
        parent = os.path.dirname(filepath)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{filepath}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, filepath)

    @classmethod
    def load(cls, filepath: str) -> 'BloomFilter':
        """从本地 JSON 文件加载 Bloom Filter

        严格校验 schema 与字段类型；文件不存在、损坏、被替换或类型非法时
        一律重建空 BloomFilter，不会执行文件中的任何代码。
        
        Args:
            filepath: 保存路径
            
        Returns:
            加载后的 BloomFilter 实例，如果文件不存在或损坏则返回空的 BloomFilter
        """
        import base64
        import binascii
        import json
        if not os.path.exists(filepath):
            logger.info("未检测到本地 Bloom Filter 缓存文件，将使用空 Bloom Filter 初始化")
            return cls(capacity=200000, error_rate=0.01)

        default = cls(capacity=200000, error_rate=0.01)
        try:
            # 防御异常巨大的缓存文件导致内存/CPU 被无意义消耗
            if os.path.getsize(filepath) > 32 * 1024 * 1024:
                raise ValueError("缓存文件超过 32MB 上限")
            with open(filepath, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("缓存根节点必须是 JSON 对象")

            required = {'capacity', 'error_rate', 'bit_size', 'hash_count', 'bits', 'count'}
            missing = required - set(data)
            if missing:
                raise ValueError(f"缓存缺少字段: {sorted(missing)}")

            capacity = data['capacity']
            error_rate = data['error_rate']
            bit_size = data['bit_size']
            hash_count = data['hash_count']
            bits = data['bits']
            count = data['count']

            if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity <= 0:
                raise ValueError("capacity 必须是正整数")
            if isinstance(error_rate, bool) or not isinstance(error_rate, (int, float)) or not 0 < error_rate < 1:
                raise ValueError("error_rate 必须是 0 到 1 之间的数值")
            if isinstance(bit_size, bool) or not isinstance(bit_size, int) or bit_size <= 0:
                raise ValueError("bit_size 必须是正整数")
            if isinstance(hash_count, bool) or not isinstance(hash_count, int) or hash_count <= 0:
                raise ValueError("hash_count 必须是正整数")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("count 必须是非负整数")
            if not isinstance(bits, str):
                raise ValueError("bits 必须是 base64 字符串")

            # 硬上限校验：本地 JSON 属于不可信数据。若无上限，极小文件里写入
            # 巨大的 bit_size/capacity/hash_count 仍能让 `1 << bf.bit_size`
            # 构造超大整数、拖垮进程启动。必须在构造 bf 与位运算前拦截。
            if capacity > 50_000_000:
                raise ValueError("capacity 超过 50,000,000 上限")
            if bit_size > 500_000_000:
                raise ValueError("bit_size 超过 500,000,000 上限")
            if hash_count > 1000:
                raise ValueError("hash_count 超过 1000 上限")

            raw_bits = base64.b64decode(bits, validate=True)
            bit_array = int.from_bytes(raw_bits, 'big')

            bf = cls(capacity=capacity, error_rate=error_rate)
            if bit_size != bf.bit_size or hash_count != bf.hash_count:
                raise ValueError("bit_size/hash_count 与 capacity/error_rate 不一致")
            if bit_array < 0 or bit_array >= (1 << bf.bit_size):
                raise ValueError("bits 超出位数组范围")
            bf._bit_array = bit_array
            bf._count = count
            logger.info("从 %s 加载 Bloom Filter 成功，位大小=%s，哈希数=%s，已记录元素=%s",
                        filepath, bf.bit_size, bf.hash_count, bf._count)
            return bf
        except (OSError, ValueError, TypeError, UnicodeDecodeError, binascii.Error) as e:
            logger.warning("从 %s 加载 Bloom Filter 失败 (%s)，使用空 Bloom Filter", filepath, e)
            return default


class DynamoDBDeduplicationService:
    """AWS DynamoDB 数据库助手，用于比对重复项和保存资源"""
    def __init__(self):
        # 导入 config 以统一获取配置，使用绝对/相对导入
        import config as _cfg
        self.aws_access_key_id = _cfg.AWS_ACCESS_KEY_ID
        self.aws_secret_access_key = _cfg.AWS_SECRET_ACCESS_KEY
        self.region_name = _cfg.AWS_REGION
        self.table_name = "fuli_resources"
        self.use_gsi = True
        self._lock = threading.Lock()          # 线程安全锁
        self._scanned_resource_links = None    # 扫描结果本地缓存
        self._scan_cache_time = 0.0            # 扫描缓存的时间戳
        self._scan_cache_ttl = 300             # 扫描缓存 TTL（秒），5 分钟后过期
        self._cached_urls = set()              # 新插入的 URL 缓存
        self._cached_resource_links = set()    # 新插入的磁力链接缓存
        # Bloom Filter 缓存 — 减少 DynamoDB 查询次数
        # 尝试从本地文件加载，避免进程重启后的冷启动穿透
        self._bloom_cache_path = os.path.join(_cfg.PROJECT_ROOT, "cache", "bloom_filter.json")
        self._url_bloom = BloomFilter.load(self._bloom_cache_path)
        self._bloom_sync_count = 0             # 已同步到 Bloom Filter 的 URL 数
        self._bloom_dirty = False              # Bloom Filter 是否有未保存的变更
        self._bloom_save_interval = 120        # 自动保存间隔（秒）
        self._bloom_last_save = time.time()
        self._bloom_save_timer = None           # 定时保存定时器
        self._bloom_stop_event = threading.Event()
        self._executor = None                  # 线程池延迟加载
        # M14 修复：补偿队列元素为 (唯一序号, url, resource_link)，按序号精确
        # 删除，避免重试期间并发新增的同值失败项被快照式 remove 误删。
        self._failed_writes = []
        self._failed_write_seq = 0             # 补偿队列单调递增序号

        if not self.aws_access_key_id or not self.aws_secret_access_key:
            raise ValueError(
                "AWS 凭证未配置！请检查相关环境变量（AWS 标准凭证变量）是否设置正确。"
            )

        self.client = boto3.client(
            "dynamodb",
            region_name=self.region_name,
            aws_access_key_id=self.aws_access_key_id,
            aws_secret_access_key=self.aws_secret_access_key,
        )
        self.ensure_table_exists()
        from concurrent.futures import ThreadPoolExecutor
        self._executor = ThreadPoolExecutor(max_workers=5)
        # 启动定时保存 Bloom Filter 的定时器
        self._start_bloom_save_timer()

    def ensure_table_exists(self):
        """确保 DynamoDB 表已存在，若不存在则创建"""
        try:
            # ListTables 单次最多返回 100 张表；账号表数更多时必须翻页，
            # 否则会把已存在的表误判为不存在并触发 ResourceInUseException。
            paginator = self.client.get_paginator("list_tables")
            existing_tables = {
                name
                for page in paginator.paginate()
                for name in page.get("TableNames", [])
            }
            if self.table_name in existing_tables:
                return

            logger.info("AWS DynamoDB 表 %s 不存在，正在自动创建...", self.table_name)
            self.client.create_table(
                TableName=self.table_name,
                AttributeDefinitions=[
                    {"AttributeName": "url", "AttributeType": "S"},
                    {"AttributeName": "resource_link", "AttributeType": "S"},
                ],
                KeySchema=[{"AttributeName": "url", "KeyType": "HASH"}],
                # 建表时同时创建磁力链接 GSI。缺少该索引时 filter_existing_resource_links
                # 会退化为每 5 分钟一次的全表 Scan，大表下极慢且消耗读容量。
                GlobalSecondaryIndexes=[{
                    "IndexName": "resource_link-index",
                    "KeySchema": [{"AttributeName": "resource_link", "KeyType": "HASH"}],
                    "Projection": {"ProjectionType": "KEYS_ONLY"},
                }],
                BillingMode="PAY_PER_REQUEST"
            )
            # 等待表激活
            waiter = self.client.get_waiter("table_exists")
            waiter.wait(TableName=self.table_name)
            logger.info("AWS DynamoDB 表 %s 创建成功！", self.table_name)
        except Exception as e:
            logger.error("创建 AWS DynamoDB 表失败: %s", e)
            raise

    def check_url_exists(self, url, source: str = None):
        """检查单条 URL 或其规范化相对路径是否已存在于 AWS DynamoDB"""
        if not url:
            return False
        # FIX 2.3: 写入/查询统一用全部候选键，source 来源不一致时靠通用相对键兜底。
        all_keys = get_url_dedup_keys(url, source)
        with self._lock:
            if any(k in self._cached_urls for k in all_keys):
                return True
        # N1 修复：移除基于本地 Bloom 的否定预过滤。
        # 原因：Bloom Filter 的“无假阴性”以“集合包含全部已写入 DynamoDB 的 key”
        # 为前提，但本实例的 Bloom 仅来自本地 JSON 缓存（.gitignore 排除、CI 不缓存）
        # 与进程内增量写入，冷启动/跨进程/跨机器场景下必然不完整。若继续用
        # `url not in bloom` 判定“不存在”，会跳过 DynamoDB 查询，把历史 URL
        # 误判为新数据 → 重复抓取与重复入库。这里恢复全量 DynamoDB 查询，
        # 保证去重正确；Bloom 仍保留写入与落盘，作为将来完整重建的基础。
        try:
            # 逐个候选键查询：完整 URL / 带 source 的相对键 / 通用相对键。
            for key in all_keys:
                response = self.client.get_item(
                    TableName=self.table_name,
                    Key={"url": {"S": key}},
                    ProjectionExpression="#u",
                    ExpressionAttributeNames={"#u": "url"}
                )
                if "Item" in response:
                    return True
            return False
        except Exception as e:
            # FIX 2.3: fail-closed 保守跳过：查询失败时按「已存在」处理，
            # 让调用方跳过该 URL，避免 DynamoDB 故障期间重复入库。
            logger.error("AWS DynamoDB check_url_exists 失败，按已存在保守跳过: %s", e)
            return True

    def filter_existing_urls(self, urls, source: str = None):
        """批量检查哪些 URL 已存在于 AWS DynamoDB 中，返回已存在的 URL 集合
        
        支持完整 URL 比对与相对路径（Relative Path + Source）规范化键比对，
        能够跨域名轮换（*.xyz）有效命中历史已抓取数据。
        """
        if not urls:
            return set()
        existing = set()
        
        # key_to_original 记录用于查询的每个 key 对应哪些原始输入 URL
        key_to_original = {}
        urls_to_query = set()
        
        with self._lock:
            for url in urls:
                if not url:
                    continue
                all_keys = get_url_dedup_keys(url, source)
                
                # 1. 优先比对本地内存中新写入的缓存 URL / 相对路径键
                if any(k in self._cached_urls for k in all_keys):
                    existing.add(url)
                    continue
                
                # N1 修复：移除 Bloom 否定预过滤（本地 JSON 缓存不保证跨进程完整，
                # 冷启动下会把全部历史 URL 误判为不存在）。恢复全量 DynamoDB
                # 批量查询，保证跨进程去重正确；Bloom 仅保留写入/落盘备用。

                # 3. 登记映射关系（全部候选键映射到原始 URL）
                for k in all_keys:
                    if k not in key_to_original:
                        key_to_original[k] = []
                    key_to_original[k].append(url)
                    urls_to_query.add(k)
        
        if not urls_to_query:
            return existing

        query_keys_list = list(urls_to_query)
        # batch_get_item 每次最多获取 100 个
        for i in range(0, len(query_keys_list), 100):
            chunk = query_keys_list[i:i+100]
            try:
                request_items = {
                    self.table_name: {
                        "Keys": [{"url": {"S": k}} for k in chunk],
                        "ProjectionExpression": "#u",
                        "ExpressionAttributeNames": {"#u": "url"}
                    }
                }
                response = self.client.batch_get_item(RequestItems=request_items)
                
                # 处理已返回的 Items
                responses = response.get("Responses", {}).get(self.table_name, [])
                for item in responses:
                    key_val = item.get("url", {}).get("S")
                    if key_val and key_val in key_to_original:
                        for orig_url in key_to_original[key_val]:
                            existing.add(orig_url)
                
                # 将 DynamoDB 中已存在的 key 同步回 Bloom Filter 和本地内存缓存
                with self._lock:
                    for item in responses:
                        key_val = item.get("url", {}).get("S")
                        if key_val:
                            self._cached_urls.add(key_val)
                            self._url_bloom.add(key_val)
                            self._bloom_dirty = True
                
                # 处理未处理完的 Keys（最大重试 5 次）
                unprocessed = response.get("UnprocessedKeys", {}).get(self.table_name, {})
                max_retries = 5
                retry_count = 0
                while unprocessed and "Keys" in unprocessed and unprocessed["Keys"] and retry_count < max_retries:
                    retry_count += 1
                    time.sleep(0.5 * (1 + retry_count * 0.5))  # 退避重试，逐渐增加等待
                    response = self.client.batch_get_item(RequestItems=unprocessed)
                    responses = response.get("Responses", {}).get(self.table_name, [])
                    for item in responses:
                        key_val = item.get("url", {}).get("S")
                        if key_val and key_val in key_to_original:
                            for orig_url in key_to_original[key_val]:
                                existing.add(orig_url)
                    # 重试轮次命中的 key 同样要回写去重缓存，否则后续每次都要重新查询
                    with self._lock:
                        for item in responses:
                            key_val = item.get("url", {}).get("S")
                            if key_val:
                                self._cached_urls.add(key_val)
                                self._url_bloom.add(key_val)
                                self._bloom_dirty = True
                    unprocessed = response.get("UnprocessedKeys", {}).get(self.table_name, {})
                if unprocessed and "Keys" in unprocessed and unprocessed["Keys"]:
                    logger.warning("AWS DynamoDB filter_existing_urls 有 %s 个未处理 Keys，已超过最大重试次数 %s", len(unprocessed['Keys']), max_retries)
                    # FIX 2.3: 未处理完的键按「已存在」保守跳过，避免故障期间重复入库
                    for k in unprocessed["Keys"]:
                        key_val = k.get("url", {}).get("S")
                        if key_val:
                            for orig_url in key_to_original.get(key_val, []):
                                existing.add(orig_url)
            except Exception as e:
                # FIX 2.3: fail-closed：查询失败时本批 URL 全部按已存在处理
                logger.error("AWS DynamoDB filter_existing_urls 失败，按已存在保守跳过本批: %s", e)
                for k in chunk:
                    for orig_url in key_to_original.get(k, []):
                        existing.add(orig_url)
        return existing

    def filter_existing_resource_links(self, resource_links):
        """批量检查哪些 resource_link 已存在于 AWS DynamoDB 中，返回已存在的 resource_link 集合"""
        if not resource_links:
            return set()
        
        valid_links = [l for l in resource_links if l]
        if not valid_links:
            return set()

        existing = set()

        # 优先比对本地内存中新写入的缓存磁力（线程安全）
        links_to_query = []
        with self._lock:
            for link in valid_links:
                if link in self._cached_resource_links:
                    existing.add(link)
                else:
                    links_to_query.append(link)

        if not links_to_query:
            return existing

        if self.use_gsi:
            try:
                # DynamoDB Query 的 KeyConditionExpression 不支持 IN 操作符
                # 改为逐个查询，使用线程池并发执行以提升性能
                def _query_single_link(link):
                    """查询单个 resource_link 是否存在。

                    M19 修复：resource_link 是 GSI 分区键，上限 2048 字节
                    （排序键才是 1024）。写入端已按同一上限跳过超长链接，
                    查询端也按该上限处理，避免 1025-2048 字节磁力漏检。
                    其它单链接错误也只跳过该条，不能让一个坏链接拖垮整批。
                    """
                    if len(link.encode("utf-8")) > RESOURCE_LINK_KEY_MAX_BYTES:
                        return None
                    try:
                        response = self.client.query(
                            TableName=self.table_name,
                            IndexName="resource_link-index",
                            KeyConditionExpression="resource_link = :v",
                            ExpressionAttributeValues={":v": {"S": link}},
                            ProjectionExpression="resource_link"
                        )
                        return link if response.get("Count", 0) > 0 else None
                    except ClientError as exc:
                        # GSI 缺失需要向上抛出，由外层回退到 Scan 缓存模式
                        # FIX（可疑项）: 兼容各类英文 message 变体，不再只认 'index'
                        if _is_gsi_missing_error(exc):
                            raise
                        # FIX 2.3: 保守跳过——查询异常按「已存在」处理，避免 DynamoDB
                        # 故障期间磁力重复入库。
                        logger.warning("AWS DynamoDB 单条磁力查询失败，按已存在跳过: %s", exc)
                        return link
                    except Exception as exc:
                        logger.warning("AWS DynamoDB 单条磁力查询异常，按已存在跳过: %s", exc)
                        return link

                # 使用线程池并发查询，每批最多 100 个并发任务
                max_workers = min(100, len(links_to_query))
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = {executor.submit(_query_single_link, link): link
                               for link in links_to_query}
                    for future in as_completed(futures):
                        result = future.result()
                        if result:
                            existing.add(result)
                return existing
            except ClientError as e:
                # FIX（可疑项）: 统一 GSI 缺失判定，英文 message 变体也能回退 Scan
                if _is_gsi_missing_error(e):
                    logger.warning("检测到 AWS DynamoDB 表中未创建 resource_link-index 索引。")
                    logger.warning("正在回退到 Scan 缓存兼容模式。")
                    logger.warning("为了更好的性能，建议您在 AWS DynamoDB 控制台中为表 fuli_resources 创建二级索引（分区键: resource_link, 索引名: resource_link-index）。")
                    self.use_gsi = False
                    # 回退到 Scan 扫描缓存模式（仅首次扫描全表获取所有 resource_link，带 TTL 过期）
                    needs_scan = False
                    with self._lock:
                        if self._scanned_resource_links is None or (time.time() - self._scan_cache_time) > self._scan_cache_ttl:
                            needs_scan = True
                    if needs_scan:
                        logger.info("正在执行 AWS DynamoDB 全表扫描以同步磁力链接缓存...")
                        try:
                            scanned = self.get_all_resource_links_by_scan()
                        except ResourceLinkScanError as e:
                            # M5 修复：扫描结果未知时 fail-closed，本批磁力全部按已存在处理。
                            logger.error("AWS DynamoDB 磁力扫描失败，按已存在保守跳过本批: %s", e)
                            existing.update(links_to_query)
                            return existing
                        with self._lock:
                            self._scanned_resource_links = scanned
                            self._scan_cache_time = time.time()
                        logger.info("扫描缓存同步完成，已加载 %s 条磁力链接，缓存 TTL %s 秒。", len(scanned), self._scan_cache_ttl)

                    with self._lock:
                        for link in links_to_query:
                            if link in self._scanned_resource_links:
                                existing.add(link)
                    return existing
                else:
                    logger.error("AWS DynamoDB query GSI 失败，按已存在保守跳过: %s", e)
                    existing.update(links_to_query)
                    return existing
            except Exception as e:
                logger.error("AWS DynamoDB query GSI 失败，按已存在保守跳过: %s", e)
                existing.update(links_to_query)
                return existing

        # 正常使用 Scan 扫描缓存模式（仅首次扫描全表获取所有 resource_link，带 TTL 过期）
        needs_scan = False
        with self._lock:
            if self._scanned_resource_links is None or (time.time() - self._scan_cache_time) > self._scan_cache_ttl:
                needs_scan = True
        if needs_scan:
            logger.info("正在执行 AWS DynamoDB 全表扫描以同步磁力链接缓存...")
            try:
                scanned = self.get_all_resource_links_by_scan()
            except ResourceLinkScanError as e:
                # M5 修复：扫描结果未知时 fail-closed，本批磁力全部按已存在处理。
                logger.error("AWS DynamoDB 磁力扫描失败，按已存在保守跳过本批: %s", e)
                existing.update(links_to_query)
                return existing
            with self._lock:
                self._scanned_resource_links = scanned
                self._scan_cache_time = time.time()
            logger.info("扫描缓存同步完成，已加载 %s 条磁力链接，缓存 TTL %s 秒。", len(scanned), self._scan_cache_ttl)

        with self._lock:
            for link in links_to_query:
                if link in self._scanned_resource_links:
                    existing.add(link)
        return existing

    def get_all_resource_links_by_scan(self):
        """全表扫描获取所有的 resource_link 集合（无索引时的兼容模式）"""
        existing_links = set()
        last_evaluated_key = None
        page_count = 0
        while True:
            kwargs = {
                "TableName": self.table_name,
                "ProjectionExpression": "resource_link",
            }
            if last_evaluated_key:
                kwargs["ExclusiveStartKey"] = last_evaluated_key
            try:
                response = self.client.scan(**kwargs)
                page_count += 1
                items = response.get("Items", [])
                for item in items:
                    link_val = item.get("resource_link", {})
                    if "S" in link_val and link_val["S"]:
                        existing_links.add(link_val["S"])
                
                if page_count % 5 == 0:
                    logger.info("扫描进度: 已处理 %s 页数据，当前缓存 %s 条磁力链接...", page_count, len(existing_links))

                last_evaluated_key = response.get("LastEvaluatedKey")
                if not last_evaluated_key:
                    break
            except Exception as e:
                # M5 修复：扫描异常不再返回已扫描部分，避免故障期间误判为未去重。
                message = f"AWS DynamoDB Scan 失败: {e}"
                logger.error(message)
                raise ResourceLinkScanError(message) from e
        return existing_links

    def insert_resource(self, url, resource_link, source: str = None):
        """向 AWS DynamoDB 异步写入一条数据（双键写入：完整 URL 与相对路径规范化键）"""
        if not url:
            return False
        
        # FIX 2.3: 写入端与查询端统一使用全部候选键，补齐通用相对路径键。
        all_keys = get_url_dedup_keys(url, source)
        
        # 立即更新本地内存缓存和 Bloom Filter，防去重击穿（线程安全）
        with self._lock:
            for k in all_keys:
                self._cached_urls.add(k)
                self._url_bloom.add(k)
            self._bloom_dirty = True
            if resource_link:
                self._cached_resource_links.add(resource_link)
                if self._scanned_resource_links is not None:
                    self._scanned_resource_links.add(resource_link)

        # 异步提交写入任务
        if self._executor:
            for k in all_keys:
                self._executor.submit(self._async_put_item, k, resource_link)
        return True

    def insert_resources_batch(self, items_list, source: str = None):
        """向 AWS DynamoDB 异步批量写入数据列表（双键写入）"""
        if not items_list:
            return
        
        keys_to_put = []
        with self._lock:
            for d in items_list:
                url = d.get('url')
                item_source = d.get('source') or source
                resource_link = d.get('resource_link')
                if url:
                    # FIX 2.3: 写入全部候选键（含通用相对键），与查询端统一
                    for k in get_url_dedup_keys(url, item_source):
                        self._cached_urls.add(k)
                        self._url_bloom.add(k)
                        keys_to_put.append((k, resource_link))
                if resource_link:
                    self._cached_resource_links.add(resource_link)
                    if self._scanned_resource_links is not None:
                        self._scanned_resource_links.add(resource_link)
            self._bloom_dirty = True

        if self._executor:
            for u, r in keys_to_put:
                self._executor.submit(self._async_put_item, u, r)

    def mark_urls_processed(self, urls, source: str = None):
        """批量将已处理但未入主库的 URL（如磁力重复、语言/番号过滤）标记到去重缓存与 DynamoDB 中"""
        if not urls:
            return
        
        keys_to_put = []
        with self._lock:
            for url in urls:
                if not url:
                    continue
                # FIX 2.3: 与查询端统一候选键集合
                for k in get_url_dedup_keys(url, source):
                    self._cached_urls.add(k)
                    self._url_bloom.add(k)
                    keys_to_put.append((k, None))
            self._bloom_dirty = True

        if self._executor:
            for u, r in keys_to_put:
                self._executor.submit(self._async_put_item, u, r)

    def _async_put_item(self, url, resource_link):
        """实际在线程池中运行的 DynamoDB 写入任务"""
        item = {"url": {"S": url}}
        # M19 修复：GSI resource_link-index 分区键上限为 2048 字节（排序键才是 1024），
        # 与查询/补偿路径共用常量，避免 1025-2048 字节磁力被跳过写入造成去重漏检。
        if resource_link and len(resource_link.encode('utf-8')) <= RESOURCE_LINK_KEY_MAX_BYTES:
            item["resource_link"] = {"S": resource_link}

        try:
            self.client.put_item(
                TableName=self.table_name,
                Item=item
            )
        except Exception as e:
            # 异步写入失败不应影响主流程，记录即可
            logger.error("AWS DynamoDB 异步写入记录失败 (%s): %s", url, e)
            # FIX 2.3: 本地缓存已提前标记，写入失败必须进入补偿队列，
            # 否则进程重启后缓存丢失且 DynamoDB 无记录，导致重复入库。
            with self._lock:
                self._failed_write_seq += 1
                self._failed_writes.append((self._failed_write_seq, url, resource_link))

    def _start_bloom_save_timer(self):
        """启动定时保存 Bloom Filter 的后台定时器"""
        def _timer_loop():
            while not self._bloom_stop_event.wait(self._bloom_save_interval):
                self._save_bloom_filter()
                self._retry_failed_writes()

        self._bloom_save_timer = threading.Thread(
            target=_timer_loop, daemon=True, name="bloom-save-timer"
        )
        self._bloom_save_timer.start()

    def _save_bloom_filter(self):
        """将 Bloom Filter 保存到本地文件（如果有关联变更）"""
        if not self._bloom_dirty:
            return
        self._save_bloom_filter_sync()

    def _save_bloom_filter_sync(self):
        """同步保存 Bloom Filter 到本地文件（带锁）"""
        try:
            with self._lock:
                self._url_bloom.save(self._bloom_cache_path)
                self._bloom_dirty = False
                self._bloom_last_save = time.time()
        except Exception as e:
            logger.error("Bloom Filter 持久化保存失败: %s", e)

    def _retry_failed_writes(self):
        """重试异步写入失败的键（补偿队列）；成功移除，失败保留待下次重试。

        M14 修复：按唯一序号删除而非按快照值删除。原实现在重试期间若有新的
        (url, resource_link) 以相同值入队，remove(pair) 会把新入队项一并误删，
        导致本地缓存已标记但 DynamoDB 永久缺失。序号单调递增，可精确区分。
        """
        with self._lock:
            pending = list(self._failed_writes)
        if not pending:
            return
        remaining_seqs = set()
        for seq, url, resource_link in pending:
            try:
                item = {"url": {"S": url}}
                if resource_link and len(resource_link.encode('utf-8')) <= RESOURCE_LINK_KEY_MAX_BYTES:
                    item["resource_link"] = {"S": resource_link}
                self.client.put_item(TableName=self.table_name, Item=item)
            except Exception as e:
                logger.warning("DynamoDB 补偿写入仍失败 (%s): %s", url, e)
                remaining_seqs.add(seq)
        # 仅移除本次重试成功的序号；重试期间并发新增的失败项（新序号）全部保留
        succeeded_seqs = {p[0] for p in pending} - remaining_seqs
        if succeeded_seqs:
            with self._lock:
                self._failed_writes = [
                    item for item in self._failed_writes
                    if item[0] not in succeeded_seqs
                ]

    def shutdown(self):
        """在爬虫关闭时清理后台线程池并关闭 DynamoDB 客户端连接
        
        在关闭前将 Bloom Filter 持久化到本地，避免数据丢失。
        """
        # 关闭前确保 Bloom Filter 已持久化，并停止后台定时器
        self._bloom_stop_event.set()
        # M14 修复：join 定时器线程，避免它与下面的手动保存 / 补偿重试并发。
        # 不 join 时定时器可能正在写 Bloom 文件或遍历补偿队列，与 shutdown 的
        # 手动保存 / 重试形成竞态（文件截断、重复或漏重试）。
        timer = self._bloom_save_timer
        if timer is not None and timer.is_alive() and timer is not threading.current_thread():
            timer.join(timeout=30)
            if timer.is_alive():
                logger.warning("DynamoDBDeduplicationService shutdown 等待 bloom 定时器超时")
        if self._bloom_dirty:
            self._save_bloom_filter_sync()
        self._bloom_save_timer = None
        if self._executor:
            try:
                self._executor.shutdown(wait=True)
            except Exception as e:
                logger.error("DynamoDBDeduplicationService shutdown executor 异常: %s", e)
        # FIX 2.3: 关闭前尽力重试失败写入，降低缓存已标记但云端缺失的窗口
        self._retry_failed_writes()
        if self.client:
            try:
                self.client.close()
            except Exception as e:
                logger.error("DynamoDBDeduplicationService shutdown client 异常: %s", e)
