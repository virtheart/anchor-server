import asyncio
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import settings

BACKUP_TIMEOUT_SECONDS = 180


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


async def run_backup() -> tuple[bool, str]:
    """执行固定的备份脚本；不接受外部参数。"""
    script = await asyncio.to_thread(_backup_script)
    if script is None:
        return False, "备份脚本不存在"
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
