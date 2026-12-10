import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from yarl import URL as YarlURL

from pyhon.connection.auth import HonAuth
from pyhon.exceptions import (
    HonAuthenticationError,
    HonConnectionError,
    HonInvalidCredentialsError,
)

PASSWORD = "secret-password"
URL = f"https://api.test/ciam/authorize?username=a@b.c&password={PASSWORD}"


class FakeResponse:
    def __init__(self, status: int, body: Any) -> None:
        self.status = status
        self.request_info = SimpleNamespace(url=YarlURL(URL))
        self._body = body if isinstance(body, str) else json.dumps(body)

    async def json(self) -> Any:
        return json.loads(self._body)

    async def text(self) -> str:
        return self._body


class FakeRequest:  # pylint: disable=too-few-public-methods
    """Answers /ciam/authorize with the given response or raises the error."""

    def __init__(self, response: FakeResponse | Exception) -> None:
        self.response = response
        self.called_urls: list[tuple[int, str]] = []

    @asynccontextmanager
    async def get(self, *_args: Any, **_kwargs: Any) -> AsyncGenerator[FakeResponse]:
        if isinstance(self.response, Exception):
            raise self.response
        yield self.response


def make_auth(response: FakeResponse | Exception) -> HonAuth:
    session = SimpleNamespace(cookie_jar=SimpleNamespace(clear_domain=lambda _: None))
    auth = HonAuth(session, "a@b.c", PASSWORD, SimpleNamespace())  # type: ignore[arg-type]
    auth._request = FakeRequest(response)  # type: ignore[assignment]  # pylint: disable=protected-access
    return auth


async def login_error(response: FakeResponse | Exception) -> HonAuthenticationError:
    with pytest.raises(HonAuthenticationError) as info:
        await make_auth(response).authenticate()
    assert PASSWORD not in str(info.value)
    return info.value


INVALID = {
    "message": "Invalid username or password",
    "code": "AUTH-INV-PARAM",
    "sfError": {
        "error": "invalid_grant",
        "error_description": "authentication failure",
    },
}


async def test_wrong_password_is_invalid_credentials() -> None:
    error = await login_error(FakeResponse(401, INVALID))
    assert isinstance(error, HonInvalidCredentialsError)


async def test_other_401_is_generic_authentication_error() -> None:
    error = await login_error(FakeResponse(401, {"code": "AUTH-OTHER"}))
    assert not isinstance(error, (HonConnectionError, HonInvalidCredentialsError))
    assert "AUTH-OTHER" in str(error)


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_server_errors_are_connection_errors(status: int) -> None:
    error = await login_error(FakeResponse(status, "<html>busy</html>"))
    assert isinstance(error, HonConnectionError)


@pytest.mark.parametrize(
    "exception",
    [
        aiohttp.ClientConnectionError(f"Cannot connect to {URL}"),
        TimeoutError(),
    ],
)
async def test_network_errors_are_connection_errors(exception: Exception) -> None:
    error = await login_error(exception)
    assert isinstance(error, HonConnectionError)
    assert error.__cause__ is None
    assert error.__suppress_context__


async def test_invalid_json_body_is_generic_authentication_error() -> None:
    error = await login_error(FakeResponse(400, "not json"))
    assert not isinstance(error, (HonConnectionError, HonInvalidCredentialsError))
