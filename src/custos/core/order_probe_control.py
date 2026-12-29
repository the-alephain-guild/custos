"""Send only the durable attempt through the registered runner's machine client."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from custos.core.machine_credential_vault import MachineCredentialRejectedError
from custos.core.order_probe_evidence import _canonical
from custos.core.order_probe_execution import Execution, ProbeRefused


@dataclass(frozen=True, repr=False)
class MachineProbeControl:
    execution: Execution

    def _notice(self, kind: str, raw: bytes) -> dict[str, Any]:
        job = self.execution
        job.authority.require_identity(job.expected, job._now())
        if kind not in ("started", "stopped"):
            raise ProbeRefused("unknown probe notification")
        with job._write() as db:
            row = job._record(db)
            if row["closed"] is not None:
                raise ProbeRefused("execution has already been closed")
            if row[kind] != raw and (
                kind != "stopped"
                or not db.execute(
                    "SELECT 1 FROM order_probe_observations WHERE approval_id=? AND review_notice=?",
                    (job.expected.approval_id, raw),
                ).fetchone()
            ):
                raise ProbeRefused("notification differs from recorded execution")
            if kind == "started" and (row["attempt"] is not None or row["stopped"] is not None):
                raise ProbeRefused("execution has already been attempted or stopped")
        body = json.loads(raw)
        if (
            not isinstance(body, dict)
            or _canonical(body) != raw
            or body.get("approval_id") != job.expected.approval_id
            or body.get("execution_id") != job.expected.execution_id
        ):
            raise ProbeRefused("invalid recorded execution")
        # Keep the body identical but sign each delivery with a new nonce.
        return job.authority.client.post(
            f"/api/v1/runner-order-probes/{kind}", body, correlation_id=uuid4()
        )

    def started(self, body: bytes) -> dict[str, Any]:
        try:
            return self._notice("started", body)
        except MachineCredentialRejectedError:
            # A definitive refusal cannot be retried as a fresh attempt.
            # Transport errors propagate so a lost reply can be recovered.
            return {"outcome": "refused"}

    def stopped(self, body: bytes) -> dict[str, Any]:
        return self._notice("stopped", body)

    def close(self, body: bytes) -> dict[str, Any]:
        job = self.execution
        job.authority.require_identity(job.expected, job._now())
        with job._write() as db:
            row = job._record(db)
            if (
                row["evidence"] is None
                or row["stopped"] is None
                or row["closed"] is not None
                or body != _canonical({"signed_receipt": json.loads(row["evidence"])})
            ):
                raise ProbeRefused("receipt differs from recorded evidence")
        return job.authority.client.post(
            "/api/v1/runner-order-probes/receipts", json.loads(body), correlation_id=uuid4()
        )
