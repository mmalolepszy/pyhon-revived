"""Decode the ``errors`` attribute of hOn appliances into error codes.

The cloud reports appliance errors in the ``errors`` parameter as a
hexadecimal bit field (e.g. ``"8000000000000"`` = bit 51 set, ``"00"`` = no
error). The hOn app resolves it through ``GET /config/v1/troubleshooting/list``
(see :meth:`pyhon.HonAPI.load_troubleshooting`): every entry carries an
``errorCode`` that is either a hex value with exactly one bit set (Haier
platform) or a plain two digit code (Candy platform, ``platform: chg``), and a
``title`` that is a translation key such as
``TROUBLESHOOTING:HAIER:WM.959.E4:TITLE`` whose last segment is the code shown
on the appliance display (``E4``).

pyhon bundles these lists in ``troubleshooting.json`` (next to this module),
keyed by appliance type and brand, so decoding makes no request to the cloud.
``scripts/update_troubleshooting.py`` regenerates the file when hOn adds codes.
"""

import json
import re
from dataclasses import dataclass, field
from importlib import resources
from typing import Any, Dict, Iterable, List, Optional

DATA_FILE = "troubleshooting.json"
_TITLE_CODE = re.compile(r"\.([A-Za-z0-9_]+):TITLE$")
_KEEP_FIELDS = ("errorCode", "userErrorCode", "platform", "title")


@dataclass
class HonError:
    """One active appliance error."""

    code: str
    """Code as shown on the appliance display, e.g. ``E4`` (or ``bit51`` when
    the cloud has no entry for the bit)."""
    raw: str
    """Hex value of the single bit (or the plain code for Candy platforms)."""
    title_key: str = ""
    """Translation key of the title (``TROUBLESHOOTING:...:TITLE``)."""
    steps: List[str] = field(default_factory=list)
    """Translation keys of the suggested steps."""

    def __str__(self) -> str:
        return self.code


def _is_no_error(value: str) -> bool:
    """True for an empty value and for every hex value that is zero.

    The cloud sends ``"00"``, but a longer run of zeros such as
    ``"000000000000"`` means no error as well.
    """
    if not value:
        return True
    try:
        return int(value, 16) == 0
    except ValueError:
        return False


def code_from_title(title: str) -> str:
    """``TROUBLESHOOTING:HAIER:WM.959.E4:TITLE`` -> ``E4``."""
    if match := _TITLE_CODE.search(title or ""):
        return match.group(1)
    return ""


def _entry_key(entry: Dict[str, Any]) -> str:
    """Normalised ``errorCode`` of a troubleshooting entry."""
    return str(entry.get("errorCode", "")).strip().lower()


def _display_code(entry: Dict[str, Any], fallback: str) -> str:
    """Code shown on the display: ``userErrorCode``, else the title's last segment."""
    title = str(entry.get("title", ""))
    return str(entry.get("userErrorCode") or code_from_title(title) or fallback)


def error_bits(raw: str) -> List[str]:
    """Split a hex bit field into the hex values of its set bits.

    ``"8100000000000"`` -> ``["100000000000", "8000000000000"]``;
    values that are no hex number, zero or negative give an empty list.
    """
    value = str(raw or "").strip().lower()
    try:
        number = int(value, 16)
    except ValueError:
        return []
    if number < 0:
        # int() accepts a sign, and -1 >> 1 stays -1: the loop would never end
        return []
    bits: List[str] = []
    position = 0
    while number:
        if number & 1:
            bits.append(format(1 << position, "x"))
        number >>= 1
        position += 1
    return bits


