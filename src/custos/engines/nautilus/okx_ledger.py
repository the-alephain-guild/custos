"""Independent OKX REST evidence with pagination and contract-unit conversion."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import threading
import urllib.parse
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.okx_ledger_binding import OkxLedgerObservationOwner
from custos.core.runner_fact import SUPPORTED_CURRENCIES
from custos.core.runner_fact_producer import (
    OwnedOkxLedgerEvidence,
    VenueLedgerEvidence,
    VenueWalletLedgerWindow,
)
from custos.engines.nautilus.cash_inventory import book_mid, cash_inventory, scoped_balances
from custos.engines.nautilus.cex_recovery import (
    CexFundingWindow,
    CexTerminalOrder,
    recovery_credential_digest,
)
from custos.engines.nautilus.external_target_flat_observation import VenueFlatObservation
from custos.engines.nautilus.ledger_http import (
    ReadOnlyVenueHttp,
    VenueLedgerError,
    decimal,
    period_bounds,
    rows,
    timestamp_ms,
)
from custos.engines.nautilus.okx_bill_window import (
    FundingWindowBudget,
    OkxFundingBillWindow,
    OkxTradingBillWindow,
    collect_funding_bill_window,
    collect_trading_bill_window,
)
from custos.engines.nautilus.okx_cash_flow_mapping import map_main_account_transfers
from custos.engines.nautilus.okx_withdrawal_window import (
    OkxWithdrawalWindow,
    collect_withdrawal_window,
)
from custos.engines.nautilus.venue_config import require_credential, venue_options

_HOSTS = {
    "global": "https://openapi.okx.com",
    "eea": "https://eea.okx.com",
    "us": "https://us.okx.com",
}
_RECOVERY_ALGO_TYPES = (
    "conditional",
    "oco",
    "trigger",
    "move_order_stop",
    "chase",
    "iceberg",
    "twap",
    "smart_iceberg",
)


class OkxVenueLedgerSource:
    def __init__(self, spec: dict, credential: dict, *, direct: bool = False) -> None:
        from custos.engines.nautilus.venue_okx import build_instrument_id_strings

        mode = spec.get("trading_mode")
        if mode not in {"testnet", "live"}:
            raise VenueLedgerError("OKX independent ledger requires testnet or live")
        options = venue_options(spec, {"region", "margin_mode"})
        region = options.get("region", "global")
        if region not in _HOSTS:
            raise VenueLedgerError("unsupported OKX ledger region")
        self._http = ReadOnlyVenueHttp(_HOSTS[region], direct=direct)
        self._funding_http = ReadOnlyVenueHttp(_HOSTS[region], minimum_interval=1.0, direct=direct)
        self._funding_window_lock = threading.Lock()
        self._credential = {
            key: require_credential(credential, key)
            for key in ("api_key", "api_secret", "api_passphrase")
        }
        self._leverage = spec.get("leverage", 1)
        self._margin = options.get("margin_mode", "cross")
        self._demo = mode == "testnet"
        self._perpetual = spec["connector"] == "okx_perpetual"
        # The account balance endpoint reads the unified trading account.
        self._wallet_type = "trading"
        self._kind = "SWAP" if self._perpetual else "SPOT"
        self._symbols = tuple(
            value.removesuffix(".OKX") for value in build_instrument_id_strings(spec)
        )

    def validate_account(self) -> None:
        config = rows(self._get("/api/v5/account/config", {}))
        if len(config) != 1 or config[0].get("posMode") != "net_mode":
            raise VenueLedgerError("OKX execution requires a verified net-mode account")
        if self._perpetual:
            for symbol in self._symbols:
                values = rows(
                    self._get(
                        "/api/v5/account/leverage-info", {"instId": symbol, "mgnMode": self._margin}
                    )
                )
                if not values or any(
                    decimal(row.get("lever"), "leverage") != self._leverage for row in values
                ):
                    raise VenueLedgerError(
                        "OKX account leverage differs from the signed deployment; configure it before starting"
                    )

    def _headers(self, path: str, params: dict[str, object], *, private: bool):
        headers = {}
        if private:
            timestamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            query = urllib.parse.urlencode(params)
            target = path + ("?" + query if query else "")
            signature = base64.b64encode(
                hmac.new(
                    self._credential["api_secret"].encode(),
                    (timestamp + "GET" + target).encode(),
                    hashlib.sha256,
                ).digest()
            ).decode()
            headers = {
                "OK-ACCESS-KEY": self._credential["api_key"],
                "OK-ACCESS-SIGN": signature,
                "OK-ACCESS-TIMESTAMP": timestamp,
                "OK-ACCESS-PASSPHRASE": self._credential["api_passphrase"],
            }
        if self._demo:
            headers["x-simulated-trading"] = "1"
        return headers

    def _get(self, path: str, params: dict[str, object], *, private: bool = True):
        return self._http.get(path, params, self._headers(path, params, private=private))

    def _get_exact(self, path: str, params: dict[str, object], *, private: bool = True):
        response = self._http.get_exact(path, params, self._headers(path, params, private=private))
        return self._checked_exact_response(response)

    def _get_funding_exact(self, path: str, params: dict[str, object], *, private: bool = True):
        response = self._funding_http.get_exact(
            path, params, self._headers(path, params, private=private)
        )
        return self._checked_exact_response(response)

    def _checked_exact_response(self, response):
        pending = [response.data]
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                pending.extend(value.keys())
                pending.extend(value.values())
            elif isinstance(value, list):
                pending.extend(value)
            elif isinstance(value, str) and any(
                secret in value for secret in self._credential.values()
            ):
                raise VenueLedgerError("OKX response contains credential material")
        return response

    async def collect_funding_bills(
        self, start: datetime, end: datetime, *, expected_uid: str, expected_main_uid: str
    ) -> OkxFundingBillWindow:
        budget = FundingWindowBudget()
        try:
            result = await asyncio.to_thread(
                self._collect_funding_bills, start, end, expected_uid, expected_main_uid, budget
            )
        except asyncio.CancelledError:
            budget.cancelled.set()
            raise
        budget.check()
        return result

    def _collect_funding_bills(self, start, end, expected_uid, expected_main_uid, budget):
        # The worker owns the lock even if its awaiting task is cancelled.
        if not self._funding_window_lock.acquire(timeout=budget.remaining()):
            raise VenueLedgerError("OKX funding window exceeded its time budget")
        try:
            budget.check()
            self._funding_http.before_request = budget.check
            return collect_funding_bill_window(
                self._get_funding_exact,
                start,
                end,
                expected_uid=expected_uid,
                expected_main_uid=expected_main_uid,
                trading_mode="testnet" if self._demo else "live",
                api_origin=self._http.base_url,
                budget=budget,
            )
        finally:
            self._funding_http.before_request = None
            self._funding_window_lock.release()

    async def collect_trading_bills(
        self, start: datetime, end: datetime, *, expected_uid: str, expected_main_uid: str
    ) -> OkxTradingBillWindow:
        return await asyncio.to_thread(
            collect_trading_bill_window,
            self._get_exact,
            start,
            end,
            expected_uid=expected_uid,
            expected_main_uid=expected_main_uid,
            trading_mode="testnet" if self._demo else "live",
            api_origin=self._http.base_url,
        )

    async def collect_withdrawal_details(
        self, start: datetime, end: datetime, *, expected_uid: str, expected_main_uid: str
    ) -> OkxWithdrawalWindow:
        budget = FundingWindowBudget(label="withdrawal")
        try:
            result = await asyncio.to_thread(
                self._collect_withdrawal_details,
                start,
                end,
                expected_uid,
                expected_main_uid,
                budget,
            )
        except asyncio.CancelledError:
            budget.cancelled.set()
            raise
        budget.check()
        return result

    def _collect_withdrawal_details(self, start, end, expected_uid, expected_main_uid, budget):
        if not self._funding_window_lock.acquire(timeout=budget.remaining()):
            raise VenueLedgerError("OKX withdrawal window exceeded its time budget")
        try:
            budget.check()
            self._funding_http.before_request = budget.check
            return collect_withdrawal_window(
                self._get_funding_exact,
                start,
                end,
                expected_uid=expected_uid,
                expected_main_uid=expected_main_uid,
                trading_mode="testnet" if self._demo else "live",
                api_origin=self._http.base_url,
                budget=budget,
            )
        finally:
            self._funding_http.before_request = None
            self._funding_window_lock.release()

    async def observe_flat(self, *, connector: str, pair: str) -> VenueFlatObservation:
        symbol = pair + "-SWAP"
        if not self._perpetual or connector != "okx_perpetual" or symbol not in self._symbols:
            raise VenueLedgerError("OKX flat observation differs from ledger scope")
        return await asyncio.to_thread(self._observe_flat, symbol, pair)

    @property
    def recovery_connector(self) -> str:
        return "okx_perpetual" if self._perpetual else "okx"

    @property
    def recovery_mode(self) -> str:
        return "testnet" if self._demo else "live"

    @property
    def recovery_credential(self) -> str:
        return recovery_credential_digest(
            self._http.base_url, self.recovery_mode, self._credential["api_key"]
        )

    async def validate_recovery_account(self) -> None:
        if not self._demo or not self._perpetual:
            raise VenueLedgerError("OKX observer requires Demo perpetual swaps")
        config = rows(await asyncio.to_thread(self._get, "/api/v5/account/config", {}))
        if len(config) != 1 or config[0].get("posMode") != "net_mode":
            raise VenueLedgerError("OKX observer requires a net-mode account")
        if config[0].get("perm") != "read_only":
            raise VenueLedgerError("OKX observer requires a read-only venue key")

    async def observe_recovery_flat(self, *, connector: str, pair: str) -> VenueFlatObservation:
        symbol = pair + "-SWAP"
        if (
            not self._perpetual
            or connector != self.recovery_connector
            or self._symbols != (symbol,)
        ):
            raise VenueLedgerError("OKX recovery flat observation differs from the bound pair")
        return await asyncio.to_thread(
            self._observe_flat, symbol, pair, algo_types=_RECOVERY_ALGO_TYPES
        )

    async def recovery_order(self, pair: str, client_order_id: str) -> CexTerminalOrder | None:
        symbol = pair + "-SWAP"
        if not self._perpetual or self._symbols != (symbol,):
            raise VenueLedgerError("OKX recovery order lookup differs from the bound pair")
        return await asyncio.to_thread(self._recovery_order, symbol, client_order_id)

    def _recovery_order(self, symbol: str, client_order_id: str) -> CexTerminalOrder | None:
        found = rows(
            self._get("/api/v5/trade/order", {"instId": symbol, "clOrdId": client_order_id})
        )
        if (
            len(found) != 1
            or found[0].get("instId") != symbol
            or found[0].get("clOrdId") != client_order_id
        ):
            raise VenueLedgerError("OKX recovery order response lacks an exact identity")
        row = found[0]
        if row.get("state") not in {"filled", "canceled", "mmp_canceled"}:
            return None
        contracts = decimal(row.get("accFillSz"), "accFillSz")
        quantity = contracts * self._multiplier(symbol) if contracts else contracts
        return CexTerminalOrder(
            client_order_id, row.get("ordId"), quantity, timestamp_ms(row.get("uTime"))
        )

    def _observe_flat(
        self,
        symbol: str,
        pair: str,
        *,
        algo_types: tuple[str, ...] = ("conditional", "oco", "trigger", "move_order_stop"),
    ) -> VenueFlatObservation:
        positions = self._flat_positions(symbol)
        ordinary = rows(
            self._get(
                "/api/v5/trade/orders-pending",
                {"instType": "SWAP", "instId": symbol, "limit": 100},
            )
        )
        conditional = []
        for order_type in algo_types:
            conditional.extend(
                rows(
                    self._get(
                        "/api/v5/trade/orders-algo-pending",
                        {"ordType": order_type, "instId": symbol, "limit": 100},
                    )
                )
            )
        if any(row.get("instId") != symbol for row in ordinary + conditional):
            raise VenueLedgerError("OKX flat observation contains another instrument")
        last_positions = self._flat_positions(symbol)
        if positions != last_positions:
            raise VenueLedgerError("OKX position changed during flat observation")
        observed = rows(self._get("/api/v5/public/time", {}, private=False))
        if len(observed) != 1:
            raise VenueLedgerError("OKX flat observation time is ambiguous")
        return VenueFlatObservation(
            source="venue_api",
            connector="okx_perpetual",
            pair=pair,
            observed_at=timestamp_ms(observed[0].get("ts")),
            positions_complete=True,
            orders_complete=True,
            open_positions=len(last_positions),
            open_orders=len(ordinary) + len(conditional),
        )

    def _flat_positions(self, symbol: str) -> tuple[tuple[str, str, Decimal], ...]:
        positions = rows(self._get("/api/v5/account/positions", {"instId": symbol}))
        if any(row.get("instId") != symbol for row in positions):
            raise VenueLedgerError("OKX flat observation contains another instrument")
        return tuple(
            sorted(
                (str(row.get("posId") or ""), str(row.get("posSide") or ""), quantity)
                for row in positions
                if (quantity := decimal(row.get("pos"), "position")) != 0
            )
        )

    def _history(self, path: str, params: dict[str, object], start: int, end: int) -> list[dict]:
        result = {}
        cursor = None
        seen_cursors = set()
        for _ in range(1000):
            query = {**params, "begin": start, "end": end, "limit": 100}
            if cursor is not None:
                query["after"] = cursor
            page = rows(self._get(path, query))
            if len(page) > 100:
                raise VenueLedgerError("OKX history exceeded its page size")
            for row in page:
                if "instId" in params and row.get("instId") != params["instId"]:
                    raise VenueLedgerError("OKX history contains a different instrument")
                identity = str(row.get("billId", ""))
                if not identity:
                    raise VenueLedgerError("OKX history has no bill identity")
                if identity in result and result[identity] != row:
                    raise VenueLedgerError("OKX history changed within one collection")
                result[identity] = row
            if len(page) < 100:
                return [row for row in result.values() if start <= int(row["ts"]) <= end]
            next_cursor = str(page[-1].get("billId", ""))
            if next_cursor in seen_cursors:
                raise VenueLedgerError("OKX history cursor did not advance")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise VenueLedgerError("OKX history exceeded bounded pagination")

    def _closed_position_pnl(self, symbol: str, start: int, end: int) -> list[dict]:
        # This endpoint pages by update time, unlike fills/bills which page by bill ID.
        result = {}
        cursor = end + 1
        for _ in range(1000):
            page = rows(
                self._get(
                    "/api/v5/account/positions-history",
                    {
                        "instType": "SWAP",
                        "instId": symbol,
                        "after": cursor,
                        "limit": 100,
                    },
                )
            )
            for row in page:
                at = int(row["uTime"])
                if row.get("instId") != symbol or at >= cursor:
                    raise VenueLedgerError("OKX position history escaped its instrument/cursor")
                if at < start:
                    continue
                if row.get("type") == "1":
                    continue  # Native PositionClosed is emitted only on a complete close.
                if row.get("type") != "2" or decimal(row["liqPenalty"], "liquidation penalty"):
                    raise VenueLedgerError(
                        "OKX liquidation/ADL requires independent loss reconciliation"
                    )
                currency = str(row["ccy"])
                if currency not in SUPPORTED_CURRENCIES:
                    raise VenueLedgerError("OKX position settlement currency is unsupported")
                # Gross, deliberately. ``fee`` on this row is the position's
                # accumulated commission, and every one of those commissions is
                # already emitted as its own ``commission`` row from the fills
                # below. Folding it in here would report the same money twice.
                pnl = decimal(row["pnl"], "position PnL")
                identity = f"position:{symbol}:{row['posId']}:{row['cTime']}:{at}"
                value = {
                    "fee_id": identity,
                    "kind": "realized_pnl_credit" if pnl >= 0 else "realized_pnl_debit",
                    "amount": str(abs(pnl)),
                    "currency": currency,
                    "occurred_at": timestamp_ms(at).isoformat(),
                }
                if identity in result and result[identity] != value:
                    raise VenueLedgerError("OKX position history changed during collection")
                result[identity] = value
            if len(page) < 100 or min(int(row["uTime"]) for row in page) < start:
                return list(result.values())
            cursor = min(int(row["uTime"]) for row in page)
        raise VenueLedgerError("OKX position history exceeded bounded pagination")

    def _multiplier(self, symbol: str) -> Decimal:
        if not self._perpetual:
            return Decimal(1)
        data = rows(
            self._get(
                "/api/v5/public/instruments", {"instType": "SWAP", "instId": symbol}, private=False
            )
        )
        if (
            len(data) != 1
            or data[0].get("instId") != symbol
            or data[0].get("ctType") != "linear"
            or data[0].get("ctValCcy") != symbol.split("-")[0]
        ):
            raise VenueLedgerError("OKX contract units are not a supported linear base quantity")
        value = decimal(data[0].get("ctVal"), "ctVal") * decimal(
            data[0].get("ctMult") or "1", "ctMult"
        )
        if value <= 0:
            raise VenueLedgerError("OKX contract multiplier is invalid")
        return value

    async def collect(self, coverage_from: datetime, closed_at: datetime) -> VenueLedgerEvidence:
        return await asyncio.to_thread(self._collect, coverage_from, closed_at)

    async def collect_recovery(self, start: datetime, cutoff: datetime) -> VenueLedgerEvidence:
        return await asyncio.to_thread(self._collect, start, cutoff, include_wallet=True)

    async def collect_recovery_funding(self, start: datetime, end: datetime) -> CexFundingWindow:
        config = rows(
            (await asyncio.to_thread(self._get_funding_exact, "/api/v5/account/config", {})).data
        )
        if len(config) != 1:
            raise VenueLedgerError("OKX funding account is ambiguous")
        window = await self.collect_funding_bills(
            start,
            end,
            expected_uid=config[0].get("uid"),
            expected_main_uid=config[0].get("mainUid"),
        )
        movements = []
        for document in window.raw_bills:
            row = json.loads(document)
            if decimal(row["balChg"], "funding bill balance change"):
                movements.append(
                    {
                        "venue_id": row["billId"],
                        "venue_kind": row["type"],
                        "currency": row["ccy"],
                        "amount_delta": row["balChg"],
                        "occurred_at": timestamp_ms(row["ts"]).isoformat(),
                    }
                )
        return CexFundingWindow(
            window.source_profile, window.custody_scope, window.content_digest, tuple(movements)
        )

    def _wallet_bill_window(self, start: datetime, end: datetime) -> VenueWalletLedgerWindow:
        config = rows(self._get("/api/v5/account/config", {}))
        if len(config) != 1:
            raise VenueLedgerError("OKX wallet account is ambiguous")
        window = collect_trading_bill_window(
            self._get_exact,
            start,
            end,
            expected_uid=config[0].get("uid"),
            expected_main_uid=config[0].get("mainUid"),
            trading_mode=self.recovery_mode,
            api_origin=self._http.base_url,
        )
        movements = []
        for document in window.raw_bills:
            row = json.loads(document)
            delta = decimal(row.get("balChg"), "wallet balance change")
            # A derivatives bill can be present without a corresponding cash change.
            if delta:
                kind = row.get("type")
                subtype = row.get("subType")
                if not all(
                    isinstance(value, str) and value.isascii() and value.isdigit()
                    for value in (kind, subtype)
                ):
                    raise VenueLedgerError("OKX bill has an invalid venue kind")
                movements.append(
                    {
                        "venue_id": row["billId"],
                        "venue_kind": f"{kind}:{subtype}",
                        "currency": row["ccy"],
                        "amount_delta": format(delta, "f"),
                        "occurred_at": timestamp_ms(row["ts"]).isoformat(),
                    }
                )
        return VenueWalletLedgerWindow(window.wallet_type, window.content_digest, movements)

    def _collect(
        self, start: datetime, end: datetime, *, include_wallet: bool = False
    ) -> VenueLedgerEvidence:
        begin, finish = period_bounds(start, end)
        if datetime.now(UTC) - start > timedelta(days=89):
            raise VenueLedgerError("OKX ledger interval exceeds supported history retention")
        observed = timestamp_ms(rows(self._get("/api/v5/public/time", {}, private=False))[0]["ts"])
        if observed < end:
            raise VenueLedgerError("OKX time has not reached the requested close")
        collection_started = observed
        account = rows(self._get("/api/v5/account/balance", {}))
        if len(account) != 1:
            raise VenueLedgerError("OKX account snapshot is ambiguous")
        balances = []
        for row in rows(account[0].get("details")):
            currency = str(row.get("ccy", ""))
            if self._perpetual and currency not in {
                symbol.split("-")[1] for symbol in self._symbols
            }:
                continue
            total = decimal(row.get("cashBal"), "cashBal")
            if currency not in SUPPORTED_CURRENCIES:
                if total:
                    raise VenueLedgerError("OKX balance currency is unsupported")
                continue
            available = decimal(row.get("availBal") or row.get("availEq"), "available balance")
            balances.append(
                {
                    "wallet_type": self._wallet_type,
                    "sub_account": None,
                    "asset": currency,
                    "currency": currency,
                    "total": str(total),
                    "available": str(available),
                }
            )
        positions, fills, fees = [], [], []
        valuation_positions = []
        for symbol in self._symbols:
            multiplier = self._multiplier(symbol)
            quote = symbol.split("-")[1]
            if self._perpetual:
                for row in rows(self._get("/api/v5/account/positions", {"instId": symbol})):
                    qty = decimal(row.get("pos"), "position")
                    if not qty:
                        continue
                    side = row.get("posSide")
                    if side not in {"net", "long", "short"}:
                        raise VenueLedgerError("OKX position side is unknown")
                    positions.append(
                        {
                            "venue_position_id": str(row["posId"]),
                            "instrument": symbol + ".OKX",
                            "side": "sell"
                            if side == "short" or (side == "net" and qty < 0)
                            else "buy",
                            "quantity": str(abs(qty) * multiplier),
                            "avg_entry_price": str(decimal(row.get("avgPx"), "avgPx")),
                            "currency": quote,
                        }
                    )
                    mark = decimal(row.get("markPx"), "markPx")
                    if mark <= 0:
                        raise VenueLedgerError("OKX position mark must be positive")
                    position = positions[-1]
                    valuation_positions.append(
                        {
                            "instrument": position["instrument"],
                            "currency": quote,
                            "quantity": str(
                                abs(qty) * multiplier * (-1 if position["side"] == "sell" else 1)
                            ),
                            "avg_entry_price": position["avg_entry_price"],
                            "mark_price": str(mark),
                        }
                    )
            if self._perpetual:
                fees.extend(self._closed_position_pnl(symbol, begin, finish))
            trades = self._history(
                "/api/v5/trade/fills-history",
                {"instType": self._kind, "instId": symbol},
                begin,
                # OKX filters ts (record generation), not fillTime. Include
                # records available at collection time, then select executions
                # by the requested half-open business window below.
                int(collection_started.timestamp() * 1000),
            )
            for row in trades:
                executed_at = timestamp_ms(row.get("fillTime"))
                if not start <= executed_at < end:
                    continue
                fee_currency = str(row.get("feeCcy", ""))
                if fee_currency not in SUPPORTED_CURRENCIES:
                    raise VenueLedgerError("OKX fee currency is unsupported")
                fee = -decimal(row.get("fee"), "fee")
                trade_id, at = str(row["tradeId"]), executed_at.isoformat()
                fills.append(
                    {
                        "venue_trade_id": trade_id,
                        "venue_order_id": str(row["ordId"]),
                        "instrument": symbol + ".OKX",
                        "side": str(row["side"]),
                        "quantity": str(decimal(row["fillSz"], "fillSz") * multiplier),
                        "price": str(decimal(row["fillPx"], "fillPx")),
                        "fee": str(fee),
                        "currency": quote,
                        "fee_currency": fee_currency,
                        "occurred_at": at,
                    }
                )
                fees.append(
                    {
                        "fee_id": f"trade:{symbol}:{trade_id}:commission",
                        "kind": "commission",
                        "currency": fee_currency,
                        "amount": str(fee),
                        "occurred_at": at,
                    }
                )
        if self._perpetual:
            for row in self._history(
                "/api/v5/account/bills-archive", {"instType": "SWAP", "type": "8"}, begin, finish
            ):
                if row.get("instId") not in self._symbols:
                    continue
                currency = str(row.get("ccy", ""))
                if currency not in SUPPORTED_CURRENCIES:
                    raise VenueLedgerError("OKX funding currency is unsupported")
                fees.append(
                    {
                        "fee_id": "funding:" + str(row["billId"]),
                        "kind": "funding_cost"
                        if decimal(row["balChg"], "funding balance change") <= 0
                        else "funding_credit",
                        "currency": currency,
                        "amount": str(abs(decimal(row["balChg"], "funding balance change"))),
                        "occurred_at": timestamp_ms(row["ts"]).isoformat(),
                    }
                )
        inventory = None
        if not self._perpetual:
            quotes = {symbol.split("-")[1] for symbol in self._symbols}
            if len(quotes) != 1:
                raise VenueLedgerError("cash inventory needs one valuation currency")
            quote = next(iter(quotes))
            prices = {}
            for symbol in self._symbols:
                ticker = rows(self._get("/api/v5/market/ticker", {"instId": symbol}, private=False))
                if len(ticker) != 1 or ticker[0].get("instId") != symbol:
                    raise VenueLedgerError("OKX spot quote is missing or ambiguous")
                prices[symbol.split("-")[0]] = book_mid(
                    ticker[0].get("bidPx"), ticker[0].get("askPx")
                )
            inventory = cash_inventory(
                scoped_balances(balances, self._wallet_type, None), quote, prices
            )
        wallet = self._wallet_bill_window(start, end) if include_wallet else None
        observed = timestamp_ms(rows(self._get("/api/v5/public/time", {}, private=False))[0]["ts"])
        watermark = hashlib.sha256(
            json.dumps(
                [
                    balances,
                    positions,
                    fills,
                    fees,
                    valuation_positions,
                    inventory,
                    collection_started.isoformat(),
                    observed.isoformat(),
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return VenueLedgerEvidence(
            venue="OKX",
            source="venue_api",
            watermark=watermark,
            coverage_from=start,
            observed_through=observed,
            completeness={
                key: True
                for key in (
                    "balances_complete",
                    "positions_complete",
                    "fills_complete",
                    "fees_complete",
                )
            }
            # Transfer and deposit history is not collected yet, so the
            # snapshot must not claim its cash flows are complete.
            | {"cash_flows_complete": False},
            balances=balances,
            positions=positions,
            fills=fills,
            fees=fees,
            valuation_collection_started_at=collection_started,
            venue_wallet_balances={
                row["currency"]: row["total"]
                for row in scoped_balances(balances, self._wallet_type, None)
            },
            valuation_wallet_type=self._wallet_type,
            valuation_positions=valuation_positions,
            cash_inventory=inventory,
            wallet_ledger=wallet,
        )


class OwnedOkxVenueLedgerSource(OkxVenueLedgerSource):
    def __init__(
        self, spec: dict, credential: dict, *, ledger_owner: OkxLedgerObservationOwner
    ) -> None:
        if not isinstance(ledger_owner, OkxLedgerObservationOwner):
            raise VenueLedgerError("normal OKX collection requires its resolved owner")
        super().__init__(spec, credential)
        signed_spec = json.loads(ledger_owner._context_bytes)["spec"]
        scope = spec.get("credential_scope") or {}
        if (
            ledger_owner.api_origin != self._http.base_url
            or ledger_owner._authority != EngineLifecycleAuthority.from_spec(spec)
            or str(scope.get("scope_id")) != str(ledger_owner.scope_id)
            or scope.get("scope_digest") != ledger_owner.scope_digest
            or any(
                spec.get(key) != signed_spec.get(key)
                for key in ("connector", "pairs", "leverage", "nautilus_config")
            )
        ):
            raise VenueLedgerError("normal OKX collection differs from its owner scope")
        ledger_owner.assert_current()
        self._ledger_owner = ledger_owner
        self._collection_lock = threading.Lock()

    async def collect(self, coverage_from: datetime, closed_at: datetime) -> OwnedOkxLedgerEvidence:
        budget = FundingWindowBudget(label="ledger")
        try:
            result = await asyncio.to_thread(self._collect_owned, coverage_from, closed_at, budget)
        except asyncio.CancelledError:
            budget.cancelled.set()
            raise
        budget.check()
        return result

    def _collect_owned(self, start, end, budget):
        owner = self._ledger_owner

        def guard():
            budget.check()
            owner.assert_current()
            budget.check()

        while not self._collection_lock.acquire(timeout=min(0.05, budget.remaining())):
            guard()
        try:
            guard()
            self._http.before_request = guard
            binding = None

            def get_exact(path, params, *, private=True):
                nonlocal binding
                guard()
                response = self._get_exact(path, params, private=private)
                guard()
                if path == "/api/v5/account/config":
                    binding = owner.observe_account(response)
                return response

            get_exact("/api/v5/account/config", {})
            raw = collect_trading_bill_window(
                get_exact,
                start,
                end,
                expected_uid=binding.uid,
                expected_main_uid=binding.main_uid,
                trading_mode="testnet" if self._demo else "live",
                api_origin=self._http.base_url,
            )
            mapping = map_main_account_transfers(
                raw, api_origin=self._http.base_url, trading_mode=raw.trading_mode
            )
            evidence = super()._collect(start, end)
            get_exact("/api/v5/account/config", {})
            guard()
            flows = [
                {**row, "from": dict(row["from"]), "to": dict(row["to"])}
                for row in mapping.cash_flows
            ]
            watermark = hashlib.sha256(
                json.dumps(
                    [
                        evidence.watermark,
                        raw.content_digest,
                        mapping.profile,
                        flows,
                        [(row.bill_id, row.reason) for row in mapping.unmapped],
                        asdict(binding),
                    ],
                    sort_keys=True,
                    separators=(",", ":"),
                    default=str,
                ).encode()
            ).hexdigest()
            evidence = replace(
                evidence,
                watermark=watermark,
                cash_flows=mapping.cash_flows,
                completeness={**evidence.completeness, "cash_flows_complete": False},
            )
            return OwnedOkxLedgerEvidence(evidence, owner, binding, raw, mapping)
        finally:
            self._http.before_request = None
            self._collection_lock.release()
