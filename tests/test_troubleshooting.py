"""Tests for pyhon.troubleshooting (no network: the lists are bundled with pyhon)."""

import asyncio
import importlib.util
import json
from importlib import resources
from pathlib import Path
from typing import Any, Dict, List

import pytest

from pyhon import troubleshooting
from pyhon.appliance import HonAppliance
from pyhon.connection.api import TestAPI as FakeAPI
from pyhon.troubleshooting import (
    HonError,
    code_from_title,
    compact_entries,
    conflicting_codes,
    decode_errors,
    error_bits,
    translate,
    troubleshooting_entries,
)

# Excerpt of GET /config/v1/troubleshooting/list?applianceType=WM&brand=haier
ENTRIES = [
    {
        "errorCode": "8000000000000",
        "title": "TROUBLESHOOTING:HAIER:WM.959.E4:TITLE",
        "steps": [
            {"title": "TROUBLESHOOTING:HAIER:WM.959.E4:STEP_01:DESCRIPTION"},
            {"title": "TROUBLESHOOTING:HAIER:WM.959.E4:STEP_02:DESCRIPTION"},
        ],
    },
    {
        "errorCode": "100000000000",
        "title": "TROUBLESHOOTING:HAIER:WM.959.E2:TITLE",
        "steps": [],
    },
    {
        "errorCode": "400000000000000",
        "title": "TROUBLESHOOTING:HAIER:WM.959.UNB:TITLE",
    },
    {
        "errorCode": "03",
        "platform": "chg",
        "userErrorCode": "E03",
        "title": "TROUBLESHOOTING:CANDY:WM.GENERAL.E03:TITLE",
    },
]


def test_no_error_values() -> None:
    for raw in ("", "0", "00", "000000000000", None, 0):
        assert decode_errors(raw, ENTRIES) == []


def test_single_bit_is_resolved() -> None:
    errors = decode_errors("8000000000000", ENTRIES)
    assert [error.code for error in errors] == ["E4"]
    assert errors[0].raw == "8000000000000"
    assert errors[0].title_key == "TROUBLESHOOTING:HAIER:WM.959.E4:TITLE"
    assert len(errors[0].steps) == 2
    assert str(errors[0]) == "E4"


def test_multiple_bits_are_all_reported() -> None:
    errors = decode_errors("8100000000000", ENTRIES)
    assert [error.code for error in errors] == ["E2", "E4"]


def test_unknown_bit_falls_back_to_bit_number() -> None:
    errors = decode_errors("8000000000000", [])
    assert [error.code for error in errors] == ["bit51"]
    assert errors[0].title_key == ""


def test_candy_platform_code_is_matched_as_a_whole() -> None:
    assert [error.code for error in decode_errors("03", ENTRIES)] == ["E03"]
    assert [error.code for error in decode_errors("3", ENTRIES)] == ["E03"]


def test_garbage_is_returned_verbatim() -> None:
    errors = decode_errors("xyz", ENTRIES)
    assert errors == [HonError(code="xyz", raw="xyz")]
    # no hex value, so not "no error" either (the cloud sends "00")
    assert decode_errors("null", ENTRIES) == [HonError(code="null", raw="null")]
    # int() accepts a sign; a negative value must not loop forever
    assert decode_errors("-8", ENTRIES) == [HonError(code="-8", raw="-8")]


def test_error_bits() -> None:
    assert error_bits("8100000000000") == ["100000000000", "8000000000000"]
    assert not error_bits("00")
    assert not error_bits("nope")
    assert not error_bits("-1")


def test_conflicting_codes() -> None:
    entries = [
        *ENTRIES,
        {
            "errorCode": "8000000000000",
            "title": "TROUBLESHOOTING:HAIER:WM.1234.F4:TITLE",
        },
        {
            "errorCode": "100000000000",
            "title": "TROUBLESHOOTING:HAIER:WM.1234.E2:TITLE",
        },
    ]
    assert conflicting_codes(entries) == {"8000000000000": "E4/F4"}
    assert not conflicting_codes(ENTRIES)


