"""Independent Binance REST ledger source for reconciliation evidence."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.error import HTTPError, URLError
from uuid import UUID

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from custos.core.ledger_progress import WalletTrail
from custos.core.platform_process_identity import specified_binance_uid
from custos.core.runner_fact import SUPPORTED_CURRENCIES
from custos.core.runner_fact_producer import VenueLedgerEvidence, VenueWalletLedgerWindow
from custos.core.venue_proxy import VenueProxy
from custos.core.wallet_watch import WalletObservation, WalletReadRefused
from custos.engines.nautilus.binance_cash_ledger import collect_cash_movements, observe_wallet
from custos.engines.nautilus.binance_income_window import read_income
from custos.engines.nautilus.cash_inventory import book_mid, cash_inventory, scoped_balances
from custos.engines.nautilus.cex_recovery import CexTerminalOrder, recovery_credential_digest
from custos.engines.nautilus.external_target_flat_observation import VenueFlatObservation
from custos.engines.nautilus.ledger_http import USER_AGENT, VenueLedgerError, venue_opener
from custos.engines.nautilus.order_watch import VenueOrderStanding

_SPOT_LIVE = "https://api.binance.com"
# What the testnet mode reads: Binance Demo Trading, the environment it trades in.
_SPOT_DEMO = "https://demo-api.binance.com"
_FUTURES_LIVE = "https://fapi.binance.com"
_FUTURES_DEMO = "https://demo-fapi.binance.com"
_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_PAGE_SIZE = 1000
_NO_SUCH_ORDER = -2013
# The broker prefix the engine's Binance adapter puts before every client order id it sends.
_BROKER_ID = {True: "aHRE4BCj", False: "TD67BGP9"}
_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


class BinanceVenueLedgerError(RuntimeError):
    """``code`` is Binance's own error number, when the answer carried one."""

    code: int | None = None


def venue_client_order_id(client_order_id: str, *, futures: bool) -> str:
    """The id Binance knows an order by: a UUID, packed behind the adapter's broker prefix.

    Only the UUID form is written here, the one every strategy the runner deploys uses; any
    other is refused rather than looked up under a name Binance never saw."""
    try:
        value = UUID(client_order_id)
    except ValueError as exc:
        raise BinanceVenueLedgerError("client order id is not a UUID") from exc
    if client_order_id == str(value):
        signal = "U"
    elif client_order_id == value.hex:
        signal = "u"
    else:
        raise BinanceVenueLedgerError("client order id is not a canonical UUID")
    number, digits = value.int, ""
    for _ in range(22):
        number, digit = divmod(number, 62)
        digits = _BASE62[digit] + digits
    return f"x-{_BROKER_ID[futures]}-{signal}{digits}"


def _error_code(body: str) -> int | None:
    try:
        code = json.loads(body).get("code")
    except (ValueError, AttributeError):
        return None
    return code if isinstance(code, int) else None


def sign_request(key_type: str, secret: str, payload: bytes) -> str:
    """The signature Binance expects of a signed request, by the kind of key."""

    if key_type == "HMAC":
        return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    try:
        private_key = serialization.load_pem_private_key(secret.encode("utf-8"), password=None)
        if key_type == "ED25519":
            signature = private_key.sign(payload)
        else:
            signature = private_key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
    except (TypeError, ValueError) as exc:
        raise BinanceVenueLedgerError("Binance private signing key is invalid") from exc
    return base64.b64encode(signature).decode("ascii")


