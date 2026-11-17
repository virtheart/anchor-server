import asyncio

import boto3
from botocore.client import BaseClient
from botocore.config import Config

from app.core.config import settings


def _build_client() -> BaseClient:
    addressing_style = "path" if settings.s3_force_path_style else "virtual"
    return boto3.client(
        "s3",
        endpoint_url=settings.s3_endpoint,
        aws_access_key_id=settings.s3_access_key,
        aws_secret_access_key=settings.s3_secret_key,
        region_name=settings.s3_region,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": addressing_style},
            connect_timeout=3,
            read_timeout=5,
            retries={"max_attempts": 1, "mode": "standard"},
        ),
    )


async def ping_s3() -> None:
    client = _build_client()
    try:
        await asyncio.to_thread(client.head_bucket, Bucket=settings.s3_bucket)
    finally:
        client.close()
