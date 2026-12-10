class HonAuthenticationError(Exception):
    pass


class HonNoAuthenticationNeeded(Exception):
    pass


class NoSessionException(Exception):
    pass


class NoAuthenticationException(Exception):
    pass


class ApiError(Exception):
    pass


class HonRateLimitError(ApiError):
    """The hOn cloud answered 429 Too Many Requests."""


class HonInvalidCredentialsError(HonAuthenticationError):
    """hOn rejected the email or password (401 with code AUTH-INV-PARAM)."""


class HonConnectionError(HonAuthenticationError):
    """The login could not reach hOn: network error, timeout, 429 or 5xx.

    A subclass of HonAuthenticationError, so that existing handlers keep
    catching it. The message never contains the request URL, which carries
    the password.
    """
