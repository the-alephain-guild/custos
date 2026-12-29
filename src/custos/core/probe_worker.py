"""Machine-only preflight and pickup of a confirmed approval, with durable recovery."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import uuid4

from custos.core.account_verification import AccountVerifier, _db
from custos.core.order_probe_evidence import ConfirmedProbe, _confirmed_approval, _uuid
from custos.core.order_probe_execution import Execution, ProbeRefused


class ProbeHost(Protocol):
    def has_live_instance(self, binance_uid: str) -> bool: ...
    def pending(self, approval_id: str) -> bool: ...
    def process(self, job: Execution, approval: dict[str, Any]) -> str: ...


@dataclass(frozen=True, repr=False)
class ProbeWorker:
    verifier: AccountVerifier
    host: ProbeHost
    clock: Callable[[], datetime]

    def _resume(self) -> tuple[ConfirmedProbe, dict[str, Any]] | None:
        path = self.verifier.database
        if path.is_symlink() or path.parent.stat().st_mode & 0o077:
            raise ProbeRefused("unsafe probe state directory")
        with closing(_db(path)) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_probe_execution'"
            ).fetchone():
                return None
            # A crash can happen between recording closure and handing it to the
            # verifier. Recover the newest closure if the second write is missing.
            row = db.execute(
                """SELECT binding, approval, closed FROM order_probe_execution
                   WHERE attempt IS NOT NULL OR stopped IS NOT NULL
                   ORDER BY closed IS NULL DESC, rowid DESC LIMIT 1"""
            ).fetchone()
            if row is None:
                return None
            binding = json.loads(row[0])
            if row[2] is not None:
                current = db.execute("SELECT pair FROM current_probe WHERE id=1").fetchone()
                if (
                    current
                    and json.loads(current[0])["expected"] == binding
                    and not self.host.pending(binding["approval_id"])
                ):
                    return None
            return ConfirmedProbe(**binding), json.loads(row[1])

    def advance(self, *, allow_new: bool = True) -> str:
        v = self.verifier
        identity = v.client.credential
        prior = self._resume()
        if prior is not None:
            expected, approval = prior
            if (
                expected.tenant_id != identity.tenant_id
                or expected.runner_id != str(identity.runner_id)
                or expected.credential_scope_id != str(v.scope_id)
            ):
                raise ProbeRefused("pending execution belongs to another identity")
            # Recover an attempted order before requiring a clean account or a
            # working control connection. Execution verifies order ownership.
            return self.host.process(Execution(expected, v, self.clock), approval)
        if not allow_new:
            return "idle"
        uid, digest = v.probe_candidate(self.clock())
        if self.host.has_live_instance(uid) is not False:
            raise ProbeRefused("account may already be live")
        instrument = f"{v.symbol}-PERP.BINANCE"
        reply = v.client.post(
            "/api/v1/runner-order-probes/check-in",
            {
                "schema_version": 1,
                "credential_scope_id": str(v.scope_id),
                "credential_scope_digest": digest,
                "binance_uid": uid,
                "instrument_id": instrument,
            },
            correlation_id=uuid4(),
        )
        if (
            set(reply) != {"schema_version", "target_id", "assignment"}
            or type(reply["schema_version"]) is not int
            or reply["schema_version"] != 1
        ):
            raise ProbeRefused("invalid preflight response")
        _uuid(reply["target_id"])
        item = reply["assignment"]
        if item is None:
            return "awaiting_approval"
        if not isinstance(item, dict) or set(item) != {
            "approval_id",
            "approval_digest",
            "execution_id",
            "signed_approval",
        }:
            raise ProbeRefused("invalid probe assignment")
        expected = ConfirmedProbe(
            identity.tenant_id,
            str(identity.runner_id),
            str(v.scope_id),
            digest,
            uid,
            _uuid(item["approval_id"]),
            _uuid(item["execution_id"]),
            item["approval_digest"],
        )
        approval = item["signed_approval"]
        doc = _confirmed_approval(approval, v.control, expected)
        if doc["instrument_id"] != instrument:
            raise ProbeRefused("probe assignment is for another instrument")
        return self.host.process(Execution(expected, v, self.clock), approval)
