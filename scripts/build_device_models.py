"""把 Google Play 官方设备清单压成「机型代码 → 市场名」映射。

只在开发机 / 构建机联网执行一次，产物 `app/data/device_models.json` 随代码提交；
线上服务运行时只读这份本地文件，不访问任何外部接口（国内服务器也能用）。

用法（在 anchor-server 目录）：

    curl -sSL -o /tmp/supported_devices.csv \
        https://storage.googleapis.com/play_public/supported_devices.csv
    uv run python scripts/build_device_models.py --csv /tmp/supported_devices.csv

清单约 5.4 万行，四列是 Retail Branding / Marketing Name / Device / Model，其中
Model 对应 Android 的 `ro.product.model`（App 上报的机型代码），Marketing Name
就是我们要展示给用户的名字。按 Model 去重后约 2.5 万个代码；同一代码有多个
市场名时保留前 8 条。数据只保留 Model 与 Market Name 不同的行。

清单是 OEM 在 Google Play 注册时提交的，覆盖面比手写映射大；但国内专供机型
不一定在内，遇到了在 `app/services/devices.py` 里补少数覆盖项即可。
重复执行是幂等的。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
from pathlib import Path

DEFAULT_CSV = Path("/tmp/supported_devices.csv")
OUT = Path(__file__).resolve().parents[1] / "app" / "data" / "device_models.json"
SOURCE = "https://storage.googleapis.com/play_public/supported_devices.csv"
MAX_CANDIDATES = 8


def _decode(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def _clean(value: str | None) -> str:
    return " ".join((value or "").split())


def build(csv_path: Path) -> dict[str, object]:
    models: dict[str, list[list[str]]] = {}
    reader = csv.DictReader(io.StringIO(_decode(csv_path.read_bytes())))
    for row in reader:
        brand = _clean(row.get("Retail Branding"))
        name = _clean(row.get("Marketing Name"))
        model = _clean(row.get("Model"))
        if not model or not name or name.casefold() == model.casefold():
            continue
        entries = models.setdefault(model.upper(), [])
        candidate = [brand, name]
        if candidate not in entries and len(entries) < MAX_CANDIDATES:
            entries.append(candidate)
    return {
        "source": SOURCE,
        "updated": "2026-11-23",
        "models": models,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", type=Path, default=DEFAULT_CSV, help="Google 设备清单 CSV")
    parser.add_argument("--out", type=Path, default=OUT, help="输出 JSON")
    args = parser.parse_args()

    data = build(args.csv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    models = data["models"]
    assert isinstance(models, dict)
    size_mb = args.out.stat().st_size / 1024 / 1024
    print(f"写入 {args.out}：{len(models)} 个机型代码，{size_mb:.2f} MB")


if __name__ == "__main__":
    main()