def test_entry_with_user_error_code_wins_over_same_title() -> None:
    # TD 959: the same title twice, once without userErrorCode
    title = "TROUBLESHOOTING:HAIER:TD.959.10000:TITLE"
    entries = [
        {"errorCode": "10000", "title": title},
        {"errorCode": "10000", "userErrorCode": "F7", "title": title},
        {"errorCode": "01", "title": "TROUBLESHOOTING:HAIER:TD.959.E3:TITLE"},
        {
            "errorCode": "01",
            "userErrorCode": "E03",
            "title": "TROUBLESHOOTING:HAIER:TD.959.E3:TITLE",
        },
    ]
    assert [error.code for error in decode_errors("10000", entries)] == ["F7"]
    assert [error.code for error in decode_errors("01", entries)] == ["E03"]
    assert not conflicting_codes(entries)
    assert [entry.get("userErrorCode") for entry in compact_entries(entries)] == [
        "E03",
        "F7",
    ]


def test_different_display_codes_are_joined() -> None:
    entries = [
        {
            "errorCode": "02",
            "userErrorCode": "E05",
            "title": "TROUBLESHOOTING:HAIER:TD.959.E05:TITLE",
        },
        {
            "errorCode": "02",
            "userErrorCode": "F31",
            "title": "TROUBLESHOOTING:HAIER:TD.1234.F31:TITLE",
        },
        {
            "errorCode": "02",
            "userErrorCode": "E05",
            "title": "TROUBLESHOOTING:HAIER:TD.777.E05:TITLE",
        },
    ]
    compact = compact_entries(entries)
    assert compact == [
        {
            "errorCode": "02",
            "userErrorCode": "E05/F31",
            "title": "TROUBLESHOOTING:HAIER:TD.959.E05:TITLE",
        }
    ]
    assert compact_entries(compact) == compact
    assert [error.code for error in decode_errors("02", entries)] == ["E05/F31"]
    assert conflicting_codes(entries) == {"02": "E05/F31"}
    assert conflicting_codes(compact) == {"02": "E05/F31"}


def test_codes_without_user_error_code_are_not_joined_to_display_codes() -> None:
    # TD/hoover 1000: an entry without userErrorCode next to the display code
    entries = [
        {"errorCode": "1000", "title": "TROUBLESHOOTING:GENERAL:TD.959.E20000:TITLE"},
        {
            "errorCode": "1000",
            "userErrorCode": "E21",
            "title": "TROUBLESHOOTING:GENERAL:TD.GENERAL.E21:TITLE",
        },
    ]
    assert [error.code for error in decode_errors("1000", entries)] == ["E21"]
    assert compact_entries(entries) == [
        {
            "errorCode": "1000",
            "userErrorCode": "E21",
            "title": "TROUBLESHOOTING:GENERAL:TD.GENERAL.E21:TITLE",
        }
    ]
    assert not conflicting_codes(entries)


def test_code_from_title() -> None:
    assert code_from_title("TROUBLESHOOTING:HAIER:WM.959.E4A:TITLE") == "E4A"
    assert code_from_title("TROUBLESHOOTING:GENERAL:WM.GENERAL.E61:TITLE") == "E61"
    assert code_from_title("no title key") == ""


def test_translate_nested_keys() -> None:
    translations = {
        "TROUBLESHOOTING:HAIER:WM": {"959": {"E4:TITLE": "E4 - Water inlet error"}}
    }
    key = "TROUBLESHOOTING:HAIER:WM.959.E4:TITLE"
    assert translate(translations, key) == "E4 - Water inlet error"
    assert translate(translations, "TROUBLESHOOTING:HAIER:WM.959.E5:TITLE") == ""
    assert translate({}, key) == ""


def test_compact_entries_keep_what_decoding_reads() -> None:
    raw = [
        {**ENTRIES[0], "image": "e4.png", "id": 7},
        {"errorCode": ""},
        "x",
        ENTRIES[0],
    ]
    compact = compact_entries(raw)
    assert compact == [
        {
            "errorCode": "8000000000000",
            "title": "TROUBLESHOOTING:HAIER:WM.959.E4:TITLE",
            "steps": [
                {"title": "TROUBLESHOOTING:HAIER:WM.959.E4:STEP_01:DESCRIPTION"},
                {"title": "TROUBLESHOOTING:HAIER:WM.959.E4:STEP_02:DESCRIPTION"},
            ],
        }
    ]
    assert [error.code for error in decode_errors("8000000000000", compact)] == ["E4"]
    assert [entry["errorCode"] for entry in compact_entries(ENTRIES)] == [
        "03",
        "100000000000",
        "400000000000000",
        "8000000000000",
    ]


