from types import SimpleNamespace
from typing import Any

from pyhon.appliances.ref import Appliance
from pyhon.attributes import HonAttribute


def modes(parameters: dict[str, str]) -> tuple[str, str]:
    parent = SimpleNamespace(connection=True, settings={})
    appliance = Appliance(parent)
    data: dict[str, Any] = {
        "parameters": {
            "machMode": HonAttribute("1"),
            **{name: HonAttribute(value) for name, value in parameters.items()},
        }
    }
    attributes = appliance.attributes(data)
    return attributes["modeZ1"], attributes["modeZ2"]


def test_missing_mode_parameters_default_to_no_mode() -> None:
    assert modes({}) == ("no_mode", "no_mode")


def test_holiday_mode() -> None:
    assert modes({"holidayMode": "1"}) == ("holiday", "no_mode")


def test_intelligence_mode() -> None:
    assert modes({"intelligenceMode": "1"}) == ("auto_set", "auto_set")


def test_quick_modes() -> None:
    parameters = {
        "holidayMode": "0",
        "intelligenceMode": "0",
        "quickModeZ1": "1",
        "quickModeZ2": "1",
    }
    assert modes(parameters) == ("super_cool", "super_freeze")


def test_holiday_takes_precedence() -> None:
    assert modes({"holidayMode": "1", "intelligenceMode": "1"}) == (
        "holiday",
        "auto_set",
    )
