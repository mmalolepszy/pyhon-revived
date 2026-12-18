from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest
from yarl import URL

from pyhon.connection.handler.anonym import HonAnonymousConnectionHandler
from pyhon.connection.handler.auth import HonAuthConnectionHandler
from pyhon.connection.handler.base import ConnectionHandler


class FakeSession:  # pylint: disable=too-few-public-methods
    """Records the keyword arguments of each request."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    @asynccontextmanager
    async def _request(self, url: str, **kwargs: Any) -> AsyncGenerator[Any]:
        self.calls.append(kwargs)
        yield SimpleNamespace(status=200, request_info=SimpleNamespace(url=URL(url)))

    get = _request
    post = _request


async def request_timeout(
    handler: ConnectionHandler, method: str, **kwargs: Any
) -> Any:
    async with getattr(handler, method)("https://example.com", **kwargs):
        pass
    session: FakeSession = handler.session  # type: ignore[assignment]
    return session.calls[-1]["timeout"]


@pytest.mark.parametrize("method", ["get", "post"])
async def test_api_requests_time_out_after_120_s(method: str) -> None:
    handler = HonAnonymousConnectionHandler(FakeSession())  # type: ignore[arg-type]
    timeout = await request_timeout(handler, method)
    assert (timeout.total, timeout.sock_connect) == (120, 30)


@pytest.mark.parametrize("method", ["get", "post"])
async def test_login_requests_time_out_after_30_s(method: str) -> None:
    handler = HonAuthConnectionHandler(FakeSession())  # type: ignore[arg-type]
    assert (await request_timeout(handler, method)).total == 30


async def test_timeout_given_by_caller_is_kept() -> None:
    handler = HonAnonymousConnectionHandler(FakeSession())  # type: ignore[arg-type]
    timeout = aiohttp.ClientTimeout(total=5)
    assert await request_timeout(handler, "get", timeout=timeout) is timeout
