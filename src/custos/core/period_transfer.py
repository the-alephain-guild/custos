"""Bind the change in account equity to transfers in one closed Binance period."""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_CEILING, Decimal, localcontext
from typing import TYPE_CHECKING, Any
from uuid import UUID

from custos.core.runner_fact import runner_fact_event_id
from custos.core.utc_time import render_utc

if TYPE_CHECKING:
    from custos.core.runner_fact_producer import RunnerFactDeployment, VenueLedgerEvidence


def period_transfer(
    deployment: RunnerFactDeployment,
    evidence: VenueLedgerEvidence,
    started: datetime,
    closed: datetime,
    snapshot_id: UUID,
) -> dict[str, Any] | None:
    """Use the same half-open periods as the issuer of the ledger rows.

    The venue read may extend past the close. Never book that overlap twice,
    or infer earlier equity from a balance containing another period's transfer.
    """
    if (
        deployment.connector != "binance_perpetual"
        or deployment.authority.trading_mode not in {"live", "testnet"}
        or deployment.venue != "BINANCE"
        or evidence.venue != "BINANCE"
        or evidence.source != "venue_api"
        or not evidence.cash_flows
    ):
        return None

    rows = [
        row
        for row in evidence.cash_flows
        if started <= datetime.fromisoformat(str(row["occurred_at"])) < closed
    ]
    if not rows:
        return None
    ids = sorted(str(row["cash_flow_id"]) for row in rows)
    stream = deployment.authority.stream_key
    change = runner_fact_event_id(stream, "equity_change", *ids)
    currency = deployment.currency
    fields: dict[str, Any] = {
        "change_id": str(change),
        "currency": currency,
        "transfers": len(ids),
        "snapshot_id": str(snapshot_id),
    }
    with localcontext() as context:
        context.prec = 64
        result = _adjustment(evidence, currency, len(ids), started, closed)
    if result is not None:
        amount, ratio, movements = result
        fields.update(amount=format(amount, "f"), ratio=format(ratio, "f"))
        if len(movements) > 1:
            fields["movements"] = movements
    return {
        "kind": "RunnerRuntimeLogFact.v1",
        "event_id": str(runner_fact_event_id(stream, "period_transfer", snapshot_id)),
        "occurred_at": render_utc(evidence.observed_through),
        "component": "custos.equity_change",
        "message": "equity_change_counted" if result is not None else "equity_change_unresolved",
        "level": "INFO" if result is not None else "ERROR",
        "correlation_id": str(change),
        "causation_id": None,
        "structured_fields": fields,
    }


def _adjustment(
    evidence: VenueLedgerEvidence,
    currency: str,
    count: int,
    started: datetime,
    closed: datetime,
) -> tuple[Decimal, Decimal, list[dict[str, str]]] | None:
    account = evidence.sub_account
    wallet = evidence.wallet_trail
    if (
        count > 128  # Bound the signed log. The ledger still retains every row.
        or not account
        or currency != "USDT"
        or evidence.valuation_wallet_type != "usdm_futures"
        or evidence.valuation_sub_account != account
        or wallet is None
        or wallet.account != account
        or set(wallet.trail.readings) != {currency}
        or not evidence.venue_wallet_balances
        or set(evidence.venue_wallet_balances) != {currency}
        or evidence.observed_through < closed
        or evidence.coverage_from > started
        or wallet.trail.since_ms > int(started.timestamp() * 1000)
        or len(evidence.cash_flows) != count
        or evidence.unexplained_rows
        or evidence.cash_flows_may_settle
        or not all(
            evidence.completeness.get(k) is True
            for k in (
                "balances_complete",
                "cash_flows_complete",
                "positions_complete",
                "fills_complete",
                "fees_complete",
            )
        )
    ):
        return None
    # The later balance used to reconcile the income and the balance taken
    # with margin equity must agree. A trade during the read can change it.
    reading = wallet.trail.readings[currency]
    if reading.asked_ms < int(evidence.observed_through.timestamp() * 1000) or (
        reading.balance != Decimal(evidence.venue_wallet_balances[currency])
    ):
        return None
    ours = {"wallet_type": "usdm_futures", "sub_account": account}
    total = Decimal(0)
    movements: list[tuple[datetime, Decimal]] = []
    used: set[str] = set()
    for row in evidence.cash_flows:
        incoming = row["to"] == ours
        outgoing = row["from"] == ours
        if (
            incoming == outgoing
            or row["kind"] not in {"sub_account_transfer", "internal_transfer"}
            or row["currency"] != currency
            or Decimal(str(row["fee"])) != 0
            or row["cash_flow_id"] in used
        ):
            return None
        used.add(row["cash_flow_id"])
        amount = Decimal(str(row["amount"]))
        if not amount.is_finite() or amount <= 0:
            return None
        signed = amount if incoming else -amount
        total += signed
        movements.append((datetime.fromisoformat(str(row["occurred_at"])), signed))

    # marginBalance includes unrealized P&L. Hold it constant across the
    # external movement; the wallet balance alone is not account equity.
    if len(evidence.balances) != 1:
        return None
    balance = evidence.balances[0]
    if (
        balance["wallet_type"] != "usdm_futures"
        or balance["sub_account"] != account
        or balance["currency"] != currency
        or balance["asset"] != currency
    ):
        return None
    after = Decimal(str(balance["total"]))
    before = after - total
    if before <= 0 or after < 0:
        return None
    ratio = (after / before).quantize(Decimal("1e-18"), rounding=ROUND_CEILING)
    if ratio > 1_000_000 or (total and ratio == 1):
        return None
    return (
        total,
        ratio,
        [{"at": render_utc(at), "amount": format(signed, "f")} for at, signed in sorted(movements)],
    )
