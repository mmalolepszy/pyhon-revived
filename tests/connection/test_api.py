from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from pyhon.connection.api import HonAPI


class FakeHandler:  # pylint: disable=too-few-public-methods
    def __init__(self, result: Any) -> None:
        self.result = result

    @asynccontextmanager
    async def post(self, *_args: Any, **_kwargs: Any) -> Any:
        yield AsyncMock(json=AsyncMock(return_value=self.result))


def anonymous_api(result: Any) -> HonAPI:
    """HonAPI whose app-config request returns result."""
    api = HonAPI(anonymous=True)
    api._hon_anonymous_handler = FakeHandler(result)  # type: ignore[assignment]  # pylint: disable=protected-access
    return api


@pytest.mark.parametrize("result", [{"payload": None}, {}])
async def test_app_config_without_payload(result: dict[str, Any]) -> None:
    assert await anonymous_api(result).app_config("bg") == {}


async def test_translation_keys_without_language() -> None:
    # hOn has no Bulgarian translations: "language" is null
    api = anonymous_api(
        {"payload": {"language": None, "languageFallback": {"jsonPath": "en"}}}
    )
    assert await api.translation_keys("bg") == {}


class RecordingHandler(FakeHandler):  # pylint: disable=too-few-public-methods
    """Signed-in handler that keeps the body of the last request."""

    def __init__(self) -> None:
        super().__init__({"payload": {"resultCode": "0"}})
        self.device = SimpleNamespace(get=lambda **_: {})
        self.body: dict[str, Any] = {}

    @asynccontextmanager
    async def post(self, *_args: Any, **kwargs: Any) -> Any:
        self.body = kwargs["json"]
        yield AsyncMock(json=AsyncMock(return_value=self.result))


@pytest.mark.parametrize(
    "command,label,expected",
    [
        ("startProgram", "Cotone", "Cotone"),
        ("startProgram", "", None),
        ("settings", "Cotone", None),
    ],
)
async def test_send_command_program_label(
    command: str, label: str, expected: str | None
) -> None:
    api = HonAPI()
    handler = RecordingHandler()
    api._hon_handler = handler  # type: ignore[assignment]  # pylint: disable=protected-access
    appliance = SimpleNamespace(mac_address="mac", options={}, appliance_type="WD")

    assert await api.send_command(
        appliance,  # type: ignore[arg-type]
        command,
        {},
        {},
        program_label=label,
    )
    assert handler.body["attributes"].get("prStr") == expected
