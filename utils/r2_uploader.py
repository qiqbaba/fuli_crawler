import os
import time
import random
import boto3
from botocore.exceptions import ClientError
from utils.logger import get_logger

logger = get_logger(__name__)


class R2Uploader:
    """
    Cloudflare R2 文件上传工具（通过 S3 兼容接口）。
    上传成功后会删除本地临时文件。
    """

    # 上传重试参数：网络抖动/临时 5xx 用指数退避重试，4xx（除 408/429）不重试
    MAX_UPLOAD_ATTEMPTS = 3
    RETRY_BACKOFF_BASE = 0.5

    def __init__(self, endpoint_url, access_key_id, secret_access_key, bucket_name):
        from botocore.config import Config
        # 构造前校验凭证：缺项时立即抛出，避免延迟到首次上传才失败
        required = {
            "endpoint_url": endpoint_url,
            "access_key_id": access_key_id,
            "secret_access_key": secret_access_key,
            "bucket_name": bucket_name,
        }
        missing = [k for k, v in required.items() if not v]
        if missing:
            raise ValueError("R2Uploader 缺少必要凭证/配置: " + ", ".join(missing))

        self.bucket_name = bucket_name
        self.s3 = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            region_name="auto",  # R2 固定使用 auto
            config=Config(
                s3={'addressing_style': 'path'},
                # M24：boto3 内置重试与 upload_pdf 外层循环只保留一层。
                # 这里关闭 SDK 内置重试（max_attempts=1），统一由外层循环做指数退避，
                # 避免实际尝试次数叠加（3×3=9 次）放大超时/限流。
                retries={'max_attempts': 1, 'mode': 'standard'},
            ),
        )
        logger.info("R2Uploader 已初始化，Bucket: %s", bucket_name)

    def upload_pdf(self, local_path: str, remote_key: str) -> str:
        """
        上传 PDF 文件到 R2。

        Args:
            local_path: 本地文件路径（如 /tmp/pdf/2025/xxx.pdf）
            remote_key: R2 对象 Key（如 pdf/2025/xxx.pdf）

        Returns:
            上传成功时返回 remote_key；失败时返回空字符串。
        """
        if not os.path.exists(local_path):
            logger.error("[-] R2 上传失败：本地文件不存在: %s", local_path)
            return ""

        last_error = None
        for attempt in range(1, self.MAX_UPLOAD_ATTEMPTS + 1):
            try:
                self.s3.upload_file(
                    local_path,
                    self.bucket_name,
                    remote_key,
                    ExtraArgs={"ContentType": "application/pdf"},
                )

                try:
                    os.remove(local_path)
                except OSError as e:
                    logger.warning("[-] 删除本地临时文件失败（不影响主流程）: %s", e)

                return remote_key

            except ClientError as e:
                last_error = e
                error_info = e.response.get("Error", {}) if isinstance(e.response, dict) else {}
                status = e.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) if isinstance(e.response, dict) else 0
                # 明确的 4xx（除 408 请求超时 / 429 限流）重试无意义，直接失败
                if isinstance(status, int) and 400 <= status < 500 and status not in (408, 429):
                    logger.error(
                        "[-] R2 上传失败（不可重试，Code=%s, HTTP=%s）: %s",
                        error_info.get("Code", ""), status, e,
                    )
                    return ""
            except Exception as e:
                last_error = e

            if attempt < self.MAX_UPLOAD_ATTEMPTS:
                # 指数退避 + 随机抖动，避免并发重试同时打到 R2
                delay = self.RETRY_BACKOFF_BASE * (2 ** (attempt - 1)) + random.uniform(0, 0.2)
                logger.warning(
                    "[-] R2 上传第 %s/%s 次失败（%s），%.2fs 后重试: %s",
                    attempt, self.MAX_UPLOAD_ATTEMPTS,
                    type(last_error).__name__, delay, last_error,
                )
                time.sleep(delay)

        logger.error("[-] R2 上传失败（已重试 %s 次）: %s", self.MAX_UPLOAD_ATTEMPTS, last_error)
        return ""


def get_r2_uploader():
    """
    从环境变量读取配置，创建并返回 R2Uploader 实例。
    若环境变量未配置，返回 None。
    """
    from config import (
        R2_ENDPOINT_URL,
        R2_ACCESS_KEY_ID,
        R2_SECRET_ACCESS_KEY,
        R2_BUCKET_NAME,
        use_r2,
    )

    if not use_r2():
        return None

    # 构造前校验：缺凭证时立即返回 None 并给出明确日志，
    # 不再让上传器带病构造、首次上传才失败。
    required = {
        "R2_ENDPOINT_URL": R2_ENDPOINT_URL,
        "R2_ACCESS_KEY_ID": R2_ACCESS_KEY_ID,
        "R2_SECRET_ACCESS_KEY": R2_SECRET_ACCESS_KEY,
        "R2_BUCKET_NAME": R2_BUCKET_NAME,
    }
    missing = [key for key, value in required.items() if not value]
    if missing:
        logger.warning(
            "R2 已启用但配置不完整，跳过 R2 上传器初始化，缺失项: %s",
            ", ".join(missing),
        )
        return None

    return R2Uploader(
        endpoint_url=R2_ENDPOINT_URL,
        access_key_id=R2_ACCESS_KEY_ID,
        secret_access_key=R2_SECRET_ACCESS_KEY,
        bucket_name=R2_BUCKET_NAME,
    )
