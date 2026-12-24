"""Durable observations from the legacy unsigned deployment path."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid5

from custos.core.execution_history import (
    ExecutionHistoryRun,
    append_history_observation,
    attach_history_writer,
    install_history_producer_schema,
    observed_time_ns,
)
from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeStorageUnavailable
from custos.offline.mode_guard import refuse_live
from custos.offline.spec import OfflineDeploymentSpec
from custos.offline.strategy_config import StrategyTradingConfig

_NAMESPACE = UUID("4f5b6571-3332-4e40-ba63-2aac47996a21")
_DECIMAL = re.compile(r"-?[0-9]{1,80}(?:\.[0-9]{1,80})?")


def _decimal_text(value: str) -> str:
    if _DECIMAL.fullmatch(value) is None:
        raise RuntimeAuthorityError("offline history amount is not an exact decimal")
    return value


class OfflineExecutionHistory:
    def __init__(self, path: Path) -> None:
        self._path = path.resolve()
        self._runs: dict[str, tuple[ExecutionHistoryRun, str, int]] = {}
        with closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                install_history_producer_schema(connection)
                connection.execute("PRAGMA user_version=1")
            elif version != 1:
                raise RuntimeStorageUnavailable("offline history store version is unsupported")
            self._writer_generation = attach_history_writer(connection)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True, timeout=5)
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def bind(
        self,
        instance_id: str,
        desired_digest: str,
        spec: OfflineDeploymentSpec,
        trading: StrategyTradingConfig,
    ) -> None:
        mode = refuse_live(spec.trading_mode.value, source="offline execution history")
        run_id = uuid5(_NAMESPACE, json.dumps([instance_id, spec.generation, desired_digest]))
        run = ExecutionHistoryRun(
            run_id=run_id,
            mode=mode.value,
            origin="offline_unsigned",
            account_scope=None,
            connector=trading.connector,
            strategy_digest=spec.code_hash,
            configuration_digest=trading.digest,
        )
        self._runs[instance_id] = (run, desired_digest, spec.generation)

    def bought(self, instance_id: str) -> dict[str, Decimal]:
        """What was bought on this deployment's connector and not seen to be sold, by
        instrument id, over every run this store knows of.

        A sale of coins that were not bought here takes nothing off a later purchase."""
        run = self._runs[instance_id][0]
        held: dict[str, Decimal] = {}
        seen: set[str] = set()
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT e.event_id, e.payload, r.identity FROM execution_event e "
                "JOIN execution_run r ON r.run_id=e.run_id "
                "WHERE e.kind='execution_fill' ORDER BY e.sequence"
            )
            for event_id, payload, identity in rows:
                known = json.loads(identity)
                if (known["connector"], known["mode"]) != (run.connector, run.mode):
                    continue
                if event_id in seen:  # The venue told a later run of it once more.
                    continue
                seen.add(event_id)
                fill = json.loads(payload)
                quantity = Decimal(fill["quantity"])
                before = held.get(fill["instrument"], Decimal(0))
                held[fill["instrument"]] = (
                    before + quantity
                    if fill["side"] == "buy"
                    else max(Decimal(0), before - quantity)
                )
        return {name: quantity for name, quantity in held.items() if quantity}

    def record(self, instance_id: str, kind: str, data: dict[str, str]) -> None:
        capture = self._runs.get(instance_id)
        if capture is None:
            raise RuntimeStorageUnavailable("offline execution has no bound history run")
        run, digest, epoch = capture
        timestamp = data["ts_event"]
        if kind == "fill":
            amount, currency = data["commission"].split(" ", 1)
            payload = {
                "venue": run.connector.split("_", 1)[0].upper(),
                "venue_trade_id": data["trade_id"],
                "venue_order_id": data["venue_order_id"],
                "client_order_id": data.get("client_order_id"),
                "instrument": data["instrument_id"],
                "side": data["order_side"].lower().split(".")[-1],
                "quantity": _decimal_text(data["last_qty"]),
                "price": _decimal_text(data["last_px"]),
                "fee": _decimal_text(amount),
                "currency": None,
                "fee_currency": currency,
                "occurred_at": timestamp,
            }
            if payload["side"] not in {"buy", "sell"} or not all(
                payload[key]
                for key in ("venue_trade_id", "venue_order_id", "instrument", "fee_currency")
            ):
                raise RuntimeAuthorityError("offline fill history lacks a venue identity")
            identity = [
                "execution_fill",
                *[payload[key] for key in ("instrument", "venue_order_id", "venue_trade_id")],
            ]
            kind = "execution_fill"
        elif kind == "position_closed":
            identity = [kind, data["instrument_id"], data["position_id"], timestamp]
            payload = dict(data)
        else:
            raise RuntimeAuthorityError("offline history kind is unsupported")
        if not timestamp:
            raise RuntimeAuthorityError("offline execution event has no source time")
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            append_history_observation(
                connection,
                run=run,
                event_id=str(uuid5(_NAMESPACE, json.dumps(identity, separators=(",", ":")))),
                kind=kind,
                payload=payload,
                source_time_ns=observed_time_ns(timestamp),
                authorization_digest=digest,
                authorization_epoch=epoch,
                process_generation=self._writer_generation,
            )
