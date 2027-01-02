"""Which Binance account a credential belongs to, as Binance itself names it.

The futures account endpoints do not carry the account's UID; the spot account
answer does, for the same key. The UID is read once for each key in this process
and compared with the ``binance_uid`` of the signed specification before an engine
starts. It is never replaced by the specification's own value: an account that
could not be read is not started.

The field follows Binance's public documentation and the engine's own decoder. It
has not yet been checked against a real answer from the exchange or from Demo.

non-custodial red line 0.1: the key and secret go into the request and nowhere
else, and no UID is written to a log line.
"""

from __future__ import annotations

import asyncio
import hashlib
import http.client
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any

from custos.core.engine_lifecycle import VenueCredentialRestrictionsError
from custos.core.log import get_logger
from custos.core.opening_inventory_contract import BINANCE_ACCOUNT_UID_MAX
from custos.core.platform_process_identity import specified_binance_uid
from custos.core.venue_proxy import VenueProxy
from custos.engines.nautilus.binance_answers import decode_answer
from custos.engines.nautilus.binance_key_restrictions import READ_DEADLINE_SECS, _http_failure
from custos.engines.nautilus.binance_ledger import (
    _SPOT_DEMO,
    _SPOT_LIVE,
    BinanceVenueLedgerError,
    sign_request,
)
from custos.engines.nautilus.ledger_http import USER_AGENT, VenueLedgerError, venue_opener

_log = get_logger("custos.binance-account-uid")

ACCOUNT_PATH = "/api/v3/account"
_CONNECTORS = frozenset({"binance", "binance_perpetual"})
_KEY_TYPES = frozenset({"HMAC", "RSA", "ED25519"})
_RECV_WINDOW_MS = 5000
_TIMEOUT_SECS = 10
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


class BinanceAccountUidError(VenueCredentialRestrictionsError):
    """The account differs from the specification, or could not be read."""


def specified_account_uid(spec: Mapping[str, Any]) -> int:
    """The UID a signed specification names, exactly as the control plane reads it."""

    try:
        return specified_binance_uid(spec)
    except ValueError:
        raise BinanceAccountUidError("binance_account_uid_unspecified", violation=True) from None


class BinanceAccountUids:
    """The accounts this process has read, one reading for each key."""

    def __init__(
        self,
        *,
        proxy: VenueProxy | None = None,
        opener: Any | None = None,
        clock_ms: Callable[[], int] | None = None,
        deadline_secs: float = READ_DEADLINE_SECS,
    ) -> None:
        self._opener = opener if opener is not None else venue_opener(proxy)
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._deadline_secs = deadline_secs
        self._read: dict[tuple[str, str], int] = {}

    def known(self, trading_mode: str, credential: Mapping[str, Any]) -> int | None:
        return self._read.get(self._slot(trading_mode, credential))

    async def require(self, spec: Mapping[str, Any], credential: Mapping[str, Any]) -> None:
        """Refuse unless the credential's account is the one the specification names."""

        mode = str(spec.get("trading_mode") or "")
        if mode not in {"testnet", "live"} or spec.get("connector") not in _CONNECTORS:
            return
        expected = specified_account_uid(spec)
        slot = self._slot(mode, credential)
        uid = self._read.get(slot)
        if uid is None:
            try:
                uid = await asyncio.wait_for(
                    asyncio.to_thread(self._request, mode, credential), self._deadline_secs
                )
            except TimeoutError:
                raise BinanceAccountUidError(
                    "binance_account_uid_unread", violation=False
                ) from None
            self._read[slot] = uid
        if uid != expected:
            raise BinanceAccountUidError("binance_account_uid_differs", violation=True)
        _log.info("binance_account_uid_verified", trading_mode=mode)

    @staticmethod
    def _slot(mode: str, credential: Mapping[str, Any]) -> tuple[str, str]:
        key = str(credential.get("api_key") or "")
        return mode, hashlib.sha256(key.encode("utf-8")).hexdigest()

    def _request(self, mode: str, credential: Mapping[str, Any]) -> int:
        key, secret = credential.get("api_key"), credential.get("api_secret")
        key_type = str(credential.get("key_type") or "HMAC").upper()
        if (
            not (isinstance(key, str) and key and isinstance(secret, str) and secret)
            or key_type not in _KEY_TYPES
        ):
            raise BinanceAccountUidError("binance_credential_incomplete", violation=True)
        query = urllib.parse.urlencode(
            {
                "omitZeroBalances": "true",
                "recvWindow": _RECV_WINDOW_MS,
                "timestamp": self._clock_ms(),
            }
        )
        try:
            signature = sign_request(key_type, secret, query.encode("ascii"))
        except BinanceVenueLedgerError:
            raise BinanceAccountUidError("binance_signature_rejected", violation=True) from None
        base = _SPOT_DEMO if mode == "testnet" else _SPOT_LIVE
        request = urllib.request.Request(
            f"{base}{ACCOUNT_PATH}?{query}&signature={urllib.parse.quote(signature, safe='')}",
            headers={
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
                "X-MBX-APIKEY": key,
            },
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=_TIMEOUT_SECS) as response:
                payload = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            failure = _http_failure(error)
            raise BinanceAccountUidError(failure.reason_code, violation=failure.violation) from None
        except (
            urllib.error.URLError,
            OSError,
            ValueError,
            http.client.HTTPException,
            VenueLedgerError,
        ):
            raise BinanceAccountUidError("binance_unreachable", violation=False) from None
        document, _ = (
            decode_answer(payload) if len(payload) <= _MAX_RESPONSE_BYTES else (None, False)
        )
        uid = document.get("uid") if isinstance(document, dict) and "code" not in document else None
        if type(uid) is not int or not 1 <= uid <= BINANCE_ACCOUNT_UID_MAX:
            # The answer carries no usable account: unread, never the specified one.
            raise BinanceAccountUidError("binance_account_uid_unread", violation=False)
        return uid


__all__ = ["ACCOUNT_PATH", "BinanceAccountUidError", "BinanceAccountUids", "specified_account_uid"]
