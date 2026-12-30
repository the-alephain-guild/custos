"""Bounded, read-only income retrieval for a pending capital recovery.

The control signer authorizes a single source window for an active deployment.
The Runner signs the answer with its enrolled key. A lost result expires on the
server. There is no local statement archive or automatic approval.
"""

from __future__ import annotations

import asyncio
import base64
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import structlog
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from custos.core import account_disposal
from custos.core.account_verification import AccountVerifier
from custos.core.execution_fence import ExecutionFence
from custos.core.opening_inventory_contract import BINANCE_ACCOUNT_UID_MAX
from custos.core.order_probe_evidence import _canonical
from custos.core.runner_fact import RunnerCapabilityReceipt
from custos.core.venue_proxy import venue_proxy_from_environment
from custos.engines.nautilus.binance_account_reader import BinanceAccountReader
from custos.engines.nautilus.binance_income_window import LATE_POST_MS
from custos.engines.nautilus.binance_key_restrictions import (
    BinanceKeyRestrictionsReader,
    judge_key_restrictions,
)
from custos.engines.nautilus.binance_rest import BinanceRestClient, RestLimits

POLL = "/api/v1/runner-capital-recoveries/poll"
ANSWER = "/api/v1/runner-capital-recoveries/answer"
DOMAIN = b"CRUCIBLE-CAPITAL-RECOVERY-READ-V1\0"
_LOG = structlog.get_logger(__name__)


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("recovery task unavailable")


def _id(value: object) -> str:
    _require(isinstance(value, str))
    parsed = UUID(str(value))
    _require(bool(parsed.int) and str(parsed) == value)
    return str(parsed)


def live_reader(verifier: AccountVerifier, scope_digest: str) -> BinanceAccountReader:
    credential = verifier.vault.decrypt(str(verifier.scope_id))
    _require(
        credential.get("scope_digest") == scope_digest
        and credential.get("permission_scope") == "trade_no_withdraw"
    )
    proxy = venue_proxy_from_environment(os.environ)
    _require(
        judge_key_restrictions(
            BinanceKeyRestrictionsReader(credential, proxy=proxy).read()
        ).accepted
    )
    transport = BinanceRestClient(
        trading_mode="live",
        credential=credential,
        proxy=proxy,
        limits=RestLimits(connect_secs=3, read_secs=5, total_secs=5, receive_window_ms=5000),
    )
    return BinanceAccountReader(transport.reads(), whole_secs=35)