def test_bundled_file_is_in_compact_form() -> None:
    text = (
        resources.files("pyhon").joinpath(troubleshooting.DATA_FILE).read_text("utf-8")
    )
    data = json.loads(text)
    assert isinstance(data, dict)
    for appliance_type, lists in data.items():
        if appliance_type.startswith("_"):
            continue
        assert appliance_type == appliance_type.upper()
        for brand, entries in lists.items():
            assert brand == brand.lower()
            assert entries == compact_entries(entries)


def test_entries_by_type_and_brand(monkeypatch: pytest.MonkeyPatch) -> None:
    bundled = {"WM": {"haier": ENTRIES[:3], "": ENTRIES[3:]}}
    monkeypatch.setattr(troubleshooting, "_BUNDLED", bundled)
    assert troubleshooting_entries("wm", "Haier") == ENTRIES[:3]
    assert troubleshooting_entries("WM", "hoover") == ENTRIES[3:]
    assert not troubleshooting_entries("TD", "haier")


def _appliance_with_errors(tmp_path: Path, raw: str) -> HonAppliance:
    data = tmp_path / "wm_1"
    data.mkdir()
    errors = {"errors": {"parNewVal": raw}}
    (data / "attributes.json").write_text(
        json.dumps({"shadow": {"parameters": errors}})
    )
    info = {"applianceTypeName": "WM", "applianceModelId": 1, "brand": "haier"}
    appliance = HonAppliance(FakeAPI(tmp_path), info)
    asyncio.run(appliance.load_attributes())
    return appliance


def test_appliance_errors_use_the_bundled_list(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(troubleshooting, "_BUNDLED", {"WM": {"haier": ENTRIES}})
    appliance = _appliance_with_errors(tmp_path, "8100000000000")
    assert appliance.error_codes == ["E2", "E4"]
    assert appliance.troubleshooting == ENTRIES


@pytest.mark.parametrize(
    ("raw", "codes"),
    [
        ("3e8", ["bit3", "bit5", "bit6", "bit7", "bit8", "bit9"]),
        ("8e00000", ["bit21", "bit22", "bit23", "bit27"]),
    ],
)
def test_appliance_errors_decode_the_raw_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str, codes: list[str]
) -> None:
    """Hex values that look like floats are decoded from the raw text.

    ``HonAttribute.value`` goes through ``str_to_float``, which reads ``"3e8"``
    as ``300000000.0`` and ``"8e00000"`` as ``8.0``.
    """
    monkeypatch.setattr(troubleshooting, "_BUNDLED", {})
    assert _appliance_with_errors(tmp_path, raw).error_codes == codes


def _load_update_script() -> Any:
    """Load scripts/update_troubleshooting.py by path; ``scripts`` is no package."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "update_troubleshooting.py"
    spec = importlib.util.spec_from_file_location("update_troubleshooting", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_script_skips_brand_lists_equal_to_the_general_list() -> None:
    script = _load_update_script()
    general = [ENTRIES[0]]
    candy = [ENTRIES[0], ENTRIES[3]]

    class FakeApi:  # pylint: disable=too-few-public-methods
        async def load_troubleshooting(
            self, appliance_type: str, brand: str
        ) -> List[Dict[str, Any]]:
            assert appliance_type == "WM"
            return candy if brand == "candy" else general

    conflicts: Dict[str, Dict[str, str]] = {}
    failed: List[str] = []
    lists = asyncio.run(
        script._download_type(  # pylint: disable=protected-access
            FakeApi(), "WM", ["haier", "candy"], conflicts, failed
        )
    )
    assert sorted(lists) == ["", "candy"]
    assert lists["candy"] == compact_entries(candy)
    assert not conflicts and not failed
