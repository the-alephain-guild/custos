"""The exchange's own reading of a Binance API key's restrictions.

A live USDT-perpetual start used to rest on the ``permission_scope`` the operator
wrote into the vault. This module asks Binance instead, through
``GET /sapi/v1/account/apiRestrictions``, and judges the answer closed: reading and
futures trading are the only permissions that may be on, the IP restriction must
be on, and every other field must be present and off. A field this runner has
never seen passes only when its value is plainly ``false``; any other value
refuses the key.

Live only. The Demo and testnet hosts do not route ``/sapi`` (the pinned
NautilusTrader fork's ``get_sapi_base_url`` returns no host for them), so a
testnet start is reported as not read rather than verified. Binance spot uses
the same endpoint, but its judgement is not written yet: a spot start is
reported as not read, which refuses it in live.

The field names follow Binance's public documentation and have not yet been
checked against a real answer from the exchange.

non-custodial red line 0.1: the key and secret go into the request and nowhere
else. No log line, error message or reason code carries them, the signed URL, or
the exchange's response text.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from custos.core.engine_lifecycle import (
    VenueCredentialRestrictions,
    VenueCredentialRestrictionsCheck,
    VenueCredentialRestrictionsError,
)
from custos.core.log import get_logger
from custos.core.venue_proxy import VenueProxy
from custos.engines.nautilus.ledger_http import USER_AGENT, VenueLedgerError, venue_opener

_log = get_logger("custos.binance-key-restrictions")

SAPI_LIVE_BASE_URL = "https://api.binance.com"
API_RESTRICTIONS_PATH = "/sapi/v1/account/apiRestrictions"

# The one connector whose live credential is judged by this reading.
_PERPETUAL_CONNECTOR = "binance_perpetual"
_SPOT_CONNECTOR = "binance"
_RECV_WINDOW_MS = 5000
# Bounds each socket operation (connect, each read), not the whole reading.
_TIMEOUT_SECS = 10
# Bounds the whole reading, from the request to the decoded answer.
READ_DEADLINE_SECS = 30.0
# The documented answer is a dozen flat fields; anything near this bound is not it.
_MAX_RESPONSE_BYTES = 64 * 1024
_ERROR_BODY_BYTES = 4096
_PRINTABLE_FIELD = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")


class KeyRestrictionsCode(StrEnum):
    # The exchange's answer refuses the key: final.
    WITHDRAWALS_ENABLED = "binance_key_withdrawals_enabled"
    INTERNAL_TRANSFER_ENABLED = "binance_key_internal_transfer_enabled"
    UNIVERSAL_TRANSFER_ENABLED = "binance_key_universal_transfer_enabled"
    SPOT_AND_MARGIN_TRADING_ENABLED = "binance_key_spot_and_margin_enabled"
    MARGIN_ENABLED = "binance_key_margin_enabled"
    PORTFOLIO_MARGIN_ENABLED = "binance_key_portfolio_margin_enabled"
    OPTIONS_ENABLED = "binance_key_options_enabled"
    FIX_TRADE_ENABLED = "binance_key_fix_trade_enabled"
    FIX_READ_ENABLED = "binance_key_fix_read_enabled"
    IP_UNRESTRICTED = "binance_key_ip_unrestricted"
    READING_DISABLED = "binance_key_reading_disabled"
    FUTURES_DISABLED = "binance_key_futures_disabled"
    UNKNOWN_FIELD = "binance_key_unknown_field"
    FIELD_MISSING = "binance_key_field_missing"
    FIELD_INVALID = "binance_key_field_invalid"
    RESPONSE_INVALID = "binance_key_response_invalid"
    KEY_REJECTED = "binance_key_rejected"
    SIGNATURE_REJECTED = "binance_signature_rejected"
    KEY_TYPE_UNSUPPORTED = "binance_key_type_unsupported"
    CREDENTIAL_INCOMPLETE = "binance_credential_incomplete"
    # The reading could not be taken: may pass on a later attempt.
    CLOCK_SKEW = "binance_clock_skew"
    RATE_LIMITED = "binance_rate_limited"
    IP_BANNED = "binance_ip_banned"
    HTTP_ERROR = "binance_http_error"
    UNREACHABLE = "binance_unreachable"
    READ_DEADLINE_EXCEEDED = "binance_read_deadline_exceeded"
    RESPONSE_UNREADABLE = "binance_response_unreadable"
    RESPONSE_UNRECOGNISED = "binance_response_unrecognised"


# In judgement order: the first violation found is the one a refusal is named by,
# so the permissions that can move funds out come first.
_MUST_BE_OFF: tuple[tuple[str, KeyRestrictionsCode], ...] = (
    ("enableWithdrawals", KeyRestrictionsCode.WITHDRAWALS_ENABLED),
    ("enableInternalTransfer", KeyRestrictionsCode.INTERNAL_TRANSFER_ENABLED),
    ("permitsUniversalTransfer", KeyRestrictionsCode.UNIVERSAL_TRANSFER_ENABLED),
    ("enableSpotAndMarginTrading", KeyRestrictionsCode.SPOT_AND_MARGIN_TRADING_ENABLED),
    ("enableMargin", KeyRestrictionsCode.MARGIN_ENABLED),
    ("enablePortfolioMarginTrading", KeyRestrictionsCode.PORTFOLIO_MARGIN_ENABLED),
    ("enableVanillaOptions", KeyRestrictionsCode.OPTIONS_ENABLED),
    ("enableFixApiTrade", KeyRestrictionsCode.FIX_TRADE_ENABLED),
    ("enableFixReadOnly", KeyRestrictionsCode.FIX_READ_ENABLED),
)
_MUST_BE_ON: tuple[tuple[str, KeyRestrictionsCode], ...] = (
    ("ipRestrict", KeyRestrictionsCode.IP_UNRESTRICTED),
    ("enableReading", KeyRestrictionsCode.READING_DISABLED),
    ("enableFutures", KeyRestrictionsCode.FUTURES_DISABLED),
)
# Informational timestamps: non-negative integers when present.
_METADATA_FIELDS: tuple[str, ...] = ("createTime", "tradingAuthorityExpirationTime")
_KNOWN_FIELDS = frozenset(
    [name for name, _code in _MUST_BE_OFF + _MUST_BE_ON] + list(_METADATA_FIELDS)
)

# Binance error codes, from its public error-code documentation.
# -2014 malformed key, -2015 invalid key, an IP outside the key's restriction or a
# key without the permission: the exchange refuses this credential.
_KEY_REJECTED_VENUE_CODES = frozenset({-2014, -2015})
# -1022 an invalid signature: the secret does not match the key, which does not
# pass by retrying.
_SIGNATURE_REJECTED_VENUE_CODE = -1022
# -1021 a timestamp outside the receive window: the runner's clock, which can pass.
_CLOCK_SKEW_VENUE_CODE = -1021


@dataclass(frozen=True, slots=True)
class KeyRestrictionViolation:
    code: KeyRestrictionsCode
    field: str


@dataclass(frozen=True, slots=True)
class KeyRestrictionsJudgement:
    violations: tuple[KeyRestrictionViolation, ...]

    @property
    def accepted(self) -> bool:
        return not self.violations


class BinanceKeyRestrictionsError(VenueCredentialRestrictionsError):
    """A refused key (``violation``) or a reading that could not be taken.

    ``error_type`` names the transport exception behind a failed reading, by type
    only: its message may carry an address or a request.
    """

    def __init__(
        self,
        code: KeyRestrictionsCode,
        *,
        violation: bool,
        fields: tuple[str, ...] = (),
        http_status: int | None = None,
        venue_code: int | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(code.value, violation=violation)
        self.code = code
        self.fields = fields
        self.http_status = http_status
        self.venue_code = venue_code
        self.error_type = error_type


def judge_key_restrictions(payload: object) -> KeyRestrictionsJudgement:
    """Closed judgement of one apiRestrictions answer; pure, no IO."""

    if not isinstance(payload, dict):
        return KeyRestrictionsJudgement(
            (KeyRestrictionViolation(KeyRestrictionsCode.RESPONSE_INVALID, ""),)
        )
    violations: list[KeyRestrictionViolation] = []
    for name, code in _MUST_BE_OFF:
        value = _boolean(payload, name, violations)
        if value is True:
            violations.append(KeyRestrictionViolation(code, name))
    for name, code in _MUST_BE_ON:
        value = _boolean(payload, name, violations)
        if value is False:
            violations.append(KeyRestrictionViolation(code, name))
    for name in _METADATA_FIELDS:
        if name in payload and not _non_negative_integer(payload[name]):
            violations.append(KeyRestrictionViolation(KeyRestrictionsCode.FIELD_INVALID, name))
    for name in sorted(set(payload) - _KNOWN_FIELDS):
        # A permission this runner does not know is harmless only while it is off.
        if payload[name] is not False:
            violations.append(
                KeyRestrictionViolation(KeyRestrictionsCode.UNKNOWN_FIELD, _printable(name))
            )
    return KeyRestrictionsJudgement(tuple(_lead_with_funds(violations)))


def _boolean(
    payload: Mapping[str, object], name: str, violations: list[KeyRestrictionViolation]
) -> bool | None:
    if name not in payload:
        violations.append(KeyRestrictionViolation(KeyRestrictionsCode.FIELD_MISSING, name))
        return None
    value = payload[name]
    if type(value) is not bool:
        violations.append(KeyRestrictionViolation(KeyRestrictionsCode.FIELD_INVALID, name))
        return None
    return value


def _lead_with_funds(
    violations: list[KeyRestrictionViolation],
) -> list[KeyRestrictionViolation]:
    # Keep discovery order, except that a permission which can move funds is named
    # first even when an earlier field was malformed.
    order = {code: index for index, (_name, code) in enumerate(_MUST_BE_OFF)}
    return sorted(violations, key=lambda item: order.get(item.code, len(order)))


def _non_negative_integer(value: object) -> bool:
    return type(value) is int and value >= 0


def _printable(name: str) -> str:
    # Field names of an unknown field come from the exchange; only a plain
    # identifier is repeated into a log line.
    return name if _PRINTABLE_FIELD.fullmatch(name) else "<unprintable>"


class _DuplicateField(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateField(key)
        result[key] = value
    return result


def _reject_constant(_value: str) -> object:
    raise ValueError("non-finite JSON constant")


def sign_query(secret: str, query: str) -> str:
    """Binance's HMAC SHA256 signature of a signed request's query string, in hex."""

    return hmac.new(secret.encode("utf-8"), query.encode("ascii"), hashlib.sha256).hexdigest()


class BinanceKeyRestrictionsReader:
    """One signed, read-only request to Binance's live ``/sapi`` host."""

    __slots__ = ("_api_key", "_api_secret", "_opener", "_clock_ms")

    def __init__(
        self,
        credential: Mapping[str, Any],
        *,
        proxy: VenueProxy | None = None,
        opener: Any | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        api_key = credential.get("api_key")
        api_secret = credential.get("api_secret")
        if not (
            isinstance(api_key, str) and api_key and isinstance(api_secret, str) and api_secret
        ):
            raise BinanceKeyRestrictionsError(
                KeyRestrictionsCode.CREDENTIAL_INCOMPLETE, violation=True
            )
        # The vault does not record a key type, so an absent one is HMAC, as it is
        # for the ledger. Only HMAC is signed here; another type is refused rather
        # than sent unsigned or signed wrongly.
        key_type = credential.get("key_type")
        if key_type is not None and str(key_type).upper() != "HMAC":
            raise BinanceKeyRestrictionsError(
                KeyRestrictionsCode.KEY_TYPE_UNSUPPORTED, violation=True
            )
        self._api_key = api_key
        self._api_secret = api_secret
        # The operator's venue proxy for every request, whatever NO_PROXY says, or a
        # direct connection; never the process's own proxy. The key's IP restriction
        # must name the address the engine's clients reach the venue from.
        self._opener = opener if opener is not None else venue_opener(proxy)
        self._clock_ms = clock_ms or (lambda: time.time_ns() // 1_000_000)

    def read(self) -> object:
        """The decoded answer, or a typed error; blocking, call it off the event loop."""

        query = urllib.parse.urlencode(
            {"recvWindow": _RECV_WINDOW_MS, "timestamp": self._clock_ms()}
        )
        request = urllib.request.Request(
            f"{SAPI_LIVE_BASE_URL}{API_RESTRICTIONS_PATH}?{query}"
            f"&signature={sign_query(self._api_secret, query)}",
            headers={
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
                "X-MBX-APIKEY": self._api_key,
            },
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=_TIMEOUT_SECS) as response:
                status = getattr(response, "status", None)
                payload = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            raise _http_failure(error) from None
        except (
            urllib.error.URLError,
            OSError,
            ValueError,
            http.client.HTTPException,
            VenueLedgerError,
        ) as error:
            raise BinanceKeyRestrictionsError(
                KeyRestrictionsCode.UNREACHABLE,
                violation=False,
                error_type=type(error).__name__,
            ) from None
        if status != 200:
            raise BinanceKeyRestrictionsError(
                KeyRestrictionsCode.HTTP_ERROR, violation=False, http_status=status
            )
        return _decode(payload)


def _decode(payload: bytes) -> object:
    if len(payload) > _MAX_RESPONSE_BYTES:
        raise BinanceKeyRestrictionsError(
            KeyRestrictionsCode.RESPONSE_UNREADABLE, violation=False, http_status=200
        )
    try:
        return json.loads(
            payload,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except _DuplicateField as error:
        # A repeated field could hide an enabled permission behind a disabled one.
        raise BinanceKeyRestrictionsError(
            KeyRestrictionsCode.FIELD_INVALID,
            violation=True,
            fields=(_printable(str(error)),),
            http_status=200,
        ) from None
    except (ValueError, UnicodeError, RecursionError) as error:
        raise BinanceKeyRestrictionsError(
            KeyRestrictionsCode.RESPONSE_UNREADABLE,
            violation=False,
            http_status=200,
            error_type=type(error).__name__,
        ) from None


def _http_failure(error: urllib.error.HTTPError) -> BinanceKeyRestrictionsError:
    status = error.code
    venue_code = _venue_error_code(error)
    if status == 418:
        code, violation = KeyRestrictionsCode.IP_BANNED, False
    elif status == 429:
        code, violation = KeyRestrictionsCode.RATE_LIMITED, False
    elif venue_code in _KEY_REJECTED_VENUE_CODES:
        code, violation = KeyRestrictionsCode.KEY_REJECTED, True
    elif venue_code == _SIGNATURE_REJECTED_VENUE_CODE:
        code, violation = KeyRestrictionsCode.SIGNATURE_REJECTED, True
    elif venue_code == _CLOCK_SKEW_VENUE_CODE:
        code, violation = KeyRestrictionsCode.CLOCK_SKEW, False
    else:
        code, violation = KeyRestrictionsCode.HTTP_ERROR, False
    return BinanceKeyRestrictionsError(
        code, violation=violation, http_status=status, venue_code=venue_code
    )


def _venue_error_code(error: urllib.error.HTTPError) -> int | None:
    # Only the numeric code is kept: the message text can carry the caller's IP.
    try:
        body = json.loads(error.read(_ERROR_BODY_BYTES))
    except (OSError, ValueError, UnicodeError, RecursionError, AttributeError):
        return None
    code = body.get("code") if isinstance(body, dict) else None
    return code if type(code) is int else None


async def verify_live_key_restrictions(
    credential: Mapping[str, Any],
    *,
    proxy: VenueProxy | None = None,
    opener: Any | None = None,
    clock_ms: Callable[[], int] | None = None,
    deadline_secs: float = READ_DEADLINE_SECS,
) -> VenueCredentialRestrictions:
    """Read the live key's restrictions and refuse it unless the judgement passes."""

    key_hash = hashlib.sha256(str(credential.get("api_key") or "").encode("utf-8")).hexdigest()[:8]
    try:
        reader = BinanceKeyRestrictionsReader(
            credential, proxy=proxy, opener=opener, clock_ms=clock_ms
        )
        try:
            # A thread cannot be cancelled: past the deadline the reading is given
            # up and its answer discarded, while the thread itself ends when its
            # socket timeout does.
            payload = await asyncio.wait_for(asyncio.to_thread(reader.read), deadline_secs)
        except TimeoutError:
            raise BinanceKeyRestrictionsError(
                KeyRestrictionsCode.READ_DEADLINE_EXCEEDED,
                violation=False,
                error_type="TimeoutError",
            ) from None
        if not isinstance(payload, dict) or not _KNOWN_FIELDS.intersection(payload):
            # Not an answer about the key at all (an error body sent with 200, an
            # empty object): it settles nothing, so it is a reading that failed.
            raise BinanceKeyRestrictionsError(
                KeyRestrictionsCode.RESPONSE_UNRECOGNISED, violation=False, http_status=200
            )
        judgement = judge_key_restrictions(payload)
        if not judgement.accepted:
            raise BinanceKeyRestrictionsError(
                judgement.violations[0].code,
                violation=True,
                fields=tuple(item.field for item in judgement.violations),
                http_status=200,
            )
    except BinanceKeyRestrictionsError as error:
        _log.warning(
            "binance_key_restrictions_refused",
            reason_code=error.reason_code,
            violation=error.violation,
            fields=list(error.fields),
            http_status=error.http_status,
            venue_code=error.venue_code,
            error_type=error.error_type,
            key_hash=key_hash,
        )
        raise
    _log.info("binance_key_restrictions_verified", key_hash=key_hash)
    return VenueCredentialRestrictions(
        status="verified", reason_code="binance_key_restrictions_verified"
    )


def binance_credential_restrictions_check(
    *,
    proxy: VenueProxy | None = None,
    opener: Any | None = None,
    clock_ms: Callable[[], int] | None = None,
) -> VenueCredentialRestrictionsCheck:
    """The check the engine lifecycle asks before it starts or restarts an engine."""

    async def check(
        connector: str, trading_mode: str, credential: Mapping[str, Any]
    ) -> VenueCredentialRestrictions:
        if connector == _SPOT_CONNECTOR:
            # Spot reads the same endpoint but needs its own judgement (spot trading
            # on, futures off), which is not written: no spot key is read or passed.
            return VenueCredentialRestrictions(
                status="not_read", reason_code="binance_spot_key_restrictions_unjudged"
            )
        if connector != _PERPETUAL_CONNECTOR:
            return VenueCredentialRestrictions(
                status="not_applicable", reason_code="venue_restrictions_reading_not_implemented"
            )
        if trading_mode != "live":
            return VenueCredentialRestrictions(
                status="not_read", reason_code="binance_demo_has_no_sapi"
            )
        return await verify_live_key_restrictions(
            credential, proxy=proxy, opener=opener, clock_ms=clock_ms
        )

    return check


__all__ = [
    "API_RESTRICTIONS_PATH",
    "READ_DEADLINE_SECS",
    "SAPI_LIVE_BASE_URL",
    "BinanceKeyRestrictionsError",
    "BinanceKeyRestrictionsReader",
    "KeyRestrictionViolation",
    "KeyRestrictionsCode",
    "KeyRestrictionsJudgement",
    "binance_credential_restrictions_check",
    "judge_key_restrictions",
    "sign_query",
    "verify_live_key_restrictions",
]
