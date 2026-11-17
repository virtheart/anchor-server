import aio_pika

from app.core.config import settings


async def ping_rabbitmq() -> None:
    connection = await aio_pika.connect_robust(settings.rabbitmq_url, timeout=3)
    await connection.close()
