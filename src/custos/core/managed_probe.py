"""Background delivery of a confirmed probe. No browser files or exchange secrets."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import localcontext
from typing import Any, Protocol
from uuid import uuid4

from custos.core.order_probe_control import MachineProbeControl
from custos.core.order_probe_evidence import (
    _BOUND,
    _canonical,
    _confirmed_approval,
    _positive,
    _time,
)
from custos.core.order_probe_execution import Execution, OrderRead, ProbeRefused, ProbeVenue
from custos.core.utc_time import render_utc
from custos.engines.nautilus.binance_account_reader import VenueClock


@dataclass(frozen=True, slots=True)
class FinalObservation:
    """A separate exchange read after cancellation, including account-wide exposure."""

    order: OrderRead
    submitted_at: datetime
    open_orders: int
    account_flat: bool


class ManagedVenue(ProbeVenue, Protocol):
    def clock_sample(self) -> VenueClock: ...
    def has_live_instance(self, binance_uid: str) -> bool: ...
    def final_observation(self, instrument: str, client_order_id: str) -> FinalObservation: ...


def _check_clock(sample: VenueClock, approved: datetime, now: datetime) -> bytes:
    if (
        not all(type(n) is int for n in (sample.server_ms, sample.ahead_ms, sample.uncertain_ms))
        or sample.uncertain_ms < 0
        or abs(sample.ahead_ms) + sample.uncertain_ms > 30000
    ):
        raise ProbeRefused("venue clock uncertainty exceeds approval")
    server = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=sample.server_ms)
    checked = server - timedelta(milliseconds=sample.ahead_ms)
    if not approved <= checked <= now or now - checked > timedelta(seconds=5):
        raise ProbeRefused("venue clock sample is not current")
    return _canonical(
        {
            "checked_at": render_utc(checked),
            "venue_server_time": render_utc(server),
            "abs_skew_millis": abs(sample.ahead_ms),
        }
    )


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _sign(job: Execution, payload: dict[str, Any]) -> dict[str, Any]:
    e = job.expected
    job.authority.require_identity(e, job._now())
    key = job.authority.client.credential
    subject = (
        f"custos.order-probe.receipt.v1.{e.tenant_id}.{e.runner_id}.live."
        f"{e.approval_id}.{e.execution_id}"
    ).encode()
    raw = _canonical(payload)
    message = (
        b"CUSTOS-ORDER-PROBE-RECEIPT-V1\0"
        + len(subject).to_bytes(4, "big")
        + subject
        + len(raw).to_bytes(8, "big")
        + raw
    )
    return {
        "schema_version": 1,
        "event_encoding": "application/json;base64url",
        "event_bytes": _encode(raw),
        "signature_key_id": key.machine_key_id,
        "signature_profile": "custos-order-probe-receipt-v1-exact-bytes",
        "signature": _encode(base64.b64decode(key.sign(message), validate=True)),
    }


@dataclass(frozen=True, repr=False)
class ManagedProbe:
    execution: Execution
    venue: ManagedVenue

    def advance(self, approval: dict[str, Any]) -> str:
        """Resume from the durable boundary, even after an ambiguous submission."""
        job = self.execution
        control = MachineProbeControl(job)
        raw = _canonical(approval)
        with job._exclusive():
            with job._write() as db:
                prior = db.execute(
                    "SELECT approval,attempt,stopped FROM order_probe_execution WHERE approval_id=?",
                    (job.expected.approval_id,),
                ).fetchone()
            if prior is not None and prior["approval"] != raw:
                raise ProbeRefused("stored approval differs")
            if prior is None or (prior["attempt"] is None and prior["stopped"] is None):
                job.authority.require_identity(job.expected, job._now())
                doc = _confirmed_approval(approval, job.authority.control, job.expected)
                if self.venue.has_live_instance(job.expected.binance_uid) is not False:
                    raise ProbeRefused("live instance may be active")
                sample = _check_clock(
                    self.venue.clock_sample(), _time(doc["approved_at"]), job._now()
                )
                try:
                    job._dispatch(raw, control, self.venue, sample, self.venue.has_live_instance)
                except ProbeRefused:
                    with job._write() as db:
                        if job._record(db)["stopped"] is None:
                            raise
            job._reconcile(self.venue)
            with job._write() as db:
                row = job._record(db)
                observation = db.execute(
                    "SELECT * FROM order_probe_observations WHERE approval_id=?",
                    (job.expected.approval_id,),
                ).fetchone()
            if observation and observation["review_notice"] is not None:
                if not observation["review_acknowledged"]:
                    self._report_review(control, observation["review_notice"])
                return "review_required"
            if row["evidence"] is not None or json.loads(row["stopped"])["result"] != "passed":
                return job._deliver(control, None)
            # Send the stop before the independent final read. A crash here will
            # resend only the recorded stop and will never submit an order again.
            if observation is None:
                return "review_required"
            stop_reply = control.stopped(row["stopped"])
            if stop_reply.get("alerted") is not False or stop_reply.get("effect") not in (
                "matched_confirmed_execution",
                "replayed",
            ):
                raise ProbeRefused("the stop requires review")
            doc = _confirmed_approval(approval, job.authority.control, job.expected)
            final = self.venue.final_observation(doc["instrument_id"], doc["client_order_id"])
            payload = self._terminal(
                dict(row), doc, final, json.loads(observation["venue_time_check"])
            )
            if payload is None:
                # Preserve the first stop. A later contradiction is new evidence,
                # and it must still be delivered after a process restart.
                notice = json.loads(row["stopped"])
                notice.update(result="terminal_unknown", stopped_at=render_utc(job._now()))
                if (
                    final.order.venue_order_id == row["resting_id"]
                    and final.order.filled_quantity != "0"
                ):
                    try:
                        _positive(final.order.filled_quantity)
                    except ValueError:
                        pass
                    else:
                        notice.update(result="filled", filled_quantity=final.order.filled_quantity)
                raw_notice = _canonical(notice)
                with job._write() as db:
                    db.execute(
                        "UPDATE order_probe_observations SET review_notice=? WHERE approval_id=?",
                        (raw_notice, job.expected.approval_id),
                    )
                self._report_review(control, raw_notice)
                return "review_required"
            return job._deliver(control, _sign(job, payload), stop_reply=stop_reply)

    def _report_review(self, control: MachineProbeControl, notice: bytes) -> None:
        reply = control.stopped(notice)
        e = self.execution.expected
        if (
            reply.get("approval_id") != e.approval_id
            or reply.get("execution_id") != e.execution_id
            or reply.get("alerted") is not True
        ):
            raise ProbeRefused("control has not acknowledged the conflicting observation")
        with self.execution._write() as db:
            db.execute(
                "UPDATE order_probe_observations SET review_acknowledged=1 "
                "WHERE approval_id=? AND review_notice=?",
                (e.approval_id, notice),
            )

    def _terminal(
        self,
        row: dict[str, Any],
        doc: dict[str, Any],
        final: FinalObservation,
        clock: dict[str, Any],
    ) -> dict[str, Any] | None:
        e = self.execution.expected
        attempt = json.loads(row["attempt"])
        start = json.loads(row["started"])
        stop = json.loads(row["stopped"])
        order = final.order
        queried = self.execution._now()
        if (
            final.account_flat is not True
            or type(final.open_orders) is not int
            or final.open_orders != 0
            or order.status != "canceled"
            or order.client_order_id != doc["client_order_id"]
            or order.binance_uid != e.binance_uid
            or order.venue_order_id != row["resting_id"]
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", order.venue_order_id)
            or order.instrument != doc["instrument_id"]
            or order.side != doc["side"]
            or order.order_type != "limit"
            or order.time_in_force != "GTX"
            or order.price != attempt["price"]
            or order.quantity != attempt["quantity"]
            or order.filled_quantity != "0"
            or type(order.trade_count) is not int
            or order.trade_count != 0
            or order.position_delta != "0"
            or final.submitted_at.utcoffset() is None
            or not _time(attempt["reserved_at"])
            <= final.submitted_at
            <= _time(stop["stopped_at"])
            <= queried
            or final.submitted_at > _time(json.loads(row["confirmation"])["local_deadline_at"])
        ):
            return None
        with localcontext() as ctx:
            ctx.prec = 60
            notional = _positive(order.price) * _positive(order.quantity)
            exact_notional = format(notional.normalize(), "f")
        return {
            **{k: doc[k] for k in _BOUND},
            "schema_version": 1,
            "contract": "alephain.custos.order-probe-receipt.v1",
            "receipt_id": str(uuid4()),
            "approval_digest": e.approval_digest,
            "execution_id": e.execution_id,
            "started_at": start["started_at"],
            "venue_time_check": clock,
            "result": "passed",
            "local_reject_reason": None,
            "order": {
                "venue_order_id": order.venue_order_id,
                "price": order.price,
                "quantity": order.quantity,
                "notional": exact_notional,
                "submitted_at": render_utc(final.submitted_at),
                "terminal_status": order.status,
                "terminal_observed_at": stop["stopped_at"],
            },
            "fills": [],
            "filled_quantity": "0",
            "exposure_at_signing": None,
            "final_query_at": render_utc(queried),
            "signed_at": render_utc(self.execution._now()),
        }
