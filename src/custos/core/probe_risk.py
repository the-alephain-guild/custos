"""Reserve against the current signed LIVE policy without fabricating a deployment."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from decimal import Decimal, localcontext

from custos.core.probe_fence import ProbeLease
from custos.core.reservation_math import notional_limit_breach
from custos.core.runner_fact import RunnerStateAuthorityError, RunnerStateStore


@dataclass(frozen=True, slots=True, repr=False)
class ProbeRisk:
    store: RunnerStateStore

    def _policy(self, connection: sqlite3.Connection) -> sqlite3.Row:
        policy = self.store._current_policy_for_scope(
            connection,
            {
                "tenant_scope": self.store._tenant_id,
                "trading_mode": "live",
                "runner_id": str(self.store._runner_id),
            },
        )
        if policy["settlement_currency"] != "USDT":
            raise RunnerStateAuthorityError("probe requires USDT safety limits")
        self.store._require_runner_risk_unlatched(connection, policy)
        return policy

    def ready(self) -> bool:
        with self.store._outbox.scoped_connection(write=True) as db:
            policy = self._policy(db)
            return self.store._runner_exposure(db, policy).within_policy

    def reserve(self, lease: ProbeLease, price: str, quantity: str) -> None:
        e = lease.expected
        if e.tenant_id != self.store._tenant_id or e.runner_id != str(self.store._runner_id):
            raise RunnerStateAuthorityError("probe reservation belongs to another runner")
        with localcontext() as ctx, self.store._outbox.scoped_connection(write=True) as db:
            ctx.prec = 96
            policy = self._policy(db)
            exposure = self.store._runner_exposure(db, policy)
            amount = Decimal(price) * Decimal(quantity)
            if (
                not amount.is_finite()
                or not 0 < amount <= 20
                or notional_limit_breach(
                    amount,
                    exposure.total_exposure + amount,
                    Decimal(policy["max_order_notional"]),
                    exposure.max_total_notional,
                )
            ):
                raise RunnerStateAuthorityError("probe exceeds the live runner policy")
            db.execute(
                """INSERT INTO runner_probe_reservation
                   (approval_id,execution_id,binding_digest,policy_id,reserved_notional)
                   VALUES(?,?,?,?,?)""",
                (
                    e.approval_id,
                    e.execution_id,
                    lease.binding,
                    policy["policy_id"],
                    format(amount, "f"),
                ),
            )

    def release(self, lease: ProbeLease) -> None:
        # The platform hold is still in place. If the process dies between
        # these commits the same verified handoff can safely finish again.
        e = lease.expected
        with self.store._outbox.scoped_connection(write=True) as db:
            updated = db.execute(
                """UPDATE runner_probe_reservation SET released=1
                   WHERE approval_id=? AND execution_id=? AND binding_digest=? AND policy_id IN (
                     SELECT policy_id FROM runner_cap_policy
                     WHERE tenant_scope=? AND trading_mode='live' AND runner_id=?)""",
                (e.approval_id, e.execution_id, lease.binding, e.tenant_id, e.runner_id),
            )
            if updated.rowcount != 1:
                raise RunnerStateAuthorityError("probe reservation unavailable")
