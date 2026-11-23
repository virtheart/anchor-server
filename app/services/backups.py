import asyncio
import logging
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy.engine import make_url

from app.core.config import settings

logger = logging.getLogger(__name__)

BACKUP_TIMEOUT_SECONDS = 180
BACKUP_KEEP_DAYS = 14
BACKUP_HOUR = 3
BACKUP_MINUTE = 30
BACKUP_TZ = ZoneInfo("Asia/Shanghai")


def backup_directory() -> Path:
    return Path(settings.ops_backup_dir).expanduser().resolve()


def list_backups(limit: int = 20) -> dict[str, object]:
    directory = backup_directory()
    if not directory.is_dir():
        return {"available": False, "directory": str(directory), "items": []}
    items: list[dict[str, object]] = []
    for path in directory.glob("anchor-*.dump"):
        if not path.is_file():
            continue
        stat = path.stat()
        items.append(
            {
                "name": path.name,
                "size_bytes": stat.st_size,
                "created_at": datetime.fromtimestamp(stat.st_mtime, UTC),
            }
        )
    items.sort(key=lambda item: item["created_at"], reverse=True)
    return {
        "available": True,
        "directory": str(directory),
        "items": items[:limit],
    }


def latest_backup_at() -> datetime | None:
    backups = list_backups(limit=1)
    items = backups["items"]
    if not items:
        return None
    return items[0]["created_at"]  # type: ignore[return-value]


def _backup_script() -> Path | None:
    script = Path(settings.ops_backup_script).expanduser().resolve()
    return script if script.is_file() else None


def _prune_backups(directory: Path) -> None:
    cutoff = datetime.now(UTC) - timedelta(days=BACKUP_KEEP_DAYS)
    for path in directory.glob("anchor-*.dump"):
        if path.is_file() and datetime.fromtimestamp(path.stat().st_mtime, UTC) < cutoff:
            path.unlink(missing_ok=True)


def _database_connection() -> dict[str, str] | None:
    try:
        url = make_url(settings.database_url)
    except Exception:
        return None
    if not url.host or not url.username or not url.database:
        return None
    return {
        "host": url.host,
        "port": str(url.port or 5432),
        "user": url.username,
        "password": url.password or "",
        "database": url.database,
    }


async def _run_container_backup() -> tuple[bool, str]:
    """容器内直接 pg_dump 到备份目录（生产环境没有宿主机脚本）。"""
    binary = shutil.which("pg_dump")
    if binary is None:
        return False, "备份脚本不存在，且容器内没有 pg_dump"
    conn = _database_connection()
    if conn is None:
        return False, "数据库连接串缺少必要信息"

    directory = backup_directory()
    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = directory / f"anchor-{stamp}.dump"
    env = {**os.environ, "PGPASSWORD": conn["password"]}

    try:
        with target.open("wb") as out:
            process = await asyncio.create_subprocess_exec(
                binary,
                "-h",
                conn["host"],
                "-p",
                conn["port"],
                "-U",
                conn["user"],
                "-d",
                conn["database"],
                "-Fc",
                stdout=out,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            try:
                _, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=BACKUP_TIMEOUT_SECONDS
                )
            except TimeoutError:
                process.kill()
                await process.wait()
                target.unlink(missing_ok=True)
                return False, "备份超时，请查看服务端日志"
    except OSError as exc:
        target.unlink(missing_ok=True)
        return False, f"无法执行备份：{exc}"

    if process.returncode != 0:
        detail = (stderr or b"").decode(errors="replace").strip()
        target.unlink(missing_ok=True)
        return False, (detail or "备份失败")[:300]

    await asyncio.to_thread(_prune_backups, directory)
    size_mb = target.stat().st_size / (1024 * 1024)
    return True, f"备份完成：{target.name} ({size_mb:.1f} MB)"


async def run_backup() -> tuple[bool, str]:
    """执行固定的备份脚本；不接受外部参数。容器内没有脚本时改用 pg_dump。"""
    script = await asyncio.to_thread(_backup_script)
    if script is None:
        return await _run_container_backup()
    try:
        process = await asyncio.create_subprocess_exec(
            str(script),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=BACKUP_TIMEOUT_SECONDS
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            return False, "备份超时，请查看服务端日志"
    except OSError as exc:
        return False, f"无法启动备份：{exc}"

    message = (stdout or b"").decode(errors="replace").strip()
    if process.returncode != 0:
        detail = (stderr or b"").decode(errors="replace").strip()
        return False, (detail or message or "备份失败")[:300]
    return True, message or "备份完成"


def next_backup_at(now: datetime) -> datetime:
    """计算下一次备份时间：每天 03:30（Asia/Shanghai）。"""
    run_at = now.replace(
        hour=BACKUP_HOUR, minute=BACKUP_MINUTE, second=0, microsecond=0
    )
    if run_at <= now:
        run_at += timedelta(days=1)
    return run_at


async def _maybe_catch_up() -> None:
    """启动时若超过 24 小时没有备份，先补一次，避免等待到凌晨。"""
    latest = await asyncio.to_thread(latest_backup_at)
    if latest is not None and datetime.now(UTC) - latest <= timedelta(hours=24):
        return
    ok, message = await run_backup()
    if ok:
        logger.info("启动补齐备份完成：%s", message)
    else:
        logger.warning("启动补齐备份失败：%s", message)


async def run_backup_scheduler(stop_event: asyncio.Event) -> None:
    """内置每日备份，生产环境不再依赖宿主机 cron。"""
    try:
        await _maybe_catch_up()
    except Exception:
        logger.exception("启动补齐备份异常")
    while not stop_event.is_set():
        now = datetime.now(BACKUP_TZ)
        delay = (next_backup_at(now) - now).total_seconds()
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
            return
        except TimeoutError:
            pass
        try:
            ok, message = await run_backup()
            if ok:
                logger.info("自动备份完成：%s", message)
            else:
                logger.warning("自动备份失败：%s", message)
        except Exception:
            logger.exception("自动备份异常")
