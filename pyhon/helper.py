import warnings

from yarl import URL

_SENSITIVE_QUERY_PARAMS = {"username", "password"}


def str_to_float(string: str | float) -> float:
    if isinstance(string, float):
        # int() would truncate: 7.5 must stay 7.5, not become 7
        return int(string) if string.is_integer() else string
    try:
        return int(string)
    except ValueError:
        return float(str(string).replace(",", "."))


def warn_refresh_token(refresh_token: str) -> None:
    """Warn the caller of the function that got the unused parameter."""
    if refresh_token:
        warnings.warn(
            "refresh_token is no longer used internally; "
            "the parameter will be removed in a future version",
            DeprecationWarning,
            stacklevel=3,
        )


def redact_url(url: URL) -> URL:
    """Mask credential-bearing query params before a URL is stored or logged."""
    if not url.query:
        return url
    redacted = {
        key: ("***" if key in _SENSITIVE_QUERY_PARAMS else value)
        for key, value in url.query.items()
    }
    return url.with_query(redacted)
