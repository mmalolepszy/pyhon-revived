import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from pyhon.connection.handler.hon import HonConnectionHandler
from pyhon.exceptions import HonAuthenticationError


class FakeResponse:
    def __init__(self, status: int, body: str = "{}") -> None:
        self.status = status
        self.request_info = SimpleNamespace(url="https://example.test/api")
        self._body = body

    async def json(self) -> Any:
        return json.loads(self._body)

    async def text(self) -> str:
        return self._body


class FakeAuth:
    cognito_token = "cognito"
    refresh_token = "refresh"

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.id_token = "id-1"

    def new_token(self) -> None:
        self.id_token = f"id-{int(self.id_token[3:]) + 1}"

    async def ensure_authenticated(self, rejected_id_token: str = "") -> None:
        if rejected_id_token == self.id_token:
            self.events.append("login")
            self.new_token()


def make_handler(
    responses: list[int | Exception],
    body: str = "{}",
    logged_in_elsewhere: bool = False,
) -> tuple[HonConnectionHandler, list[str]]:
    """``logged_in_elsewhere``: another request logs in during the first one."""
    events: list[str] = []
    responses = list(responses)

    @asynccontextmanager
    async def fake_get(_url: str, **kwargs: Any) -> AsyncGenerator[FakeResponse]:
        response = responses.pop(0)
        if isinstance(response, Exception):
            events.append(f"request {type(response).__name__}")
            raise response
        events.append(f"request {response} {kwargs['headers']['id-token']}")
        if logged_in_elsewhere and len(events) == 1:
            auth.new_token()
        try:
            yield FakeResponse(response, body)
        finally:
            events.append(f"close {response}")

    handler = HonConnectionHandler(
        "user@example.test",
        "password",
        session=SimpleNamespace(get=fake_get),  # type: ignore[arg-type]
    )
    auth = FakeAuth(events)
    handler._auth = auth  # type: ignore[assignment]  # pylint: disable=protected-access
    return handler, events


async def get_status(handler: HonConnectionHandler) -> int:
    async with handler.get("https://example.test/api") as response:
        return response.status


def steps(events: list[str]) -> list[str]:
    return [event for event in events if not event.startswith("close")]


async def test_success_needs_one_request() -> None:
    handler, events = make_handler([200])
    assert await get_status(handler) == 200
    assert events == ["request 200 id-1", "close 200"]


async def test_login_after_unauthorized() -> None:
    handler, events = make_handler([401, 200])
    assert await get_status(handler) == 200
    assert steps(events) == ["request 401 id-1", "login", "request 200 id-2"]


async def test_no_login_when_token_changed_during_request() -> None:
    handler, events = make_handler([401, 200], logged_in_elsewhere=True)
    assert await get_status(handler) == 200
    assert steps(events) == ["request 401 id-1", "request 200 id-2"]


async def test_login_failure_after_two_unauthorized() -> None:
    handler, events = make_handler([401, 403])
    with pytest.raises(HonAuthenticationError, match="Login failure"):
        await get_status(handler)
    assert steps(events) == ["request 401 id-1", "login", "request 403 id-2"]


async def test_server_error_is_not_retried() -> None:
    handler, events = make_handler([500])
    assert await get_status(handler) == 500
    assert steps(events) == ["request 500 id-1"]


async def test_timeout_is_not_retried() -> None:
    handler, events = make_handler([TimeoutError()])
    with pytest.raises(TimeoutError):
        await get_status(handler)
    assert steps(events) == ["request TimeoutError"]


async def test_response_closed_before_retry() -> None:
    handler, events = make_handler([401, 200])
    await get_status(handler)
    assert events == [
        "request 401 id-1",
        "close 401",
        "login",
        "request 200 id-2",
        "close 200",
    ]


async def test_invalid_json_is_decode_error() -> None:
    handler, _ = make_handler([200], body="not json")
    with pytest.raises(HonAuthenticationError, match="Decode Error"):
        await get_status(handler)


async def test_caller_exception_is_not_replaced() -> None:
    handler, _ = make_handler([200])
    with pytest.raises(json.JSONDecodeError):
        async with handler.get("https://example.test/api"):
            json.loads("not json")
