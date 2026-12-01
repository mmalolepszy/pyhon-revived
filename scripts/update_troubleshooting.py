"""Download the hOn troubleshooting lists into pyhon/troubleshooting.json.

pyhon decodes the ``errors`` attribute with these lists (see
``pyhon.troubleshooting``) and makes no request for them at setup. Run this
script when hOn adds error codes, from the repository root:

    HON_EMAIL=... HON_PASSWORD=... python -m scripts.update_troubleshooting

Without the environment variables it asks for the login. It requests
``GET /config/v1/troubleshooting/list`` once per appliance type, without brand
and for every brand, and keeps only the fields pyhon reads. The lists hold no
account data; review the diff before committing the file.
"""

import argparse
import asyncio
import getpass
import json
import os
from pathlib import Path
from typing import Any, Dict, List

from pyhon import HonAPI
from pyhon.troubleshooting import DATA_FILE, compact_entries

TYPES = ["DW", "OV", "REF", "TD", "WC", "WD", "WH", "WM"]
BRANDS = ["haier", "candy", "hoover"]
TARGET = Path(__file__).resolve().parent.parent / "pyhon" / DATA_FILE
META = {
    "source": "GET /config/v1/troubleshooting/list",
    "generator": "scripts/update_troubleshooting.py",
    "note": "Generated file, do not edit by hand. "
    'Keys: appliance type, then brand ("" = without brand).',
}


async def download(
    email: str, password: str, types: List[str], brands: List[str]
) -> Dict[str, Any]:
    """Request the lists and return the content of the data file."""
    data: Dict[str, Any] = {"_meta": META}
    async with HonAPI(email, password) as api:
        for appliance_type in types:
            lists: Dict[str, List[Dict[str, Any]]] = {}
            for brand in ["", *brands]:
                entries = await api.load_troubleshooting(appliance_type, brand)
                if compact := compact_entries(entries):
                    lists[brand.lower()] = compact
            if lists:
                data[appliance_type.upper()] = lists
    return data


def write(data: Dict[str, Any], target: Path) -> int:
    """Write the file with sorted keys (stable diffs); return the entry count."""
    text = json.dumps(data, indent=4, sort_keys=True, ensure_ascii=False) + "\n"
    target.write_text(text, encoding="utf-8")
    return sum(
        len(entries)
        for key, lists in data.items()
        if not key.startswith("_")
        for entries in lists.values()
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Update pyhon/troubleshooting.json")
    parser.add_argument("--types", nargs="+", default=TYPES, help="appliance types")
    parser.add_argument("--brands", nargs="+", default=BRANDS, help="brands")
    parser.add_argument("--output", type=Path, default=TARGET, help="target file")
    args = parser.parse_args()
    email = os.environ.get("HON_EMAIL") or input("hOn e-mail: ")
    password = os.environ.get("HON_PASSWORD") or getpass.getpass("hOn password: ")
    data = asyncio.run(download(email, password, args.types, args.brands))
    count = write(data, args.output)
    print(f"{args.output}: {count} entries for {len(data) - 1} appliance types")


if __name__ == "__main__":
    main()
