import asyncio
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


class LoginRequest:
    """Answers both login steps successfully, yielding to other tasks."""

    def __init__(self) -> None:
        self.called_urls: list[tuple[int, str]] = []
        self.logins = 0
        self.active = 0
        self.max_active = 0

    @asynccontextmanager
    async def _answer(self, body: Any) -> AsyncGenerator[FakeResponse]:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(0)
            yield FakeResponse(200, body)
        finally:
            self.active -= 1

    def get(self, *_args: Any, **_kwargs: Any) -> Any:
        self.logins += 1
        return self._answer({"session_id": "session"})

    def post(self, *_args: Any, **_kwargs: Any) -> Any:
        return self._answer({"tokens": {"cognito_token": "c", "id_token": "i"}})


def make_logged_out_auth() -> tuple[HonAuth, LoginRequest]:
    auth = make_auth(FakeResponse(200, {}))
    request = LoginRequest()
    auth._request = request  # type: ignore[assignment]  # pylint: disable=protected-access
    return auth, request


async def test_parallel_requests_log_in_once() -> None:
    auth, request = make_logged_out_auth()
    async with asyncio.timeout(1):  # a deadlock fails instead of hanging
        await asyncio.gather(*(auth.ensure_authenticated() for _ in range(3)))
    assert request.logins == 1
    assert auth.id_token == "i"


async def test_logged_in_auth_does_not_log_in_again() -> None:
    auth, request = make_logged_out_auth()
    await auth.authenticate()
    await auth.ensure_authenticated()
    assert request.logins == 1


async def test_login_and_refresh_do_not_overlap() -> None:
    auth, request = make_logged_out_auth()
    async with asyncio.timeout(1):  # a deadlock fails instead of hanging
        await asyncio.gather(auth.authenticate(), auth.refresh(), auth.authenticate())
    assert request.max_active == 1


async def test_refresh_without_session_logs_in() -> None:
    auth, request = make_logged_out_auth()
    async with asyncio.timeout(1):  # a deadlock fails instead of hanging
        assert await auth.refresh()
    assert request.logins == 1
