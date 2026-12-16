#!/usr/bin/env python3
"""更新管理端内置的 IEEE 官方 OUI 厂商库。

默认从 IEEE 官方 Registry 下载 CSV，合并 MA-L / MA-M / MA-S / IAB，
生成 app/assets/ieee_oui.tsv.gz 供离线查询。CID 不用于 EUI-48 MAC 地址，
因此不纳入 MAC 厂商库。
"""
from __future__ import annotations

import argparse
import csv
import gzip
import io
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SOURCES = {
    "oui.csv": ("MA-L", "https://standards-oui.ieee.org/oui/oui.csv"),
    "mam.csv": ("MA-M", "https://standards-oui.ieee.org/oui28/mam.csv"),
    "oui36.csv": ("MA-S", "https://standards-oui.ieee.org/oui36/oui36.csv"),
    "iab.csv": ("IAB", "https://standards-oui.ieee.org/iab/iab.csv"),
}
EXPECTED_LENGTHS = {"MA-L": 6, "MA-M": 7, "MA-S": 9, "IAB": 9}


def clean_org(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


def collect_entries(sources: list[tuple[str, str, bytes]]) -> dict[str, str]:
    entries: dict[str, str] = {}
    for registry, _url, raw in sources:
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        count = 0
        for row in reader:
            assignment = re.sub(r"[^0-9A-Fa-f]", "", row.get("Assignment") or "").upper()
            org = clean_org(row.get("Organization Name") or "")
            if not org or len(assignment) != EXPECTED_LENGTHS[registry]:
                continue
            entries[assignment] = org
            count += 1
        print(f"  {registry}: {count} 条")
    return entries


def main() -> None:
    default_out = Path(__file__).resolve().parent.parent / "app" / "assets" / "ieee_oui.tsv.gz"
    parser = argparse.ArgumentParser(description="生成内置 IEEE OUI 厂商库")
    parser.add_argument("--source-dir", type=Path, help="使用本地已下载的 IEEE CSV 目录（离线更新）")
    parser.add_argument("--output", type=Path, default=default_out)
    args = parser.parse_args()

    loaded: list[tuple[str, str, bytes]] = []
    for filename, (registry, url) in SOURCES.items():
        if args.source_dir:
            path = args.source_dir / filename
            raw = path.read_bytes()
            print(f"读取本地 {filename}（{len(raw):,} 字节）")
        else:
            print(f"下载 {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "opmanager-oui-updater/1.0"})
            with urllib.request.urlopen(req, timeout=90) as resp:
                raw = resp.read()
        loaded.append((registry, url, raw))

    print("解析 IEEE 注册表：")
    entries = collect_entries(loaded)
    if not entries:
        raise SystemExit("未解析到任何 OUI 记录")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with args.output.open("wb") as raw_out:
        with gzip.GzipFile(filename="ieee_oui.tsv", mode="wb", fileobj=raw_out, mtime=0) as gz:
            lines = [
                "# IEEE Registration Authority OUI snapshot\n",
                f"# generated={generated}\n",
                "# sources=" + ";".join(url for _r, url, _raw in loaded) + "\n",
                "prefix\torganization\n",
            ]
            lines.extend(f"{prefix}\t{entries[prefix]}\n" for prefix in sorted(entries))
            gz.write("".join(lines).encode("utf-8"))
    print(f"已生成 {args.output}（{args.output.stat().st_size:,} 字节，{len(entries)} 条）")


if __name__ == "__main__":
    main()