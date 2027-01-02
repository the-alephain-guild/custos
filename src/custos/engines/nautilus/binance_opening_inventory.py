"""One Binance USD-M account state, read twice around one exchange time.

Binance has no request that returns the whole account at once. The collector reads
the balances, positions, modes and both kinds of open orders, then the exchange
clock, then the same four again. Two equal states around that time are one capture;
anything else is reported without one and proves nothing. Only fields that do not
move with the market price are compared.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from typing import Any, Protocol

from pydantic import ValidationError

from custos.core.log import get_logger
from custos.core.opening_inventory_contract import (
    BINANCE_BALANCE_NAMESPACE,
    BINANCE_CAPTURE_API,
    BINANCE_CAPTURE_MODEL,
    BINANCE_CASH_MAPPING,
    BINANCE_READ_WINDOW_MAX_MS,
    BINANCE_SETTLEMENT_CURRENCY,
    COMPLETENESS_FIELDS,
    MAX_INVENTORY_ROWS,
    Balance,
    BinanceBracketCapture,
    Liability,
    Observation,
    OpeningInventory,
    Order,
    Position,
    native_capture_token,
    unavailable_inventory_read,
    unavailable_opening_inventory,
)
from custos.core.opening_observation import ObservationClockUnreliable
from custos.core.runner_fact import (
    RunnerFactAuthority,
    RunnerFactContractError,
    _canonical_json_bytes,
    _signed_decimal,
)
from custos.core.utc_time import render_utc_nanos

_log = get_logger("custos.binance-opening-inventory")

MAX_BRACKET_ATTEMPTS = 3
# The venue counts request weight per address and minute; half of it stays free for
# orders and safety actions, so above this no reading is repeated.
REPEAT_WEIGHT_LIMIT = 1200
MAX_CLOCK_SKEW_MS = 1000
RELEASE_CAPTURE_SPACING_MS = 5000
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,256}")


class BinanceClockSkewError(ObservationClockUnreliable):
    """This host's clock and the exchange's differ too much to sign an observation."""


class BinanceAccountReads(Protocol):
    """The venue reads of one account, blocking; call them off the event loop."""

    @property
    def used_weight(self) -> int | None: ...

    def opening_account(self) -> Mapping[str, Any]: ...
    def opening_account_config(self) -> Mapping[str, Any]: ...
    def opening_orders(self) -> list[dict[str, Any]]: ...
    def opening_algo_orders(self) -> list[dict[str, Any]]: ...
    def server_time_ms(self) -> int: ...


@dataclass(frozen=True, slots=True)
class BinanceInventoryScope:
    authority: RunnerFactAuthority
    connector: str
    account_uid: int
    runtime_artifact_digest: str

    @property
    def source(self) -> dict[str, Any]:
        return {
            "kind": "binance_usdm_account",
            "network": "testnet" if self.authority.trading_mode == "testnet" else "mainnet",
            "account_uid": self.account_uid,
        }


@dataclass(frozen=True, slots=True)
class BinanceOpeningAccountInventory:
    scope: BinanceInventoryScope
    inventory: Mapping[str, Any]
    # The two readings differed, so another capture soon may still be complete.
    boundary_unverified: bool
    # The request budget leaves room for that other capture.
    repeat_wanted: bool = False


@dataclass(frozen=True, slots=True)
class _State:
    """One reading of the account, reduced to what the market price does not move."""

    assets: tuple[tuple[str, str, int], ...]
    positions: tuple[tuple[str, str, str, int], ...]
    orders: tuple[tuple[Any, ...], ...]
    multi_assets_margin: bool
    dual_side_position: bool

    @property
    def digest(self) -> str:
        return sha256(
            _canonical_json_bytes(
                {
                    "assets": [list(row) for row in self.assets],
                    "positions": [list(row) for row in self.positions],
                    "orders": [list(row) for row in self.orders],
                    "multi_assets_margin": self.multi_assets_margin,
                    "dual_side_position": self.dual_side_position,
                }
            )
        ).hexdigest()


def _text(row: Mapping[str, Any], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value:
        raise RunnerFactContractError(f"Binance account row has no {field}")
    return value


def _integer(row: Mapping[str, Any], field: str) -> int:
    value = row.get(field)
    if type(value) is not int or value < 0:
        raise RunnerFactContractError(f"Binance account row has no exact {field}")
    return value


def _amount(row: Mapping[str, Any], field: str) -> str:
    return _signed_decimal(_text(row, field), f"Binance {field}", bounded=True)


def _optional_price(row: Mapping[str, Any], field: str) -> str | None:
    value = row.get(field)
    if value is None or value == "":
        return None
    price = _amount(row, field)
    # The venue writes 0 where an order has no such price.
    return None if price == "0" else price


def _flag(row: Mapping[str, Any], field: str) -> bool:
    value = row.get(field)
    if type(value) is not bool:
        raise RunnerFactContractError(f"Binance account configuration has no {field}")
    return value


def _rows(value: object, field: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise RunnerFactContractError(f"Binance {field} is not a list of rows")
    return value


def _order(row: Mapping[str, Any], *, algo: bool) -> tuple[Any, ...]:
    number = _integer(row, "algoId" if algo else "orderId")
    client = row.get("clientAlgoId" if algo else "clientOrderId")
    if algo and row.get("closePosition") is True and row.get("quantity") in (None, ""):
        # It closes whatever is open when it triggers and names no quantity of its own.
        row = {**row, "quantity": "0"}
    return (
        f"{'algo' if algo else 'order'}:{number}",
        _text(row, "symbol"),
        _text(row, "side"),
        _text(row, "orderType" if algo else "type"),
        _text(row, "algoStatus" if algo else "status"),
        _amount(row, "quantity" if algo else "origQty"),
        # A conditional order fills nothing itself; what it triggers is an ordinary order.
        "0" if algo else _amount(row, "executedQty"),
        _optional_price(row, "price"),
        _optional_price(row, "triggerPrice" if algo else "stopPrice"),
        client if isinstance(client, str) and _IDENTIFIER.fullmatch(client) else None,
    )


def _read_state(reads: BinanceAccountReads) -> _State:
    account = reads.opening_account()
    config = reads.opening_account_config()
    ordinary = reads.opening_orders()
    conditional = reads.opening_algo_orders()
    if not isinstance(account, Mapping) or not isinstance(config, Mapping):
        raise RunnerFactContractError("Binance account response is not an object")
    assets = tuple(
        sorted(
            (_text(row, "asset"), _amount(row, "walletBalance"), _integer(row, "updateTime"))
            for row in _rows(account.get("assets"), "assets")
        )
    )
    positions = tuple(
        sorted(
            row
            for row in (
                (
                    _text(row, "symbol"),
                    _text(row, "positionSide"),
                    _amount(row, "positionAmt"),
                    _integer(row, "updateTime"),
                )
                for row in _rows(account.get("positions"), "positions")
            )
            if row[2] != "0"
        )
    )
    orders = tuple(
        sorted(
            [_order(row, algo=False) for row in _rows(ordinary, "open orders")]
            + [_order(row, algo=True) for row in _rows(conditional, "open conditional orders")],
            key=lambda row: row[0],
        )
    )
    return _State(
        assets,
        positions,
        orders,
        _flag(config, "multiAssetsMargin"),
        _flag(config, "dualSidePosition"),
    )


@dataclass(frozen=True, slots=True)
class _Bracket:
    state: _State
    server_time_ms: int
    read_window_ms: int
    started_ns: int
    ended_ns: int
    equal: bool


class BinanceOpeningInventoryCollector:
    """Collects one account's opening inventory for one deployment in this process."""

    def __init__(
        self,
        scope: BinanceInventoryScope,
        reads: BinanceAccountReads,
        *,
        clock_ns: Callable[[], int] = time.time_ns,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.scope = scope
        self._reads = reads
        self._clock_ns = clock_ns
        self._monotonic_ns = monotonic_ns
        self._sleep = sleep
        # The exchange times of the last two consecutive openable captures.
        self._openable: tuple[int | None, int | None] = (None, None)
        self._started_ns: int | None = None
        self.repeat_wanted = False

    async def collect(self) -> BinanceOpeningAccountInventory:
        self.repeat_wanted = False
        self._started_ns = None
        started = self._monotonic_ns()
        try:
            result = await asyncio.to_thread(self._collect)
        except BaseException:
            self._openable = (None, None)
            raise
        self.repeat_wanted = result.repeat_wanted
        capture = result.inventory["native_capture"]
        self._openable = (
            (self._openable[1], capture["server_time_ms"])
            if result.inventory["inventory_complete"]
            else (None, None)
        )
        self._started_ns = started
        return result

    @property
    def release_ready(self) -> bool:
        """Two consecutive captures were openable, far enough apart to outlast a lagging replica."""

        from custos.core.runtime_handoff_flat import OPENING_OBSERVATION_MAX_AGE_SECONDS

        earlier, later = self._openable
        limit = OPENING_OBSERVATION_MAX_AGE_SECONDS * 10**9
        return (
            earlier is not None
            and later is not None
            and later - earlier >= RELEASE_CAPTURE_SPACING_MS
            and self._started_ns is not None
            and 0 <= self._monotonic_ns() - self._started_ns <= limit
            and -MAX_CLOCK_SKEW_MS * 10**6 <= self._clock_ns() - later * 10**6 <= limit
        )

    def _collect(self) -> BinanceOpeningAccountInventory:
        for attempt in range(1, MAX_BRACKET_ATTEMPTS + 1):
            bracket = self._bracket()
            if bracket.equal or attempt == MAX_BRACKET_ATTEMPTS:
                break
            if not self._may_repeat():
                break
        self._wait_for(bracket.server_time_ms)
        return BinanceOpeningAccountInventory(
            self.scope,
            _inventory(self.scope, bracket),
            not bracket.equal,
            not bracket.equal and self._may_repeat(),
        )

    def _may_repeat(self) -> bool:
        weight = self._reads.used_weight
        if weight is None or weight <= REPEAT_WEIGHT_LIMIT:
            return True
        _log.warning("binance_opening_repeat_skipped", used_weight=weight)
        return False

    def _bracket(self) -> _Bracket:
        started_ns, started = self._clock_ns(), self._monotonic_ns()
        first = _read_state(self._reads)
        asked_ns = self._clock_ns()
        server_time_ms = self._reads.server_time_ms()
        answered_ns = self._clock_ns()
        skew_ms = server_time_ms - (asked_ns + answered_ns) // 2 // 10**6
        if abs(skew_ms) > MAX_CLOCK_SKEW_MS:
            _log.error("binance_clock_skew_refused", skew_ms=skew_ms, limit_ms=MAX_CLOCK_SKEW_MS)
            raise BinanceClockSkewError("host and exchange clocks differ by more than one second")
        second = _read_state(self._reads)
        window_ms = (self._monotonic_ns() - started) // 10**6
        return _Bracket(
            second,
            server_time_ms,
            window_ms,
            started_ns,
            max(started_ns, self._clock_ns()),
            first == second and window_ms <= BINANCE_READ_WINDOW_MAX_MS,
        )

    def _wait_for(self, server_time_ms: int) -> None:
        """Nothing signed from this capture may carry an emission time before it."""

        remaining_ns = server_time_ms * 10**6 - self._clock_ns()
        if remaining_ns > 0:
            self._sleep(remaining_ns / 10**9)


def _inventory(scope: BinanceInventoryScope, bracket: _Bracket) -> dict[str, Any]:
    state = bracket.state
    result = unavailable_opening_inventory(scope.authority, scope.connector, "source_unavailable")
    result["status"] = "observed"
    result["scope"]["source"] = scope.source
    one_way = not state.dual_side_position
    single_asset = not state.multi_assets_margin
    capture = None
    if bracket.equal and one_way and single_asset:
        capture = BinanceBracketCapture(
            kind="binance_usdm_bracket",
            server_time_ms=bracket.server_time_ms,
            read_window_ms=bracket.read_window_ms,
            state_digest=state.digest,
            multi_assets_margin=False,
            dual_side_position=False,
        )
    result["native_capture"] = None if capture is None else capture.model_dump(mode="json")
    result["capability_binding"].update(
        capture_api_revision=BINANCE_CAPTURE_API,
        model_revision=BINANCE_CAPTURE_MODEL,
        mapping_revision=BINANCE_CASH_MAPPING,
        runtime_artifact_digest=scope.runtime_artifact_digest,
    )
    token = (
        None if capture is None else native_capture_token(scope.source, result["native_capture"])
    )
    boundary = {
        "requested_at": render_utc_nanos(bracket.started_ns),
        "received_at": render_utc_nanos(bracket.ended_ns),
        "source_time": None if capture is None else capture.observed_at,
        "capture_token": token,
        "pagination": "unknown" if capture is None else "owner_full",
    }

    def read(model, rows) -> dict[str, Any]:
        try:
            if len(rows) > MAX_INVENTORY_ROWS:
                raise ValueError("Binance account has more rows than one inventory carries")
            return (
                Observation[model]
                .model_validate(
                    {
                        **unavailable_inventory_read("source_unavailable"),
                        **boundary,
                        "status": "observed",
                        "rows": rows,
                        "reason": None,
                    }
                )
                .model_dump(mode="json")
            )
        except (ValidationError, ValueError):
            # Never a shortened or renamed row: the whole dimension is unknown.
            return {
                **unavailable_inventory_read("wire_dimension_unavailable"),
                "requested_at": boundary["requested_at"],
                "received_at": boundary["received_at"],
            }

    held = [(asset, total) for asset, total, _updated in state.assets if total != "0"]
    owed = [(asset, total) for asset, total in held if Decimal(total) < 0]
    observations = {
        "identity": {
            **unavailable_inventory_read("source_unavailable"),
            **boundary,
            "status": "observed",
            "rows": [{**scope.source, "kind": "binance_account"}],
            "reason": None,
        },
        "balances": read(Balance, [_balance(asset, total) for asset, total in held]),
        "liabilities": read(
            Liability,
            [
                {
                    "raw_asset_id": None,
                    "raw_asset_code": asset,
                    "namespace": BINANCE_BALANCE_NAMESPACE,
                    "amount": total.removeprefix("-"),
                }
                for asset, total in owed
            ],
        ),
        "positions": read(
            Position,
            [
                {
                    "position_id": f"{symbol}:{side}",
                    "instrument": symbol,
                    "quantity": quantity,
                    "active": True,
                    "position_side": side,
                    "average_entry_price": None,
                    "settlement_currency": BINANCE_SETTLEMENT_CURRENCY,
                }
                for symbol, side, quantity, _updated in state.positions
            ],
        )
        if all(side == "BOTH" for _symbol, side, _quantity, _updated in state.positions)
        else unavailable_inventory_read("wire_dimension_unavailable"),
        "ordinary_orders": read(Order, [_order_row(row) for row in state.orders]),
    }
    result["observations"] = observations
    observed = {name: value["status"] == "observed" for name, value in observations.items()}
    everything = all(observed.values())
    dimensions = {
        "identity": observed["identity"],
        "balances": observed["balances"],
        "liabilities": observed["liabilities"] and single_asset and not owed,
        "positions": observed["positions"] and one_way,
        "ordinary_orders": observed["ordinary_orders"],
        "order_kinds": observed["ordinary_orders"],
        "pagination": everything,
        "common_boundary": everything and bracket.equal,
    }
    if capture is None:
        # Without one proven boundary no dimension is proven; a known failure stays false.
        dimensions = {name: None if value else False for name, value in dimensions.items()}
    result["completeness"] = dimensions
    complete = all(dimensions[name] is True for name in COMPLETENESS_FIELDS)
    reasons = []
    if capture is None or not everything:
        reasons.append("common_boundary_unverified")
    if dimensions["liabilities"] is False:
        reasons.append("liabilities_unverified")
    if dimensions["pagination"] is False:
        reasons.append("wire_dimension_unavailable")
    if any(asset != BINANCE_SETTLEMENT_CURRENCY for asset, _total in held):
        reasons.append("denomination_unmapped")
    openable = (
        complete
        and not state.positions
        and not state.orders
        and all(asset == BINANCE_SETTLEMENT_CURRENCY for asset, _total in held)
    )
    if openable:
        result["equity_binding"] = {
            "status": "coherent",
            "capture_token": token,
            "currency": BINANCE_SETTLEMENT_CURRENCY,
            "amount": dict(held).get(BINANCE_SETTLEMENT_CURRENCY, "0"),
            "observed_at": capture.observed_at,
            "valuation_rule": "settlement_cash_total_v1",
            "reason": None,
        }
    else:
        result["equity_binding"]["reason"] = "independent_risk_observation"
    result["inventory_complete"] = openable
    result["reasons"] = reasons
    return OpeningInventory.model_validate(result).model_dump(mode="json")


def _balance(asset: str, total: str) -> dict[str, Any]:
    mapped = asset == BINANCE_SETTLEMENT_CURRENCY
    return {
        "raw_asset_id": None,
        "raw_asset_code": asset,
        "native_currency": None,
        "namespace": BINANCE_BALANCE_NAMESPACE,
        "denomination": asset if mapped else None,
        "mapping_revision": BINANCE_CASH_MAPPING if mapped else None,
        "total": total,
        "locked": None,
        "collateral": None,
        "available": None,
    }


def _order_row(row: tuple[Any, ...]) -> dict[str, Any]:
    order_id, symbol, side, kind, status, quantity, executed, price, trigger, client = row
    return {
        "order_id": order_id,
        "instrument": symbol,
        "side": side,
        "order_type": kind,
        "status": status,
        "original_quantity": quantity,
        "executed_quantity": executed,
        "price": price,
        "client_order_id": client,
        "venue_order_id": order_id.partition(":")[2],
        "trigger_price": trigger,
        "in_matching_engine": None,
        "pending": None,
    }


__all__ = [
    "MAX_BRACKET_ATTEMPTS",
    "BinanceAccountReads",
    "BinanceClockSkewError",
    "BinanceInventoryScope",
    "BinanceOpeningAccountInventory",
    "BinanceOpeningInventoryCollector",
]