class BinanceVenueLedgerSource:
    """Queries account/trade ledgers separately from Nautilus cache state."""

    __slots__ = (
        "_api_key",
        "_credential_secret",
        "_key_type",
        "_base_url",
        "_futures",
        "_wallet_type",
        "_opener",
        "_pairs",
        "_symbols",
        "_currencies",
        "_settlement_currencies",
        "_used_weight",
        "_account",
        "_load_wallet_trail",
    )

    def __init__(
        self,
        *,
        spec: Mapping[str, Any],
        credential: Mapping[str, Any],
        proxy: VenueProxy | None = None,
    ) -> None:
        mode = str(spec.get("trading_mode") or "").lower()
        if mode not in {"testnet", "live"}:
            raise BinanceVenueLedgerError(
                "sandbox has no independent venue ledger and cannot claim completeness"
            )
        connector = str(spec.get("connector") or "")
        if connector not in {"binance", "binance_perpetual"}:
            raise BinanceVenueLedgerError(f"unsupported Binance ledger connector {connector!r}")
        self._futures = connector == "binance_perpetual"
        self._wallet_type = "usdm_futures" if self._futures else "spot"
        # The operator's venue proxy for every request, whatever NO_PROXY says, or a
        # direct connection; never the proxy the process inherited. That is the
        # route the engine's own clients to this venue take.
        self._opener = venue_opener(proxy)
        self._used_weight: int | None = None
        self._base_url = (
            (_FUTURES_DEMO if self._futures else _SPOT_DEMO)
            if mode == "testnet"
            else (_FUTURES_LIVE if self._futures else _SPOT_LIVE)
        )
        self._api_key = self._required(credential.get("api_key"), "api_key")
        self._credential_secret = self._required(credential.get("api_secret"), "api_secret")
        self._key_type = str(credential.get("key_type") or "HMAC").upper()
        if self._key_type not in {"HMAC", "RSA", "ED25519"}:
            raise BinanceVenueLedgerError(f"unsupported Binance key type {self._key_type!r}")
        pairs = spec.get("pairs")
        if not isinstance(pairs, list) or not pairs:
            raise BinanceVenueLedgerError("Binance ledger requires non-empty deployment pairs")
        self._pairs = tuple(self._parse_pair(str(pair)) for pair in pairs)
        self._symbols = tuple(base + quote for base, quote in self._pairs)
        self._currencies = frozenset(currency for pair in self._pairs for currency in pair)
        self._settlement_currencies = frozenset(quote for _base, quote in self._pairs)
        # The account's own UID names it in everything reported of it. A specification from
        # before it carried one is reported without a name and without cash flows.
        self._account: str | None = None
        if self._futures:
            try:
                self._account = str(specified_binance_uid(spec))
            except ValueError:
                pass
        self._load_wallet_trail: Callable[[str], WalletTrail | None] | None = None
        unsupported = self._currencies - SUPPORTED_CURRENCIES
        if unsupported:
            raise BinanceVenueLedgerError(
                f"deployment currencies are outside RunnerFact v1: {sorted(unsupported)}"
            )

    async def collect(self, coverage_from: datetime, closed_at: datetime) -> VenueLedgerEvidence:
        return await asyncio.to_thread(self._collect, coverage_from, closed_at)

    async def collect_recovery(self, start: datetime, cutoff: datetime) -> VenueLedgerEvidence:
        return await asyncio.to_thread(self._collect, start, cutoff, include_wallet=True)

    def follow_wallet(self, load: Callable[[str], WalletTrail | None]) -> bool:
        """Account for cash flows from where ``load`` says the balance was last matched.

        Says whether this source can. Until it is called no cash flow is reported."""
        self._load_wallet_trail = load if self._account is not None else None
        return self._load_wallet_trail is not None

    async def observe_wallet(self) -> WalletObservation | None:
        """The balance now against the income since it was last matched; None if not followed."""
        load, account = self._load_wallet_trail, self._account
        if load is None or account is None:
            return None

        def observe() -> WalletObservation:
            kept = load(account)
            return observe_wallet(self, None if kept is None else kept.trail)

        try:
            return await asyncio.to_thread(observe)
        except BinanceVenueLedgerError as exc:
            status = exc.__cause__.code if isinstance(exc.__cause__, HTTPError) else None
            if status in (418, 451):
                raise WalletReadRefused("venue_refused") from exc
            if status != 429 and exc.code in (-2014, -2015, -1022):
                raise WalletReadRefused("credential_refused") from exc
            raise

    @property
    def wallet_account(self) -> str | None:
        return self._account

    @property
    def wallet_symbols(self) -> frozenset[str]:
        return frozenset(self._symbols)

    @property
    def wallet_currencies(self) -> frozenset[str]:
        return self._settlement_currencies

    @property
    def wallet_mode(self) -> str:
        return self.recovery_mode

    def read_wallet_balances(self) -> dict[str, str]:
        return self._wallet_balances(self._signed_get("/fapi/v3/account", {}))

    def read_income(self, from_ms: int, to_ms: int) -> list[dict[str, Any]]:
        return self._income_history(from_ms, to_ms)

    # Both histories are on the spot host, and Demo has neither.
    def read_own_transfers(self, query: Mapping[str, Any]) -> dict[str, Any]:
        answer = self._transfer_history("/sapi/v1/asset/transfer", query)
        if not isinstance(answer, dict):
            raise VenueLedgerError("Binance wallet transfers are malformed")
        return answer

    def read_sub_account_transfers(self, query: Mapping[str, Any]) -> list[dict[str, Any]]:
        answer = self._transfer_history("/sapi/v1/sub-account/transfer/subUserHistory", query)
        if not isinstance(answer, list) or not all(isinstance(row, dict) for row in answer):
            raise VenueLedgerError("Binance sub-account transfers are malformed")
        return answer

    def _transfer_history(self, path: str, query: Mapping[str, Any]) -> Any:
        if self.recovery_mode != "live":
            raise VenueLedgerError("Binance Demo offers no transfer history")
        try:
            return self._signed_request(_SPOT_LIVE, path, query)
        except BinanceVenueLedgerError as exc:
            raise VenueLedgerError(str(exc)) from exc

    async def observe_flat(self, *, connector: str, pair: str) -> VenueFlatObservation:
        if (
            not self._futures
            or connector != "binance_perpetual"
            or pair not in {f"{base}-{quote}" for base, quote in self._pairs}
        ):
            raise BinanceVenueLedgerError("Binance flat observation differs from ledger scope")
        return await asyncio.to_thread(self._observe_flat, pair)

    @property
    def used_weight(self) -> int | None:
        """The request weight this address had used this minute, as last answered."""

        return self._used_weight

    def opening_account(self) -> Any:
        return self._signed_get("/fapi/v3/account", {})

    def opening_account_config(self) -> Any:
        return self._signed_get("/fapi/v1/accountConfig", {})

    # Without a symbol both answer every open order of the account and have no pages.
    def opening_orders(self) -> list[dict[str, Any]]:
        return self._expect_list(self._signed_get("/fapi/v1/openOrders", {}))

    def opening_algo_orders(self) -> list[dict[str, Any]]:
        return self._expect_list(self._signed_get("/fapi/v1/openAlgoOrders", {}))

    def server_time_ms(self) -> int:
        return self._server_time_ms()

    @property
    def recovery_connector(self) -> str:
        return "binance_perpetual" if self._futures else "binance"

    @property
    def recovery_mode(self) -> str:
        return "testnet" if self._base_url in {_FUTURES_DEMO, _SPOT_DEMO} else "live"

    @property
    def recovery_credential(self) -> str:
        return recovery_credential_digest(self._base_url, self.recovery_mode, self._api_key)

    async def validate_recovery_account(self) -> None:
        if not self._futures or self.recovery_mode != "testnet":
            raise BinanceVenueLedgerError("Binance observer requires USD-M Demo Futures")
        mode = await asyncio.to_thread(self._signed_get, "/fapi/v1/positionSide/dual", {})
        if not isinstance(mode, dict) or mode.get("dualSidePosition") is not False:
            raise BinanceVenueLedgerError("Binance observer requires a one-way position mode")

    async def observe_recovery_flat(self, *, connector: str, pair: str) -> VenueFlatObservation:
        if not self._futures or self._symbols != (pair.replace("-", ""),):
            raise BinanceVenueLedgerError(
                "Binance recovery flat observation differs from the bound pair"
            )
        return await self.observe_flat(connector=connector, pair=pair)

    async def recovery_order(self, pair: str, client_order_id: str) -> CexTerminalOrder | None:
        symbol = pair.replace("-", "")
        if not self._futures or self._symbols != (symbol,):
            raise BinanceVenueLedgerError(
                "Binance recovery order lookup differs from the bound pair"
            )
        return await asyncio.to_thread(self._recovery_order, symbol, client_order_id)

    async def order_standing(self, instrument_id: str, client_order_id: str) -> VenueOrderStanding:
        """What Binance says of one regular order of this deployment, by the engine's id."""
        symbol = instrument_id.rpartition(".")[0].removesuffix("-PERP")
        if symbol not in self._symbols:
            raise BinanceVenueLedgerError("order lookup is outside the deployment's pairs")
        venue_id = venue_client_order_id(client_order_id, futures=self._futures)
        return await asyncio.to_thread(self._order_standing, symbol, venue_id)

    def _order_standing(self, symbol: str, venue_id: str) -> VenueOrderStanding:
        path = "/fapi/v1/order" if self._futures else "/api/v3/order"
        try:
            row = self._signed_get(path, {"symbol": symbol, "origClientOrderId": venue_id})
        except BinanceVenueLedgerError as exc:
            if exc.code == _NO_SUCH_ORDER:
                return VenueOrderStanding("absent")
            raise
        if (
            not isinstance(row, dict)
            or row.get("symbol") != symbol
            or row.get("clientOrderId") != venue_id
        ):
            raise BinanceVenueLedgerError("Binance order response lacks an exact identity")
        filled = Decimal(self._decimal(row.get("executedQty"), "executedQty"))
        status = row.get("status")
        if status in {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}:
            return VenueOrderStanding("over", filled)
        return VenueOrderStanding("resting", filled)

    def _recovery_order(self, symbol: str, client_order_id: str) -> CexTerminalOrder | None:
        row = self._signed_get(
            "/fapi/v1/order", {"symbol": symbol, "origClientOrderId": client_order_id}
        )
        if (
            not isinstance(row, dict)
            or row.get("symbol") != symbol
            or row.get("clientOrderId") != client_order_id
        ):
            raise BinanceVenueLedgerError("Binance recovery order response lacks an exact identity")
        if row.get("status") not in {
            "FILLED",
            "CANCELED",
            "REJECTED",
            "EXPIRED",
            "EXPIRED_IN_MATCH",
        }:
            return None
        return CexTerminalOrder(
            client_order_id,
            str(self._history_integer(row.get("orderId"), "order id")),
            Decimal(self._decimal(row.get("executedQty"), "executedQty")),
            datetime.fromisoformat(self._timestamp_ms(row.get("updateTime"))),
        )

    def _observe_flat(self, pair: str) -> VenueFlatObservation:
        symbol = pair.replace("-", "")
        first_positions = self._flat_pair_positions(symbol)
        ordinary = self._expect_list(self._signed_get("/fapi/v1/openOrders", {"symbol": symbol}))
        conditional = self._expect_list(
            self._signed_get("/fapi/v1/openAlgoOrders", {"symbol": symbol})
        )
        if any(str(row.get("symbol") or "") != symbol for row in ordinary + conditional):
            raise BinanceVenueLedgerError("Binance open order response escaped its symbol")
        last_positions = self._flat_pair_positions(symbol)
        if first_positions != last_positions:
            raise BinanceVenueLedgerError("Binance position changed during flat observation")
        return VenueFlatObservation(
            source="venue_api",
            connector="binance_perpetual",
            pair=pair,
            observed_at=datetime.fromtimestamp(self._server_time_ms() / 1000, UTC),
            positions_complete=True,
            orders_complete=True,
            open_positions=len(last_positions),
            open_orders=len(ordinary) + len(conditional),
        )

    def _flat_pair_positions(self, symbol: str) -> dict[tuple[str, str], Decimal]:
        account = self._signed_get("/fapi/v3/account", {})
        if not isinstance(account, dict):
            raise BinanceVenueLedgerError("Binance account response must be an object")
        account_positions = self._expect_list(account.get("positions"))
        risk_positions = self._expect_list(
            self._signed_get("/fapi/v3/positionRisk", {"symbol": symbol})
        )
        if any(str(row.get("symbol") or "") != symbol for row in risk_positions):
            raise BinanceVenueLedgerError("Binance position-risk response escaped its symbol")
        account_active = self._active_position_quantities(account_positions)
        risk_active = self._active_position_quantities(risk_positions)
        account_pair = {key: value for key, value in account_active.items() if key[0] == symbol}
        risk_pair = {key: value for key, value in risk_active.items() if key[0] == symbol}
        if account_pair != risk_pair:
            raise BinanceVenueLedgerError("Binance account and position-risk quantity differs")
        return risk_pair

    def _collect(
        self, coverage_from: datetime, closed_at: datetime, *, include_wallet: bool = False
    ) -> VenueLedgerEvidence:
        coverage_from = coverage_from.astimezone(UTC)
        closed_at = closed_at.astimezone(UTC)
        # Loaded first: the balance read below has to be the later one.
        kept = (
            self._load_wallet_trail(self._account)
            if self._load_wallet_trail is not None and self._account is not None
            else None
        )
        collection_started_ms = self._server_time_ms()
        observed_through = datetime.fromtimestamp(collection_started_ms / 1000, UTC)
        if observed_through < closed_at:
            raise BinanceVenueLedgerError("venue clock has not reached the requested close")
        account = self._signed_get("/fapi/v3/account" if self._futures else "/api/v3/account", {})
        futures_positions: list[dict[str, Any]] | None = None
        if self._futures:
            futures_positions = []
            for symbol in self._symbols:
                futures_positions.extend(
                    self._expect_list(self._signed_get("/fapi/v3/positionRisk", {"symbol": symbol}))
                )
        trades: list[dict[str, Any]] = []
        for symbol in self._symbols:
            trades.extend(self._trade_history(symbol, coverage_from, closed_at))
        balances, positions = self._account_rows(
            account,
            futures_positions=futures_positions,
        )
        fills, fees = self._trade_rows(trades)
        inventory = None
        if not self._futures:
            if len(self._settlement_currencies) != 1:
                raise BinanceVenueLedgerError("cash inventory needs one valuation currency")
            prices = {}
            for base, quote in self._pairs:
                ticker = self._public_get(f"/api/v3/ticker/bookTicker?symbol={base}{quote}")
                if not isinstance(ticker, dict) or ticker.get("symbol") != base + quote:
                    raise BinanceVenueLedgerError("Binance spot quote is missing or ambiguous")
                prices[base] = book_mid(ticker.get("bidPrice"), ticker.get("askPrice"))
            inventory = cash_inventory(
                scoped_balances(balances, self._wallet_type, None),
                next(iter(self._settlement_currencies)),
                prices,
            )
        # What the snapshot says it observed through is fixed before the income is read,
        # and the income is read up to it, past the close: a transfer in between belongs to
        # this snapshot's span. The rows reported by period stop at the close.
        observed_ms = self._server_time_ms()
        first_ms = int(coverage_from.timestamp() * 1000)
        last_ms = self._closed_interval_end_ms(closed_at)
        cash = None
        observed_income: Sequence[Mapping[str, Any]] = ()
        if self._load_wallet_trail is not None and not include_wallet:
            try:
                cash = collect_cash_movements(
                    self,
                    None if kept is None else kept.trail,
                    from_ms=first_ms,
                    observed_ms=observed_ms,
                )
            except VenueLedgerError as exc:
                raise BinanceVenueLedgerError(str(exc)) from exc
            observed_income = cash.income
        elif self._futures:
            observed_income = self._income_history(first_ms, observed_ms)
        incomes = [row for row in observed_income if first_ms <= int(row["time"]) <= last_ms]
        fees.extend(self._income_fee_rows(incomes))
        observed_through = datetime.fromtimestamp(observed_ms / 1000, UTC)
        venue_wallet_balances = (
            self._wallet_balances(account)
            if self._futures
            else {
                row["currency"]: row["total"]
                for row in scoped_balances(balances, self._wallet_type, None)
            }
        )
        valuation_positions = self._valuation_positions(futures_positions or ())
        source_state = {
            "cash_inventory": inventory,
            "collection_started_ms": collection_started_ms,
            "observed_ms": observed_ms,
            "symbols": list(self._symbols),
            "trade_ids": sorted((str(row.get("symbol")), str(row.get("id"))) for row in trades),
            "income_ids": sorted(str(row.get("tranId")) for row in observed_income),
        }
        watermark = hashlib.sha256(self._canonical(source_state)).hexdigest()
        wallet = None
        if include_wallet:
            if not self._futures:
                raise BinanceVenueLedgerError("Binance wallet observations require USD-M Futures")
            wallet_rows = self._wallet_income_rows(incomes)
            wallet = VenueWalletLedgerWindow(
                self._wallet_type,
                hashlib.sha256(self._canonical(wallet_rows)).hexdigest(),
                wallet_rows,
            )
        return VenueLedgerEvidence(
            venue="BINANCE",
            source="venue_api",
            watermark=watermark,
            coverage_from=coverage_from,
            observed_through=observed_through,
            completeness={
                "balances_complete": True,
                "positions_complete": True,
                "fills_complete": True,
                "fees_complete": True,
                # Only a wallet that is followed can claim it: without the balance to
                # compare with, nothing shows that a movement is missing.
                "cash_flows_complete": cash is not None and cash.complete,
            },
            balances=balances,
            positions=positions,
            fills=fills,
            fees=fees,
            valuation_collection_started_at=datetime.fromtimestamp(
                collection_started_ms / 1000, UTC
            ),
            venue_wallet_balances=venue_wallet_balances,
            valuation_wallet_type=self._wallet_type,
            valuation_positions=valuation_positions,
            cash_inventory=inventory,
            wallet_ledger=wallet,
            sub_account=self._account,
            valuation_sub_account=self._account,
            cash_flows=() if cash is None else cash.cash_flows,
            wallet_trail=None if cash is None else cash.wallet,
            cash_flows_may_settle=cash is not None and cash.may_settle,
            unexplained_rows=() if cash is None else cash.unexplained,
        )

    def _wallet_income_rows(self, incomes: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        rows = []
        for row in incomes:
            kind = self._required(row.get("incomeType"), "income type")
            if not kind.isascii() or not kind.replace("_", "").isalnum():
                raise BinanceVenueLedgerError("Binance income has an invalid venue kind")
            rows.append(
                {
                    "venue_id": f"{kind}:{self._history_integer(row.get('tranId'), 'income id')}",
                    "venue_kind": kind,
                    "currency": self._required(row.get("asset"), "income asset"),
                    "amount_delta": self._decimal(row.get("income"), "income delta"),
                    "occurred_at": self._timestamp_ms(row.get("time")),
                }
            )
        return sorted(rows, key=lambda row: (row["occurred_at"], row["venue_id"]))

    def _server_time_ms(self) -> int:
        payload = self._public_get("/fapi/v1/time" if self._futures else "/api/v3/time")
        try:
            return int(payload["serverTime"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BinanceVenueLedgerError("Binance time response is malformed") from exc

    def _trade_history(
        self, symbol: str, coverage_from: datetime, closed_at: datetime
    ) -> list[dict[str, Any]]:
        path = "/fapi/v1/userTrades" if self._futures else "/api/v3/myTrades"
        start_ms = int(coverage_from.timestamp() * 1000)
        end_ms = self._closed_interval_end_ms(closed_at)
        unique: dict[int, dict[str, Any]] = {}
        page_count = 0
        cursor = start_ms
        while cursor <= end_ms:
            window_end = min(end_ms, cursor + int(timedelta(hours=23).total_seconds() * 1000))
            query = {
                "symbol": symbol,
                "startTime": cursor,
                "endTime": window_end,
                "limit": _PAGE_SIZE,
            }
            next_id = None
            while True:
                page_count += 1
                if page_count > 4096:
                    raise BinanceVenueLedgerError(
                        "Binance trade history exceeded bounded pagination"
                    )
                page = self._expect_list(self._signed_get(path, query))
                if len(page) > _PAGE_SIZE:
                    raise BinanceVenueLedgerError("Binance trade history exceeded its page size")
                maximum_id = -1
                passed_window = False
                for row in page:
                    trade_id = self._history_integer(row.get("id"), "trade id")
                    timestamp = self._history_integer(row.get("time"), "trade time")
                    if row.get("symbol") != symbol or timestamp < cursor:
                        raise BinanceVenueLedgerError(
                            "Binance trade escaped the symbol or time window"
                        )
                    if trade_id in unique and unique[trade_id] != row:
                        raise BinanceVenueLedgerError("Binance trade changed within one collection")
                    if next_id is not None and trade_id < next_id:
                        raise BinanceVenueLedgerError("Binance trade cursor did not advance")
                    if timestamp > window_end:
                        if next_id is None:
                            raise BinanceVenueLedgerError("Binance trade escaped the time window")
                        passed_window = True
                    elif passed_window:
                        raise BinanceVenueLedgerError(
                            "Binance trade page returned to a closed window"
                        )
                    else:
                        unique[trade_id] = row
                    maximum_id = max(maximum_id, trade_id)
                if len(page) < _PAGE_SIZE or passed_window:
                    break
                next_id = maximum_id + 1
                query = {"symbol": symbol, "fromId": next_id, "limit": _PAGE_SIZE}
            cursor = window_end + 1
        return list(unique.values())

    @staticmethod
    def _history_integer(value: object, field: str) -> int:
        text = str(value)
        if not 0 < len(text) <= 20 or not text.isascii() or not text.isdecimal():
            raise BinanceVenueLedgerError(f"Binance history has an invalid {field}")
        return int(text)

    def _income_history(self, from_ms: int, to_ms: int) -> list[dict[str, Any]]:
        def page(query: Mapping[str, int]) -> list[dict[str, Any]]:
            return self._expect_list(self._signed_get("/fapi/v1/income", query))

        try:
            return [dict(row) for row in read_income(page, from_ms, to_ms)]
        except VenueLedgerError as exc:
            raise BinanceVenueLedgerError(str(exc)) from exc

    def _account_rows(
        self,
        account: Any,
        *,
        futures_positions: Sequence[Mapping[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if not isinstance(account, dict):
            raise BinanceVenueLedgerError("Binance account response must be an object")
        balances: list[dict[str, Any]] = []
        positions: list[dict[str, Any]] = []
        if self._futures:
            for row in self._expect_list(account.get("assets")):
                asset = str(row.get("asset") or "").upper()
                # USD-M perpetual account assets are collateral balances, not
                # spot inventory. Reconcile only the deployment's settlement
                # currencies; treating the pair's base asset as cash creates a
                # false balance discrepancy against the settlement ledger.
                if asset not in self._settlement_currencies:
                    continue
                balances.append(
                    {
                        "wallet_type": self._wallet_type,
                        "sub_account": self._account,
                        "asset": asset,
                        "currency": asset,
                        "total": self._decimal(row.get("marginBalance"), "marginBalance"),
                        "available": self._decimal(row.get("availableBalance"), "availableBalance"),
                    }
                )
            account_positions = self._expect_list(account.get("positions"))
            if futures_positions is None:
                raise BinanceVenueLedgerError(
                    "Binance perpetual position-risk snapshot is unavailable"
                )
            account_active = self._active_position_quantities(account_positions)
            risk_active = self._active_position_quantities(futures_positions)
            if account_active != risk_active:
                raise BinanceVenueLedgerError("Binance account and position-risk quantity differs")
            for row in futures_positions:
                symbol = str(row.get("symbol") or "")
                if symbol not in self._symbols:
                    continue
                quantity = Decimal(self._decimal(row.get("positionAmt"), "positionAmt"))
                if quantity == 0:
                    continue
                quote = self._quote_currency(symbol)
                side = "buy" if quantity > 0 else "sell"
                positions.append(
                    {
                        "venue_position_id": f"{symbol}:{row.get('positionSide') or 'BOTH'}",
                        "instrument": self._canonical_instrument(symbol),
                        "side": side,
                        "quantity": self._render(abs(quantity)),
                        "avg_entry_price": self._decimal(row.get("entryPrice"), "entryPrice"),
                        "currency": quote,
                    }
                )
        else:
            for row in self._expect_list(account.get("balances")):
                asset = str(row.get("asset") or "").upper()
                if asset not in SUPPORTED_CURRENCIES:
                    if Decimal(self._decimal(row.get("free"), "free")) or Decimal(
                        self._decimal(row.get("locked"), "locked")
                    ):
                        raise BinanceVenueLedgerError("unsupported nonzero cash asset")
                    continue
                free = Decimal(self._decimal(row.get("free"), "free"))
                locked = Decimal(self._decimal(row.get("locked"), "locked"))
                balances.append(
                    {
                        "wallet_type": self._wallet_type,
                        "sub_account": None,
                        "asset": asset,
                        "currency": asset,
                        "total": self._render(free + locked),
                        "available": self._render(free),
                    }
                )
        return balances, positions

    def _active_position_quantities(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> dict[tuple[str, str], Decimal]:
        active: dict[tuple[str, str], Decimal] = {}
        for row in rows:
            symbol = str(row.get("symbol") or "")
            if symbol not in self._symbols:
                continue
            side = str(row.get("positionSide") or "BOTH")
            key = (symbol, side)
            quantity = Decimal(self._decimal(row.get("positionAmt"), "positionAmt"))
            if quantity == 0:
                continue
            if key in active:
                raise BinanceVenueLedgerError(
                    "Binance position snapshot repeats symbol and position side"
                )
            active[key] = quantity
        return active

    def _wallet_balances(self, account: Any) -> dict[str, str]:
        if not self._futures:
            return {}
        if not isinstance(account, dict):
            raise BinanceVenueLedgerError("Binance account response must be an object")
        result: dict[str, str] = {}
        for row in self._expect_list(account.get("assets")):
            asset = str(row.get("asset") or "").upper()
            if asset not in self._settlement_currencies:
                continue
            if asset in result:
                raise BinanceVenueLedgerError("Binance account repeats settlement wallet")
            result[asset] = self._decimal(row.get("walletBalance"), "walletBalance")
        return result

    def _valuation_positions(self, rows: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        result: list[dict[str, str]] = []
        for row in rows:
            symbol = str(row.get("symbol") or "")
            if symbol not in self._symbols:
                continue
            quantity = Decimal(self._decimal(row.get("positionAmt"), "positionAmt"))
            if quantity == 0:
                continue
            result.append(
                {
                    "instrument": self._canonical_instrument(symbol),
                    "currency": self._quote_currency(symbol),
                    "quantity": self._render(quantity),
                    "avg_entry_price": self._decimal(row.get("entryPrice"), "entryPrice"),
                    "mark_price": self._decimal(row.get("markPrice"), "markPrice"),
                }
            )
        result.sort(key=lambda row: row["instrument"])
        if len({row["instrument"] for row in result}) != len(result):
            raise BinanceVenueLedgerError("Binance valuation repeats instrument")
        return result

    def _trade_rows(
        self, trades: Sequence[Mapping[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        fills: list[dict[str, Any]] = []
        fees: list[dict[str, Any]] = []
        for row in trades:
            symbol = self._required(row.get("symbol"), "trade.symbol")
            quote = self._quote_currency(symbol)
            commission_currency = str(row.get("commissionAsset") or quote).upper()
            if quote not in SUPPORTED_CURRENCIES or commission_currency not in SUPPORTED_CURRENCIES:
                raise BinanceVenueLedgerError(
                    f"trade {row.get('id')} fee currency {commission_currency} cannot be represented "
                    "by RunnerFact v1"
                )
            trade_id = self._required(row.get("id"), "trade.id")
            order_id = self._required(row.get("orderId"), "trade.orderId")
            occurred_at = self._timestamp_ms(row.get("time"))
            fee = self._decimal(row.get("commission", "0"), "commission")
            side_value = str(row.get("side") or "").lower()
            if side_value not in {"buy", "sell"}:
                side_value = "buy" if bool(row.get("isBuyer")) else "sell"
            fills.append(
                {
                    "venue_trade_id": trade_id,
                    "venue_order_id": order_id,
                    "instrument": self._canonical_instrument(symbol),
                    "side": side_value,
                    "quantity": self._decimal(row.get("qty"), "qty"),
                    "price": self._decimal(row.get("price"), "price"),
                    "fee": fee,
                    "currency": quote,
                    # The trade is priced in the quote, but Binance may charge
                    # the commission in any asset. Without this the fill row and
                    # its own fee row name two different currencies for the same
                    # amount.
                    "fee_currency": commission_currency,
                    "occurred_at": occurred_at,
                }
            )
            fees.append(
                {
                    "fee_id": f"trade:{symbol}:{trade_id}:commission",
                    "kind": "commission",
                    "currency": commission_currency,
                    "amount": fee,
                    "occurred_at": occurred_at,
                }
            )
        return fills, fees

    def _income_fee_rows(self, incomes: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for row in incomes:
            kind = str(row.get("incomeType") or "").upper()
            if kind not in {"REALIZED_PNL", "FUNDING_FEE", "INSURANCE_CLEAR"}:
                continue
            symbol = str(row.get("symbol") or "")
            if symbol and symbol not in self._symbols:
                continue
            currency = str(row.get("asset") or "").upper()
            if currency not in SUPPORTED_CURRENCIES:
                raise BinanceVenueLedgerError(f"unsupported Binance income currency {currency}")
            income = Decimal(self._decimal(row.get("income"), "income"))
            if kind == "REALIZED_PNL":
                economic_kind = "realized_pnl_credit" if income >= 0 else "realized_pnl_debit"
            elif kind == "FUNDING_FEE":
                economic_kind = "funding_credit" if income >= 0 else "funding_cost"
            else:
                economic_kind = "insurance_credit" if income >= 0 else "insurance_cost"
            rows.append(
                {
                    "fee_id": f"income:{row.get('tranId')}:{kind}",
                    # RunnerFact v1 keeps this legacy collection named `fees`,
                    # while `kind` carries the accounting direction. Amounts
                    # stay non-negative so the pinned wire schema remains
                    # unchanged and consumers never infer a sign from `abs()`.
                    "kind": economic_kind,
                    "currency": currency,
                    "amount": self._render(abs(income)),
                    "occurred_at": self._timestamp_ms(row.get("time")),
                }
            )
        return rows

    def _public_get(self, path: str) -> Any:
        return self._request_json(f"{self._base_url}{path}", headers={})

    def _signed_get(self, path: str, parameters: Mapping[str, Any]) -> Any:
        return self._signed_request(self._base_url, path, parameters)

    def _signed_request(self, base_url: str, path: str, parameters: Mapping[str, Any]) -> Any:
        params = dict(parameters)
        params["recvWindow"] = 5000
        params["timestamp"] = int(time.time() * 1000)
        encoded = urllib.parse.urlencode(params)
        signature = self._sign(encoded.encode("ascii"))
        url = f"{base_url}{path}?{encoded}&signature={urllib.parse.quote(signature, safe='')}"
        return self._request_json(url, headers={"X-MBX-APIKEY": self._api_key})

    def _sign(self, payload: bytes) -> str:
        return sign_request(self._key_type, self._credential_secret, payload)

    def _request_json(self, url: str, *, headers: Mapping[str, str]) -> Any:
        request = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": USER_AGENT, **headers},
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=10) as response:
                payload = response.read(_MAX_RESPONSE_BYTES + 1)
                weight = str(
                    (getattr(response, "headers", None) or {}).get("X-MBX-USED-WEIGHT-1M") or ""
                )
                self._used_weight = (
                    int(weight) if weight.isascii() and weight.isdecimal() else self._used_weight
                )
        except HTTPError as exc:
            body = exc.read(512).decode("utf-8", errors="replace")
            error = BinanceVenueLedgerError(f"Binance HTTP {exc.code}: {body}")
            error.code = _error_code(body)
            raise error from exc
        except URLError as exc:
            raise BinanceVenueLedgerError(f"Binance venue API unavailable: {exc.reason}") from exc
        if len(payload) > _MAX_RESPONSE_BYTES:
            raise BinanceVenueLedgerError("Binance response exceeds 16 MiB")
        try:
            return json.loads(payload)
        except json.JSONDecodeError as exc:
            raise BinanceVenueLedgerError("Binance response is not JSON") from exc

    def _quote_currency(self, symbol: str) -> str:
        for (_base, quote), configured in zip(self._pairs, self._symbols, strict=True):
            if configured == symbol:
                return quote
        raise BinanceVenueLedgerError(f"unexpected Binance symbol {symbol!r}")

    def _canonical_instrument(self, symbol: str) -> str:
        # Reconciliation compares independently sourced venue rows with the
        # canonical Nautilus instrument identity emitted by the engine. Raw
        # Binance symbols are venue locators, not cross-source identities.
        self._quote_currency(symbol)
        suffix = "-PERP.BINANCE" if self._futures else ".BINANCE"
        return f"{symbol}{suffix}"

    @staticmethod
    def _closed_interval_end_ms(closed_at: datetime) -> int:
        # Binance startTime/endTime are inclusive. Reconciliation periods are
        # half-open [started_at, closed_at), so subtract one millisecond to
        # prevent a boundary fill or income row from appearing in two periods.
        return int(closed_at.timestamp() * 1000) - 1

    @staticmethod
    def _parse_pair(value: str) -> tuple[str, str]:
        parts = value.upper().replace("/", "-").split("-")
        if len(parts) != 2 or not all(parts):
            raise BinanceVenueLedgerError(f"pair {value!r} must be BASE-QUOTE")
        return parts[0], parts[1]

    @staticmethod
    def _required(value: Any, field: str) -> str:
        rendered = str(value or "").strip()
        if not rendered:
            raise BinanceVenueLedgerError(f"{field} is required")
        return rendered

    @staticmethod
    def _expect_list(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
            raise BinanceVenueLedgerError("Binance response must be a list of objects")
        return value

    @staticmethod
    def _decimal(value: Any, field: str) -> str:
        if isinstance(value, float):
            raise BinanceVenueLedgerError(f"Binance {field} arrived as binary float")
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise BinanceVenueLedgerError(f"Binance {field} is not decimal") from exc
        if not parsed.is_finite():
            raise BinanceVenueLedgerError(f"Binance {field} is not finite")
        return BinanceVenueLedgerSource._render(parsed)

    @staticmethod
    def _render(value: Decimal) -> str:
        rendered = format(value, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return rendered or "0"

    @staticmethod
    def _timestamp_ms(value: Any) -> str:
        try:
            milliseconds = int(value)
        except (TypeError, ValueError) as exc:
            raise BinanceVenueLedgerError("Binance timestamp is invalid") from exc
        seconds, millis = divmod(milliseconds, 1000)
        base = datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S")
        return f"{base}.{millis:03d}Z" if millis else f"{base}Z"

    @staticmethod
    def _canonical(value: Any) -> bytes:
        return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
