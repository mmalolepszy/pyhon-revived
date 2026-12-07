"""Download the hOn troubleshooting lists into pyhon/troubleshooting.json.

pyhon decodes the ``errors`` attribute with these lists (see
``pyhon.troubleshooting``) and makes no request for them at setup. Run this
script when hOn adds error codes, from the repository root:

    HON_EMAIL=... HON_PASSWORD=... python -m scripts.update_troubleshooting

Without the environment variables it asks for the login. It requests
``GET /config/v1/troubleshooting/list`` once per appliance type, without brand
and for every brand, and keeps only the fields pyhon reads. The lists hold no
account data; review the diff before committing the file.

A brand list that equals the list without brand is not stored: pyhon falls
back to that list (``troubleshooting_entries``). The script also prints every
``errorCode`` that stands for different display codes in one list (two series
use the same bit for different codes; the file joins them, e.g. ``E05/F31``)
and every request that failed (the other lists are still written, the exit
code is 1). Check both before committing.
"""

import argparse
import asyncio
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

from pyhon import HonAPI
from pyhon.troubleshooting import DATA_FILE, compact_entries, conflicting_codes

# The types pyhon has appliance modules for, plus the ones hon-revived shows an
# errors sensor for; a type the cloud has no list for is just left out.
TYPES = ["AC", "AP", "DW", "FRE", "HO", "IH", "OV", "REF", "TD", "WC", "WD", "WH", "WM"]
BRANDS = ["haier", "candy", "hoover"]
TARGET = Path(__file__).resolve().parent.parent / "pyhon" / DATA_FILE
META = {
    "source": "GET /config/v1/troubleshooting/list",
    "generator": "scripts/update_troubleshooting.py",
    "note": "Generated file, do not edit by hand. "
    'Keys: appliance type, then brand ("" = without brand).',
}


Conflicts = Dict[str, Dict[str, str]]


async def _download_type(
    api: HonAPI,
    appliance_type: str,
    brands: List[str],
    conflicts: Conflicts,
    failed: List[str],
) -> Dict[str, List[Dict[str, Any]]]:
    """The compact lists of one appliance type, without brand and per brand.

    A brand list equal to the list without brand is left out (pyhon falls back
    to that list).
    """
    lists: Dict[str, List[Dict[str, Any]]] = {}
    for brand in ["", *brands]:
        name = f"{appliance_type.upper()}/{brand.lower() or '-'}"
        try:
            entries = await api.load_troubleshooting(appliance_type, brand)
        except Exception as error:  # pylint: disable=broad-exception-caught
            failed.append(f"{name}: {error!r}")
            continue
        compact = compact_entries(entries)
        if not compact or (brand and compact == lists.get("")):
            continue
        if found := conflicting_codes(entries):
            conflicts[name] = found
        lists[brand.lower()] = compact
    return lists


async def download(
    email: str, password: str, types: List[str], brands: List[str]
) -> Tuple[Dict[str, Any], Conflicts, List[str]]:
    """Request the lists; return the file content, the conflicts and failures.

    A conflict is an ``errorCode`` that stands for different display codes in
    one list; the file joins them (``E05/F31``), and these cases are listed for
    a manual check. A request that fails is reported and skipped.
    """
    data: Dict[str, Any] = {"_meta": META}
    conflicts: Conflicts = {}
    failed: List[str] = []
    async with HonAPI(email, password) as api:
        for appliance_type in types:
            if lists := await _download_type(
                api, appliance_type, brands, conflicts, failed
            ):
                data[appliance_type.upper()] = lists
    return data, conflicts, failed


def report(conflicts: Conflicts) -> List[str]:
    """One line per conflict: ``TD/- <errorCode>: E05/F31``.

    A brand list contains the general entries of its type as well, so a
    conflict that the list without brand already shows is not repeated.
    """
    lines: List[str] = []
    for name, found in conflicts.items():
        appliance_type, _, brand = name.partition("/")
        general = conflicts.get(f"{appliance_type}/-", {}) if brand != "-" else {}
        for key, codes in found.items():
            if general.get(key) != codes:
                lines.append(f"{name} {key}: {codes}")
    return lines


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
    data, conflicts, failed = asyncio.run(
        download(email, password, args.types, args.brands)
    )
    count = write(data, args.output)
    print(f"{args.output}: {count} entries for {len(data) - 1} appliance types")
    lines = report(conflicts)
    for line in lines:
        print(f"conflict {line}", file=sys.stderr)
    for line in failed:
        print(f"failed {line}", file=sys.stderr)
    print(
        f"conflicts: {len(lines) or 'none'} (same errorCode, other display code;"
        f" codes joined), failed requests: {len(failed) or 'none'}"
    )
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