@dataclass(frozen=True, repr=False)
class RecoveryWorker:
    verifier: AccountVerifier
    capability: RunnerCapabilityReceipt
    clock: Callable[[], datetime]
    reader: Callable[[AccountVerifier, str], BinanceAccountReader] = live_reader
    execution_fence: ExecutionFence | None = None

    def _verify(self, response: dict[str, Any], nonce: UUID) -> dict[str, Any] | None:
        control = self.verifier.control
        _require(
            set(response) == {"key_id", "signature", "body"}
            and response["key_id"] == control.key_id
        )
        body = response["body"]
        _require(isinstance(body, dict))
        supplied = body.get("job")
        disposal = (
            isinstance(supplied, dict) and supplied.get("purpose") == account_disposal.PURPOSE
        )
        domain = account_disposal.DOMAIN if disposal else DOMAIN
        Ed25519PublicKey.from_public_bytes(control.public_key).verify(
            base64.b64decode(response["signature"], validate=True), domain + _canonical(body)
        )
        _require(
            set(body) == {"schema_version", "poll_id", "job"}
            and type(body["schema_version"]) is int
            and body["schema_version"] == 1
            and _id(body["poll_id"]) == str(nonce)
        )
        job = body["job"]
        if job is None:
            return None
        if disposal:
            _require(
                set(job)
                == {
                    "purpose",
                    "read_id",
                    "target",
                    "actor_id",
                    "issued_at",
                    "expires_at",
                    "request_id",
                    "reviewed_evidence_digest",
                }
            )
            _id(job["read_id"])
            _id(job["actor_id"])
            if job["request_id"] is not None:
                _id(job["request_id"])
                digest = job["reviewed_evidence_digest"]
                _require(
                    isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) is not None
                )
            else:
                _require(job["reviewed_evidence_digest"] is None)
        else:
            _require(
                isinstance(job, dict)
                and set(job)
                == {
                    "read_id",
                    "target",
                    "recovery_id",
                    "statement_id",
                    "expected_version",
                    "actor_id",
                    "opening_event_id",
                    "from_ms",
                    "through_ms",
                    "issued_at",
                    "expires_at",
                }
            )
            for field in ("read_id", "recovery_id", "statement_id", "actor_id", "opening_event_id"):
                _id(job[field])
            version = job["expected_version"]
            _require(version is None or (type(version) is int and version > 0))
        target = job["target"]
        key = self.verifier.client.credential
        _require(
            set(target)
            == {
                "tenant_id",
                "trading_mode",
                "runner_id",
                "machine_key_id",
                "credential_id",
                "credential_version",
                "capability_version_id",
                "capability_version",
                "manifest_digest",
                "deployment_instance_id",
                "deployment_spec_id",
                "deployment_spec_digest",
                "generation",
                "engine_binding_id",
                "credential_scope_id",
                "credential_scope_digest",
                "binance_uid",
            }
        )
        _require(
            target["tenant_id"] == key.tenant_id
            and target["trading_mode"] == "live"
            and _id(target["runner_id"]) == str(key.runner_id)
            and _id(target["credential_id"]) == str(key.credential_id)
            and type(target["credential_version"]) is int
            and target["credential_version"] == key.credential_version
            and target["machine_key_id"] == key.machine_key_id
            and _id(target["capability_version_id"]) == self.verifier.registered.version_id
            and type(target["capability_version"]) is int
            and target["capability_version"] == self.verifier.registered.version
            and target["manifest_digest"] == self.verifier.registered.manifest_digest
            and _id(target["credential_scope_id"]) == str(self.verifier.scope_id)
            and _id(target["engine_binding_id"]) == self.verifier.registered.engine_binding_id
            and type(target["generation"]) is int
            and target["generation"] > 0
            and re.fullmatch(r"[0-9a-f]{64}", target["credential_scope_digest"]) is not None
            and re.fullmatch(r"[1-9][0-9]{0,15}", target["binance_uid"]) is not None
            and int(target["binance_uid"]) <= BINANCE_ACCOUNT_UID_MAX
        )
        instance = _id(target["deployment_instance_id"])
        matches = [
            binding
            for binding in self.capability.scope_bindings
            if binding.projector == "reconciliation" and binding.deployment_instance_id == instance
        ]
        _require(
            len(matches) == 1
            and matches[0].trading_mode == "live"
            and matches[0].deployment_spec_id == _id(target["deployment_spec_id"])
            and re.fullmatch(r"[0-9a-f]{64}", target["deployment_spec_digest"]) is not None
            and matches[0].deployment_spec_digest == target["deployment_spec_digest"]
        )
        now = int(self.clock().timestamp())
        if disposal:
            _require(
                type(job["issued_at"]) is int
                and type(job["expires_at"]) is int
                and job["issued_at"] < job["expires_at"]
                and job["issued_at"] - 30 <= now < job["expires_at"] <= job["issued_at"] + 120
            )
            return job
        _require(
            all(
                type(job[field]) is int
                for field in ("from_ms", "through_ms", "issued_at", "expires_at")
            )
            and job["issued_at"] < job["expires_at"]
            and job["issued_at"] - 30 <= now < job["expires_at"] <= job["issued_at"] + 240
            and 0 <= job["from_ms"] < job["through_ms"] <= now * 1000 - LATE_POST_MS
        )
        return job

    def poll(self, stop: asyncio.Event) -> bool:
        v = self.verifier
        key = v.client.credential
        key.assert_active(now=self.clock())
        _require(
            key.machine_key_id == v.registered.key.key_id
            and key.public_key_bytes == v.registered.key.public_key
            and v.control.public_key != key.public_key_bytes
            and self.capability.runner_id == key.runner_id
            and self.capability.tenant_id == key.tenant_id
            and self.capability.binding_status == "validated"
            and self.capability.key_id == key.machine_key_id
            and str(self.capability.capability_version_id) == v.registered.version_id
            and self.capability.capability_version == v.registered.version
            and self.capability.manifest_digest == v.registered.manifest_digest
        )
        if stop.is_set():
            return False
        nonce = uuid4()
        response = v.client.post(
            POLL,
            {
                "schema_version": 1,
                "trading_mode": "live",
                "credential_scope_id": str(v.scope_id),
                **({"account_review_only": True} if self.execution_fence is not None else {}),
            },
            correlation_id=nonce,
        )
        job = self._verify(response, nonce)
        if job is None or stop.is_set():
            return False
        if job.get("purpose") == account_disposal.PURPOSE:
            return account_disposal.answer(v, job, stop, self.clock, self.execution_fence)
        _require(self.execution_fence is None)
        target = job["target"]
        statement = None
        try:
            v.client.verify_active(require_live=True)
            reader = self.reader(v, target["credential_scope_digest"])
            if stop.is_set():
                return False
            observation = reader.recovery_statement(
                trading_mode="live",
                account_uid=int(target["binance_uid"]),
                from_ms=job["from_ms"],
                through_ms=job["through_ms"],
            ).value
            _require(
                observation.account_uid == int(target["binance_uid"])
                and observation.trading_mode == "live"
                and observation.from_ms == job["from_ms"]
                and observation.through_ms == job["through_ms"]
            )
            statement = observation.statement
        except Exception:
            # The API caller sees unavailability, never exception text or partial rows.
            _LOG.warning("capital_recovery_read_unavailable")
        if stop.is_set() or self.clock().timestamp() >= job["expires_at"]:
            return False
        key.assert_active(now=self.clock())
        result = v.client.post(
            ANSWER,
            {
                "schema_version": 1,
                "read_id": job["read_id"],
                "statement": statement,
                "deployment_instance_id": target["deployment_instance_id"],
                "deployment_spec_id": target["deployment_spec_id"],
                "deployment_spec_digest": target["deployment_spec_digest"],
            },
            correlation_id=uuid4(),
            deployment_instance_id=target["deployment_instance_id"],
            deployment_spec_id=target["deployment_spec_id"],
            deployment_spec_digest=target["deployment_spec_digest"],
        )
        _require(result == {"schema_version": 1, "read_id": job["read_id"]})
        return statement is not None

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            pending = asyncio.create_task(asyncio.to_thread(self.poll, stop))
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                stop.set()
                await asyncio.gather(pending, return_exceptions=True)
                raise
            except Exception:
                _LOG.warning("capital_recovery_poll_unavailable")
            try:
                await asyncio.wait_for(stop.wait(), timeout=15)
            except TimeoutError:
                pass


def configured_worker(
    verifier: AccountVerifier, capability: RunnerCapabilityReceipt
) -> RecoveryWorker:
    return RecoveryWorker(verifier, capability, lambda: datetime.now(UTC))
