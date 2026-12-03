"""Persist the first combined flat and session-absence observation for a handoff."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from uuid import UUID

from custos.core.runtime_authority import (
    RuntimeAccountIdentity,
    RuntimeAuthorityError,
    RuntimeStorageUnavailable,
)
from custos.core.runtime_handoff import (
    HandoffSourceEvidence,
    SourceStopWitness,
    _source_session_digest,
    _upgrade_registry,
    handoff_schema_version,
)

OPENING_OBSERVATION_MAX_AGE_SECONDS = 15


@dataclass(frozen=True)
class PapertradeRewardState:
    balance: str
    staked: str
    pending_base: str
    reward_debt: str

    def __post_init__(self) -> None:
        for value in (self.balance, self.staked, self.pending_base, self.reward_debt):
            if (
                type(value) is not str
                or re.fullmatch(r"0|[1-9][0-9]{0,77}", value) is None
                or int(value) >= 2**256
            ):
                raise RuntimeAuthorityError("Papertrade reward state requires canonical raw units")


@dataclass(frozen=True)
class PapertradeSettlementCash:
    amount: str
    native_journal_id: str
    native_checkpoint_revision: int
    native_account_snapshot_keccak256: str
    paper: PapertradeRewardState
    currency: str = field(default="USDC", init=False)

    def __post_init__(self) -> None:
        from custos.core.runner_fact import RunnerFactContractError, _signed_decimal

        if (
            type(self.amount) is not str
            or re.fullmatch(r"(0|[1-9][0-9]{0,19})(\.[0-9]{0,17}[1-9])?", self.amount) is None
            or type(self.native_journal_id) is not str
            or str(UUID(self.native_journal_id)) != self.native_journal_id
            or UUID(self.native_journal_id).int == 0
            or type(self.native_checkpoint_revision) is not int
            or not 0 < self.native_checkpoint_revision < 2**63
            or type(self.native_account_snapshot_keccak256) is not str
            or re.fullmatch(r"0x[0-9a-f]{64}", self.native_account_snapshot_keccak256) is None
            or not isinstance(self.paper, PapertradeRewardState)
        ):
            raise RuntimeAuthorityError("Papertrade settlement cash observation is invalid")
        try:
            _signed_decimal(self.amount, "settlement cash", bounded=True)
        except RunnerFactContractError as error:
            raise RuntimeAuthorityError(
                "Papertrade settlement cash exceeds the wire range"
            ) from error


@dataclass(frozen=True)
class PapertradeOpeningObservation:
    flat: HandoffFlatWitness
    settlement_cash: PapertradeSettlementCash


@dataclass(frozen=True)
class HandoffFlatWitness:
    account_material_keccak256: str
    native_block: int
    native_covered_block: int
    native_timestamp: int
    public_block: int
    public_timestamp: int
    finalized_block: int
    finalized_block_hash: str
    finalized_timestamp: int

    def __post_init__(self) -> None:
        if (
            not all(
                type(number) is int and 0 < number < 2**64
                for number in (
                    self.native_block,
                    self.native_covered_block,
                    self.native_timestamp,
                    self.public_block,
                    self.public_timestamp,
                    self.finalized_block,
                    self.finalized_timestamp,
                )
            )
            or not self.finalized_block <= self.native_block <= self.native_covered_block
            or self.public_block < self.finalized_block
            or min(self.native_timestamp, self.public_timestamp) < self.finalized_timestamp
            or not all(
                type(digest) is str and re.fullmatch(r"0x[0-9a-f]{64}", digest)
                for digest in (self.account_material_keccak256, self.finalized_block_hash)
            )
        ):
            raise RuntimeAuthorityError("handoff flat witness is invalid")

    def canonical_payload(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"), sort_keys=True)

    def require_source(self, source: HandoffSourceEvidence) -> None:
        self.require_stop(source.stop)

    def require_stop(self, stop: SourceStopWitness) -> None:
        if (
            self.finalized_block < stop.trading_covered_block
            or self.finalized_timestamp < stop.checkpoint.source_timestamp
        ):
            raise RuntimeAuthorityError("handoff flat witness is behind the original stop")

    def require_fresh(self, *, now: float, maximum_age: int) -> None:
        if (
            type(maximum_age) is not int
            or maximum_age <= 0
            or not all(
                0 <= now - timestamp <= maximum_age
                for timestamp in (
                    self.native_timestamp,
                    self.public_timestamp,
                    self.finalized_timestamp,
                )
            )
        ):
            raise RuntimeAuthorityError("handoff flat witness expired before recording")

    def require_not_behind(self, previous: HandoffFlatWitness) -> None:
        if any(
            new < old
            for new, old in (
                (self.finalized_block, previous.finalized_block),
                (self.finalized_timestamp, previous.finalized_timestamp),
                (self.native_block, previous.native_block),
                (self.native_covered_block, previous.native_covered_block),
                (self.native_timestamp, previous.native_timestamp),
                (self.public_block, previous.public_block),
                (self.public_timestamp, previous.public_timestamp),
            )
        ) or (
            self.finalized_block == previous.finalized_block
            and self.finalized_block_hash != previous.finalized_block_hash
        ):
            raise RuntimeAuthorityError(
                "handoff venue evidence regressed from the recorded boundary"
            )


def _record_identity(source: HandoffSourceEvidence, generation: int) -> tuple[str, str, int, str]:
    return (
        source.request.account_scope,
        str(source.request.transfer_id),
        generation,
        _source_session_digest(
            source.request.canonical_payload(),
            source.stop.canonical_payload(),
            source.permit_digest,
            *(session.canonical_payload() for session in source.sessions),
        ),
    )


def export_source_boundary(
    account: RuntimeAccountIdentity,
    source: HandoffSourceEvidence,
    generation: int,
    witness: HandoffFlatWitness,
) -> bytes:
    if (
        account.scope_digest != source.request.account_scope
        or source.request.source_control != "local"
        or type(generation) is not int
        or not 0 < generation < 2**63
    ):
        raise RuntimeAuthorityError("handoff source boundary identity differs")
    witness.require_source(source)
    return json.dumps(
        {
            "schema_version": 1,
            "account": asdict(account),
            "request": asdict(source.request),
            "source_process_generation": generation,
            "source_evidence_sha256": _record_identity(source, generation)[3],
            "source_stop_covered_block": source.stop.trading_covered_block,
            "source_stop_timestamp": source.stop.checkpoint.source_timestamp,
            "flat": asdict(witness),
        },
        default=str,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")


def read_flat_witness(
    connection: sqlite3.Connection, source: HandoffSourceEvidence, generation: int
) -> HandoffFlatWitness | None:
    if handoff_schema_version(connection) < 5:
        return None
    identity = _record_identity(source, generation)
    row = connection.execute(
        "SELECT * FROM runtime_handoff_flat WHERE scope=?", (source.request.account_scope,)
    ).fetchone()
    if row is None:
        return None
    try:
        payload = row["witness"]
        if (
            tuple(row)[:4] != identity
            or type(payload) is not str
            or not 0 < len(payload) <= 4096
            or row["witness_sha256"] != _source_session_digest(*identity, payload)
        ):
            raise ValueError("flat evidence binding differs")
        witness = HandoffFlatWitness(**json.loads(payload))
        if witness.canonical_payload() != payload:
            raise ValueError("flat evidence payload is not canonical")
        witness.require_source(source)
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise RuntimeStorageUnavailable("handoff flat witness is unavailable") from error
    return witness


def persist_flat_witness(
    connection: sqlite3.Connection,
    source: HandoffSourceEvidence,
    generation: int,
    witness: HandoffFlatWitness,
) -> HandoffFlatWitness:
    previous = read_flat_witness(connection, source, generation)
    if previous is not None:
        return previous
    _upgrade_registry(connection, 5)
    record = (*_record_identity(source, generation), witness.canonical_payload())
    connection.execute(
        "INSERT INTO runtime_handoff_flat VALUES (?,?,?,?,?,?)",
        (*record, _source_session_digest(*record)),
    )
    return witness
