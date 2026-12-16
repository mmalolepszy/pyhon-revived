from contextlib import asynccontextmanager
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
