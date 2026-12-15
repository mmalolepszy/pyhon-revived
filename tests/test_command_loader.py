import json
from pathlib import Path

import pytest

from pyhon.appliance import HonAppliance
from pyhon.connection.api import TestAPI as FakeAPI

APPLIANCE = {"applianceTypeName": "DW", "applianceModelId": 1, "nickName": "DW"}
PROGRAMS = {"RAPID_49": "30", "UNIVERSAL": "5", "PREWASH": "12"}


def range_parameter(maximum: str) -> dict[str, object]:
    return {
        "category": "general",
        "typology": "range",
        "mandatory": 0,
        "minimumValue": "0",
        "maximumValue": maximum,
        "incrementValue": "1",
        "defaultValue": "0",
    }


def program(code: str) -> dict[str, object]:
    return {
        "description": "",
        "protocolType": "",
        "parameters": {
            "prCode": {
                "category": "command",
                "typology": "fixed",
                "mandatory": 1,
                "fixedValue": code,
            },
            "delayTime": range_parameter("1440"),
        },
    }


def history(
    program_name: str | None,
    parameters: dict[str, str],
    command: str = "startProgram",
) -> list[dict[str, object]]:
    entry: dict[str, object] = {"commandName": command, "parameters": parameters}
    if program_name:
        entry["programName"] = program_name
    return [{"command": entry}]


async def load(
    tmp_path: Path, command_history: list[dict[str, object]]
) -> HonAppliance:
    data = tmp_path / "dw_1"
    data.mkdir()
    (data / "appliance_data.json").write_text(json.dumps(APPLIANCE))
    commands = {
        "startProgram": {
            f"PROGRAMS.DW.{name}": program(code) for name, code in PROGRAMS.items()
        },
        "settings": {
            "description": "",
            "protocolType": "",
            "parameters": {"tempSel": range_parameter("100")},
        },
    }
    (data / "commands.json").write_text(json.dumps(commands))
    (data / "command_history.json").write_text(json.dumps(command_history))
    appliance = HonAppliance(FakeAPI(tmp_path), dict(APPLIANCE))
    await appliance.load_commands()
    return appliance


def sent_pr_code(appliance: HonAppliance) -> str:
    return str(appliance.commands["startProgram"].parameter_value["prCode"])


@pytest.mark.parametrize("name", ["UNIVERSAL", "PREWASH", "RAPID_49"])
async def test_last_program_is_restored_from_program_name(
    tmp_path: Path, name: str
) -> None:
    last = history(f"PROGRAMS.DW.{name}", {"prCode": PROGRAMS[name]})
    appliance = await load(tmp_path, last)
    assert appliance.settings["startProgram.program"].value == name.lower()
    assert sent_pr_code(appliance) == PROGRAMS[name]


async def test_default_program_keeps_its_own_values(tmp_path: Path) -> None:
    last = history("PROGRAMS.DW.UNIVERSAL", {"prCode": "5", "delayTime": "120"})
    appliance = await load(tmp_path, last)
    assert appliance.settings["startProgram.delayTime"].value == 120
    appliance.settings["startProgram.program"].value = "rapid_49"
    assert sent_pr_code(appliance) == "30"
    assert appliance.settings["startProgram.delayTime"].value == 0


async def test_unknown_program_is_not_copied_into_another(tmp_path: Path) -> None:
    appliance = await load(tmp_path, history("PROGRAMS.DW.UNKNOWN", {"prCode": "99"}))
    assert appliance.settings["startProgram.program"].value == "rapid_49"
    assert sent_pr_code(appliance) == "30"


async def test_other_program_without_name_is_not_copied(tmp_path: Path) -> None:
    appliance = await load(tmp_path, history(None, {"prCode": "5", "delayTime": "120"}))
    assert appliance.settings["startProgram.program"].value == "rapid_49"
    assert sent_pr_code(appliance) == "30"
    assert appliance.settings["startProgram.delayTime"].value == 0


@pytest.mark.parametrize("name", ["RAPID_49", "PREWASH"])
async def test_program_with_another_program_code_is_not_restored(
    tmp_path: Path, name: str
) -> None:
    # Written by the bug: the program's name, but UNIVERSAL's code
    last = history(f"PROGRAMS.DW.{name}", {"prCode": "5", "delayTime": "120"})
    appliance = await load(tmp_path, last)
    assert appliance.settings["startProgram.program"].value == name.lower()
    assert sent_pr_code(appliance) == PROGRAMS[name]
    assert appliance.settings["startProgram.delayTime"].value == 0


@pytest.mark.parametrize(
    "parameters", [{"delayTime": "120"}, {"prCode": "30", "delayTime": "120"}]
)
async def test_parameters_without_program_name_are_restored(
    tmp_path: Path, parameters: dict[str, str]
) -> None:
    appliance = await load(tmp_path, history(None, parameters))
    assert appliance.settings["startProgram.program"].value == "rapid_49"
    assert sent_pr_code(appliance) == "30"
    assert appliance.settings["startProgram.delayTime"].value == 120


async def test_command_without_programs_is_restored(tmp_path: Path) -> None:
    last = history("PROGRAMS.DW.UNIVERSAL", {"tempSel": "70"}, command="settings")
    appliance = await load(tmp_path, last)
    assert appliance.settings["settings.tempSel"].value == 70
