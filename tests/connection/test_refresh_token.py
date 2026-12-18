import warnings
from collections.abc import Callable
from typing import Any

import pytest

from pyhon import Hon
from pyhon.connection.api import HonAPI
from pyhon.connection.handler.hon import HonConnectionHandler

CONSTRUCTORS: list[Callable[..., Any]] = [Hon, HonAPI, HonConnectionHandler]


@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_refresh_token_is_deprecated(constructor: Callable[..., Any]) -> None:
    with pytest.warns(DeprecationWarning, match="refresh_token") as record:
        constructor("a@b.c", "password", refresh_token="token")
    assert len(record) == 1
    assert record[0].filename == __file__


@pytest.mark.parametrize("constructor", CONSTRUCTORS)
def test_no_warning_without_refresh_token(constructor: Callable[..., Any]) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        constructor("a@b.c", "password", refresh_token="")