def _merge(entries: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
    """One entry per ``errorCode``, in the order the codes first appear.

    The cloud lists some codes several times. Entries with the same title are
    the same error, and the one with ``userErrorCode`` wins: without it the
    code would come from the title (``E10000`` instead of ``F7``). When the
    remaining entries stand for different display codes (the series is not in
    the list, e.g. TD ``02`` is ``E05`` or ``F31``), the codes are joined into
    ``userErrorCode`` (``E05/F31``); title and steps are those of the first
    entry. If any of them has a ``userErrorCode``, only those are joined: a
    code from a title or the raw ``errorCode`` is not on any display (TD/hoover
    ``1000`` is ``E21``, not ``E20000/E21``). Merged entries merge to
    themselves, so the result is stable.
    """
    by_key: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = _entry_key(entry)
        if not key:
            continue
        by_title = by_key.setdefault(key, {})
        title = str(entry.get("title", ""))
        kept = by_title.get(title)
        if kept is None or (
            entry.get("userErrorCode") and not kept.get("userErrorCode")
        ):
            by_title[title] = entry
    return {
        key: _join(key, list(by_title.values())) for key, by_title in by_key.items()
    }


def _join(key: str, picked: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The first entry, with the display codes of all of them joined."""
    if with_code := [entry for entry in picked if entry.get("userErrorCode")]:
        picked = with_code
    codes: List[str] = []
    for entry in picked:
        for code in _display_code(entry, key).split("/"):
            if code not in codes:
                codes.append(code)
    merged = dict(picked[0])
    if len(codes) > 1:
        merged["userErrorCode"] = "/".join(codes)
    return merged


def _make_error(raw: str, entry: Optional[Dict[str, Any]]) -> HonError:
    if not entry:
        try:
            bit = int(raw, 16).bit_length() - 1
            code = f"bit{bit}"
        except ValueError:
            code = raw
        return HonError(code=code, raw=raw)
    title = str(entry.get("title", ""))
    code = _display_code(entry, raw)
    steps = [
        str(step.get("title", ""))
        for step in entry.get("steps", []) or []
        if isinstance(step, dict) and step.get("title")
    ]
    return HonError(code=code, raw=raw, title_key=title, steps=steps)


def decode_errors(raw: Any, entries: Iterable[Dict[str, Any]]) -> List[HonError]:
    """Resolve the ``errors`` attribute against the troubleshooting list.

    An exact match of the whole value wins (Candy platform codes like ``"03"``
    are no bit fields); otherwise every set bit of the hex value is looked up
    on its own, so several simultaneous errors are all reported.
    """
    value = str(raw if raw is not None else "").strip().lower()
    if _is_no_error(value):
        return []
    index = _merge(entries)
    if value in index:
        return [_make_error(value, index[value])]
    if value.isdigit() and value.zfill(2) in index and len(value) <= 2:
        return [_make_error(value.zfill(2), index[value.zfill(2)])]
    bits = error_bits(value)
    if not bits:
        return [HonError(code=value, raw=value)]
    return [_make_error(bit, index.get(bit)) for bit in bits]


def compact_entries(entries: Iterable[Any]) -> List[Dict[str, Any]]:
    """Reduce troubleshooting entries to the fields :func:`decode_errors` reads.

    Keeps ``errorCode``, ``userErrorCode``, ``platform``, ``title`` and the step
    titles, drops entries without a code, merges duplicate codes as
    :func:`decode_errors` does (see :func:`_merge`) and sorts by code, so the
    bundled file stays small and a regenerated file gives a reviewable diff.
    """
    result: Dict[str, Dict[str, Any]] = {}
    for key, entry in _merge(entries).items():
        compact = {
            name: entry[name]
            for name in _KEEP_FIELDS
            if entry.get(name) not in (None, "")
        }
        steps = [
            {"title": step["title"]}
            for step in entry.get("steps") or []
            if isinstance(step, dict) and step.get("title")
        ]
        if steps:
            compact["steps"] = steps
        result[key] = compact
    return [result[key] for key in sorted(result)]


def conflicting_codes(entries: Iterable[Any]) -> Dict[str, str]:
    """Error codes that stand for more than one display code in one list.

    :func:`compact_entries` and :func:`decode_errors` report such a code with
    all its display codes joined (``E05/F31``, see :func:`_merge`), because the
    list does not say which series an appliance belongs to;
    ``scripts/update_troubleshooting.py`` lists these cases so they can be
    checked. Returns ``{errorCode: "E05/F31"}``.
    """
    return {
        key: str(entry["userErrorCode"])
        for key, entry in sorted(_merge(entries).items())
        if "/" in str(entry.get("userErrorCode", ""))
    }


def _load_bundled() -> Dict[str, Dict[str, List[Dict[str, Any]]]]:
    """Read the bundled lists once, when the module is imported.

    Home Assistant imports integrations and their libraries in an executor job,
    so the event loop never has to open the file (that would be reported as a
    blocking call). Keys starting with ``_`` hold metadata and are skipped.
    """
    try:
        text = resources.files(__package__).joinpath(DATA_FILE).read_text("utf-8")
        data = json.loads(text)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(appliance_type).upper(): lists
        for appliance_type, lists in data.items()
        if not str(appliance_type).startswith("_") and isinstance(lists, dict)
    }


_BUNDLED = _load_bundled()


def troubleshooting_entries(
    appliance_type: str, brand: str = ""
) -> List[Dict[str, Any]]:
    """Bundled troubleshooting entries for an appliance type (``WM``) and brand.

    A brand list contains the general entries of the type as well; a brand
    without its own list falls back to the list stored without brand (``""``).
    Unknown types give an empty list, and :func:`decode_errors` then reports
    ``bit<n>`` codes.
    """
    lists = _BUNDLED.get(str(appliance_type or "").upper(), {})
    entries = lists.get(str(brand or "").lower()) or lists.get("", [])
    return entries if isinstance(entries, list) else []


def translate(translations: Dict[str, Any], key: str) -> str:
    """Look up a troubleshooting key in the app translations.

    The translation JSON (:meth:`pyhon.HonAPI.translation_keys`) nests the
    dot separated segments of a key:
    ``TROUBLESHOOTING:HAIER:WM.959.E4:TITLE`` is stored under
    ``["TROUBLESHOOTING:HAIER:WM"]["959"]["E4:TITLE"]``.
    Returns an empty string when the key is unknown.
    """
    node: Any = translations
    for segment in key.split("."):
        if not isinstance(node, dict) or segment not in node:
            return ""
        node = node[segment]
    return node if isinstance(node, str) else ""
