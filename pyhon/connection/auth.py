import asyncio
import base64
import hashlib
import json
import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Tuple

import aiohttp
from aiohttp import ClientResponse

from pyhon import const, exceptions, log
from pyhon.connection.device import HonDevice
from pyhon.connection.handler.auth import HonAuthConnectionHandler
from pyhon.helper import redact_url

_LOGGER = log.get_logger(__name__)


@dataclass
class HonAuthData:
    access_token: str = ""
    refresh_token: str = ""
    cognito_token: str = ""
    id_token: str = ""


class HonAuth:
    _TOKEN_EXPIRES_AFTER_HOURS = 8
    _TOKEN_EXPIRE_WARNING_HOURS = 7

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str,
        device: HonDevice,
    ) -> None:
        self._session = session
        self._request = HonAuthConnectionHandler(session)
        self._email = email
        self._password = password
        self._device = device
        self._expires: datetime = datetime.utcnow()
        self._auth = HonAuthData()
        self._session_id = ""
        self._code_verifier = ""
        self._lock = asyncio.Lock()

    @property
    def cognito_token(self) -> str:
        return self._auth.cognito_token

    @property
    def id_token(self) -> str:
        return self._auth.id_token

    @property
    def access_token(self) -> str:
        return self._auth.access_token

    @property
    def refresh_token(self) -> str:
        return self._auth.refresh_token

    def _check_token_expiration(self, hours: int) -> bool:
        return datetime.utcnow() >= self._expires + timedelta(hours=hours)

    @property
    def token_is_expired(self) -> bool:
        return self._check_token_expiration(self._TOKEN_EXPIRES_AFTER_HOURS)

    @property
    def token_expires_soon(self) -> bool:
        return self._check_token_expiration(self._TOKEN_EXPIRE_WARNING_HOURS)

    async def _error_logger(self, response: ClientResponse, fail: bool = True) -> None:
        output = "hOn Authentication Error\n"
        for i, (status, url) in enumerate(self._request.called_urls):
            output += f" {i + 1: 2d}     {status} - {url}\n"
        output += (
            f"ERROR - {response.status} - {redact_url(response.request_info.url)}\n"
        )
        text = await response.text()
        output += f"{15 * '='} Response {15 * '='}\n{text}\n{40 * '='}"
        _LOGGER.error(output)
        if fail:
            raise self._login_error(response.status, text)

    @staticmethod
    def _login_error(status: int, text: str) -> exceptions.HonAuthenticationError:
        if status == 429 or status >= 500:
            return exceptions.HonConnectionError(f"hOn answered {status}")
        try:
            code = json.loads(text).get("code", "")
        except (ValueError, AttributeError):
            code = ""
        if status == 401 and code == "AUTH-INV-PARAM":
            return exceptions.HonInvalidCredentialsError("Invalid email or password")
        return exceptions.HonAuthenticationError(
            f"Can't login: {status} {code}".rstrip()
        )

    @staticmethod
    def _generate_pkce_pair() -> Tuple[str, str]:
        """Return a (code_verifier, code_challenge) pair for the CIAM PKCE login."""
        verifier = (
            base64.urlsafe_b64encode(secrets.token_bytes(64)).rstrip(b"=").decode()
        )
        digest = hashlib.sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        return verifier, challenge

    async def _get_session_id(self, code_challenge: str) -> str:
        """Submit credentials to /ciam/authorize and return the one-time session id."""
        params = {
            "username": self._email,
            "password": self._password,
            "code_challenge": code_challenge,
        }
        async with self._request.get(
            f"{const.API_URL}/ciam/authorize", params=params
        ) as response:
            if response.status != 200:
                await self._error_logger(response)
                return ""
            session_id: str = (await response.json()).get("session_id", "")
            if not session_id:
                await self._error_logger(response)
            return session_id

    async def _get_tokens(self, session_id: str, code_verifier: str) -> bool:
        """Exchange the session id + PKCE verifier for the auth tokens."""
        async with self._request.post(
            f"{const.API_URL}/ciam/token",
            json={"session_id": session_id, "code_verifier": code_verifier},
        ) as response:
            if response.status != 200:
                await self._error_logger(response)
                return False
            tokens = (await response.json()).get("tokens", {})
            self._auth.id_token = tokens.get("id_token", "")
            self._auth.access_token = tokens.get("access_token", "")
            self._auth.refresh_token = tokens.get("refresh_token", "")
            self._auth.cognito_token = tokens.get("cognito_token", "")
            if not (self._auth.cognito_token and self._auth.id_token):
                await self._error_logger(response)
                return False
        return True

    async def ensure_authenticated(self, rejected_id_token: str = "") -> None:
        """Make the tokens usable for the next request.

        Log in without tokens; refresh the tokens hOn rejected or that expire
        soon. Checked under the lock, so a parallel request doing the same
        makes it a no-op.
        """
        async with self._lock:
            if not (self.cognito_token and self.id_token):
                await self._authenticate()
            elif rejected_id_token and rejected_id_token == self.id_token:
                await self._refresh()
            elif self.token_expires_soon:
                await self._refresh_expiring()

    async def authenticate(self) -> None:
        """Log in with email and password, even with valid tokens."""
        async with self._lock:
            await self._authenticate()

    async def _authenticate(self) -> None:
        """Authenticate against the hOn CIAM endpoint with email/password.

        Replaces the legacy Salesforce Aura / OAuth2 login that Haier retired
        in 2026-06. The app now logs in through ``/ciam/authorize`` and
        ``/ciam/token`` (PKCE); the old ``/commands/v1/appliance`` listing
        returns an empty list.
        """
        self.clear()
        code_verifier, code_challenge = self._generate_pkce_pair()
        try:
            if not (session_id := await self._get_session_id(code_challenge)):
                raise exceptions.HonAuthenticationError("Can't get session id")
            if not await self._get_tokens(session_id, code_verifier):
                raise exceptions.HonAuthenticationError("Can't get api token")
        except (aiohttp.ClientError, TimeoutError) as error:
            # aiohttp messages can carry the /ciam/authorize URL with the password
            raise exceptions.HonConnectionError(type(error).__name__) from None
        self._session_id = session_id
        self._code_verifier = code_verifier
        self._expires = datetime.utcnow()

    async def refresh(self, refresh_token: str = "") -> bool:
        """Refresh the session.

        ``/ciam/token`` has no separate refresh-token grant, but replaying the
        same ``session_id``/``code_verifier`` pair from the original login
        mints fresh tokens without resubmitting credentials (confirmed to
        still work at least 24h after login). Try that cheap path first, and
        only fall back to a full credentials-based ``authenticate()`` once the
        cached session has actually expired or none is cached yet.

        Raises the login errors; always returns True (kept for older callers).
        """
        async with self._lock:
            if refresh_token:
                self._auth.refresh_token = refresh_token
            await self._refresh()
            return True

    async def _refresh(self) -> None:
        if self._session_id and self._code_verifier:
            try:
                if await self._get_tokens(self._session_id, self._code_verifier):
                    self._expires = datetime.utcnow()
                    return
            except exceptions.HonConnectionError:
                raise
            except exceptions.HonAuthenticationError:
                pass  # the session has expired, log in with the password
            except (aiohttp.ClientError, TimeoutError) as error:
                raise exceptions.HonConnectionError(type(error).__name__) from None
        await self._authenticate()

    async def _refresh_expiring(self) -> None:
        """Refresh; if hOn is unreachable, keep the tokens while still valid."""
        saved = replace(self._auth), self._session_id, self._code_verifier
        try:
            await self._refresh()
        except exceptions.HonConnectionError as error:
            if self.token_is_expired:
                raise
            _LOGGER.warning("Can't refresh the hOn token, using the old one: %s", error)
            self._auth, self._session_id, self._code_verifier = saved

    def clear(self) -> None:
        self._session.cookie_jar.clear_domain(const.API_URL.rsplit("/", maxsplit=1)[-1])
        self._request.called_urls = []
        self._session_id = ""
        self._code_verifier = ""
        self._auth.cognito_token = ""
        self._auth.id_token = ""
        self._auth.access_token = ""
        self._auth.refresh_token = ""
