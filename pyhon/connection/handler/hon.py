import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Optional, Dict, Any, Self

import aiohttp
from yarl import URL

from pyhon import log
from pyhon.connection.auth import HonAuth
from pyhon.connection.device import HonDevice
from pyhon.connection.handler.base import ConnectionHandler
from pyhon.exceptions import HonAuthenticationError, NoAuthenticationException
from pyhon.typedefs import Callback

_LOGGER = log.get_logger(__name__)


class HonConnectionHandler(ConnectionHandler):
    def __init__(
        self,
        email: str,
        password: str,
        session: Optional[aiohttp.ClientSession] = None,
        mobile_id: str = "",
        refresh_token: str = "",
    ) -> None:
        super().__init__(session=session)
        self._device: HonDevice = HonDevice(mobile_id)
        self._email: str = email
        self._password: str = password
        self._refresh_token: str = refresh_token
        if not self._email:
            raise HonAuthenticationError("An email address must be specified")
        if not self._password:
            raise HonAuthenticationError("A password address must be specified")
        self._auth: Optional[HonAuth] = None

    @property
    def auth(self) -> HonAuth:
        if self._auth is None:
            raise NoAuthenticationException()
        return self._auth

    @property
    def device(self) -> HonDevice:
        return self._device

    async def create(self) -> Self:
        await super().create()
        self._auth = HonAuth(
            self.session,
            self._email,
            self._password,
            self._device,
        )
        return self

    async def _check_headers(
        self, headers: Dict[str, str], rejected_id_token: str = ""
    ) -> Dict[str, str]:
        await self.auth.ensure_authenticated(rejected_id_token)
        self._refresh_token = self.auth.refresh_token
        headers["cognito-token"] = self.auth.cognito_token
        headers["id-token"] = self.auth.id_token
        return self._HEADERS | headers

    @asynccontextmanager
    async def _intercept(
        self, method: Callback, url: str | URL, *args: Any, **kwargs: Any
    ) -> AsyncGenerator[aiohttp.ClientResponse]:
        # Sent at most twice, and only after 401/403: a command must not run
        # twice, and after a timeout or 5xx it is unknown whether it arrived.
        rejected_id_token = ""
        for attempt in range(2):
            headers = await self._check_headers(
                kwargs.get("headers", {}), rejected_id_token
            )
            kwargs["headers"] = headers
            async with method(url, *args, **kwargs) as response:
                if response.status in (401, 403):
                    log_rejection = _LOGGER.info if attempt == 0 else _LOGGER.error
                    log_rejection(
                        "%s - Error %s - %s",
                        response.request_info.url,
                        response.status,
                        await response.text(),
                    )
                    if attempt == 0:
                        rejected_id_token = headers["id-token"]
                        continue
                    raise HonAuthenticationError("Login failure")
                try:
                    await response.json()
                except json.JSONDecodeError as exc:
                    _LOGGER.warning(
                        "%s - JsonDecodeError %s - %s",
                        response.request_info.url,
                        response.status,
                        await response.text(),
                    )
                    raise HonAuthenticationError("Decode Error") from exc
                yield response
                return
