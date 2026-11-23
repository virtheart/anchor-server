from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from ipaddress import ip_address
from urllib.parse import urlparse

import boto3
from boto3.exceptions import S3UploadFailedError
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from structlog import get_logger

from app.services.storage_settings import StorageSettings

logger = get_logger(__name__)

_NOT_FOUND_CODES = {"404", "NoSuchKey", "NotFound", "NoSuchBucket"}


class ObjectStorageError(RuntimeError):
    pass


class ObjectStorageNotConfigured(ObjectStorageError):
    pass


class ObjectNotFound(ObjectStorageError):
    pass


def _build_client(config: StorageSettings) -> BaseClient:
    if not config.ready:
        raise ObjectStorageNotConfigured("对象存储未配置")
    addressing_style = "path" if config.force_path_style else "virtual"
    return boto3.client(
        "s3",
        endpoint_url=config.endpoint,
        aws_access_key_id=config.access_key,
        aws_secret_access_key=config.secret_value,
        region_name=config.region,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": addressing_style},
            connect_timeout=3,
            read_timeout=60,
            retries={"max_attempts": 2, "mode": "standard"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


def _translate_error(exc: Exception) -> ObjectStorageError:
    if isinstance(exc, ObjectStorageError):
        return exc
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code in _NOT_FOUND_CODES:
            return ObjectNotFound("对象不存在")
    logger.warning("对象存储请求失败", error=type(exc).__name__, detail=str(exc)[:300])
    return ObjectStorageError("对象存储请求失败")


async def _run(func, *args, **kwargs):
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    except (BotoCoreError, ClientError, S3UploadFailedError, OSError) as exc:
        raise _translate_error(exc) from exc


async def ping_bucket(config: StorageSettings) -> None:
    client = _build_client(config)
    try:
        await _run(client.head_bucket, Bucket=config.bucket)
    finally:
        client.close()


async def bucket_is_private(config: StorageSettings) -> bool | None:
    client = _build_client(config)
    try:
        acl = await _run(client.get_bucket_acl, Bucket=config.bucket)
    except ObjectStorageError:
        return None
    except BotoCoreError:
        return None
    finally:
        client.close()
    for grant in acl.get("Grants", []):
        grantee = grant.get("Grantee", {})
        uri = str(grantee.get("URI", ""))
        if uri.endswith("/AllUsers") or uri.endswith("/AuthenticatedUsers"):
            return False
    return True


async def put_object(
    config: StorageSettings,
    key: str,
    data: bytes,
    *,
    content_type: str,
    cache_control: str | None = None,
) -> None:
    client = _build_client(config)
    params: dict[str, object] = {
        "Bucket": config.bucket,
        "Key": key,
        "Body": data,
        "ContentType": content_type,
    }
    if cache_control:
        params["CacheControl"] = cache_control
    try:
        await _run(client.put_object, **params)
    finally:
        client.close()


async def upload_fileobj(
    config: StorageSettings,
    key: str,
    fileobj,
    *,
    content_type: str,
    cache_control: str | None = None,
) -> None:
    """流式上传大文件（安装包），避免整包读进内存。"""
    client = _build_client(config)
    extra: dict[str, object] = {"ContentType": content_type}
    if cache_control:
        extra["CacheControl"] = cache_control
    try:
        await _run(client.upload_fileobj, fileobj, config.bucket, key, ExtraArgs=extra)
    finally:
        client.close()


async def head_object(config: StorageSettings, key: str) -> dict[str, object]:
    client = _build_client(config)
    try:
        meta = await _run(client.head_object, Bucket=config.bucket, Key=key)
    finally:
        client.close()
    return {
        "content_type": str(meta.get("ContentType") or "application/octet-stream"),
        "content_length": int(meta.get("ContentLength") or 0),
        "metadata": {
            str(key): str(value) for key, value in (meta.get("Metadata") or {}).items()
        },
    }


async def delete_object(config: StorageSettings, key: str) -> None:
    client = _build_client(config)
    try:
        await _run(client.delete_object, Bucket=config.bucket, Key=key)
    finally:
        client.close()


async def object_exists(config: StorageSettings, key: str) -> bool:
    client = _build_client(config)
    try:
        await _run(client.head_object, Bucket=config.bucket, Key=key)
        return True
    except ObjectNotFound:
        return False
    finally:
        client.close()


def presigned_get_url(config: StorageSettings, key: str) -> str:
    client = _build_client(config)
    try:
        return client.generate_presigned_url(
            "get_object",
            Params={"Bucket": config.bucket, "Key": key},
            ExpiresIn=config.signed_url_ttl_seconds,
        )
    except (BotoCoreError, ClientError) as exc:
        raise _translate_error(exc) from exc
    finally:
        client.close()


def presign_put_url(
    config: StorageSettings,
    key: str,
    *,
    content_type: str,
    metadata: dict[str, str] | None = None,
    expires_in: int = 1800,
) -> str:
    """生成浏览器直传用的预签名 PUT 地址。

    浏览器必须原样带上 content-type 与 x-amz-meta-* 请求头，否则签名校验失败。
    """
    client = _build_client(config)
    params: dict[str, object] = {
        "Bucket": config.bucket,
        "Key": key,
        "ContentType": content_type,
    }
    if metadata:
        params["Metadata"] = metadata
    try:
        return client.generate_presigned_url(
            "put_object", Params=params, ExpiresIn=expires_in
        )
    except (BotoCoreError, ClientError) as exc:
        raise _translate_error(exc) from exc
    finally:
        client.close()


_PRIVATE_HOST_SUFFIXES = (".local", ".internal", ".localdomain")


def is_public_endpoint(endpoint: str) -> bool:
    """判断存储地址是否浏览器可访问（排除本机与内网地址）。"""
    host = (urlparse(endpoint or "").hostname or "").lower()
    if not host or host == "localhost" or host.endswith(_PRIVATE_HOST_SUFFIXES):
        return False
    try:
        return ip_address(host).is_global
    except ValueError:
        return True


def presign_download_url(
    config: StorageSettings,
    key: str,
    *,
    file_name: str,
    content_type: str,
    expires_in: int,
) -> str:
    """生成浏览器直接下载用的预签名 GET 地址。"""
    client = _build_client(config)
    safe_name = (file_name or "download").replace('"', "")
    try:
        return client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": config.bucket,
                "Key": key,
                "ResponseContentType": content_type,
                "ResponseContentDisposition": f'attachment; filename="{safe_name}"',
            },
            ExpiresIn=expires_in,
        )
    except (BotoCoreError, ClientError) as exc:
        raise _translate_error(exc) from exc
    finally:
        client.close()


async def iter_object(
    config: StorageSettings, key: str, chunk_size: int = 256 * 1024
) -> AsyncIterator[bytes]:
    client = _build_client(config)
    try:
        response = await _run(client.get_object, Bucket=config.bucket, Key=key)
    except Exception:
        client.close()
        raise
    body = response["Body"]
    try:
        while True:
            chunk = await asyncio.to_thread(body.read, chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        await asyncio.to_thread(body.close)
        client.close()
