"""Interpret Binance responses consistently across order, wallet and identity reads."""

from __future__ import annotations

import http.client
import json
from typing import Any
from urllib.error import HTTPError

from custos.engines.nautilus.ledger_http import VenueLedgerError, _reject_constant, _unique_object


def decode_answer(body: bytes) -> tuple[Any, bool]:
    try:
        return json.loads(
            body, object_pairs_hook=_unique_object, parse_constant=_reject_constant
        ), True
    except (ValueError, RecursionError, VenueLedgerError):
        return None, False


def error_code(error: HTTPError, *, limit: int) -> int | None:
    """Never use a prefix of a longer reply or retain its private diagnostic text."""
    try:
        body = error.read(limit + 1)
    except (OSError, http.client.HTTPException, ValueError, AttributeError):
        return None
    if len(body) > limit:
        return None
    answer, _ = decode_answer(body)
    return refusal_code(answer)


def refusal_code(answer: object) -> int | None:
    if not isinstance(answer, dict) or {"status", "clientOrderId", "executedQty"} & answer.keys():
        return None
    code = answer.get("code")
    return code if type(code) is int else None


def order_not_found(status: int | None, code: int | None) -> bool:
    # A proxy failure or rate limit cannot count towards lifting the entry hold.
    return status == 400 and code == -2013
