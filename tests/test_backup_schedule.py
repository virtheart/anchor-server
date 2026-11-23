from datetime import datetime
from zoneinfo import ZoneInfo

from app.services.backups import next_backup_at

TZ = ZoneInfo("Asia/Shanghai")


def test_next_backup_before_run_time() -> None:
    now = datetime(2026, 11, 19, 1, 0, tzinfo=TZ)
    assert next_backup_at(now) == datetime(2026, 11, 19, 3, 30, tzinfo=TZ)


def test_next_backup_after_run_time() -> None:
    now = datetime(2026, 11, 19, 3, 30, tzinfo=TZ)
    assert next_backup_at(now) == datetime(2026, 11, 20, 3, 30, tzinfo=TZ)
