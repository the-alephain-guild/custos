"""Archive approved platform observations alongside their signed outbox."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid5

from custos.contracts.crucible_runner_command import CrucibleRunnerDeploymentCommandV1
from custos.contracts.deployment import (
    CredentialScopeRefV1,
    RunnerExecutionConfigV1,
    StrategyReleaseArtifactSourceV1,
)
from custos.core.execution_history import (
    HISTORY_PRODUCER_DDL,
    ExecutionHistoryRun,
    PlatformHistoryIdentity,
    append_history_observation,
    install_history_producer_schema,
    observed_time_ns,
    register_history_observer,
)
from custos.core.runtime_authority import RuntimeAuthorityError, RuntimeStorageUnavailable

if TYPE_CHECKING:
    from custos.core.runner_fact import RunnerFactAuthority

_NAMESPACE = UUID("32cb60f9-17df-4dfb-9190-19d5b38717fa")
_HISTORICAL_KINDS = frozenset(
    {
        "execution_fill",
        "fee",
        "position_closed",
        "equity_snapshot",
        "position_snapshot",
        "RunnerOrderEventFact.v1",
        "RunnerFillCorrectionFact.v1",
        "venue_ledger_snapshot_manifest",
        "venue_ledger_snapshot_chunk",
    }
)
_GRANT_DDL = """CREATE TABLE execution_history_platform_grant (
    run_id TEXT PRIMARY KEY,
    document TEXT NOT NULL,
    authority_digest TEXT NOT NULL
)"""
PLATFORM_HISTORY_DDL = {**HISTORY_PRODUCER_DDL, "execution_history_platform_grant": _GRANT_DDL}


def install_platform_history(connection: sqlite3.Connection) -> None:
    install_history_producer_schema(connection)
    connection.execute(_GRANT_DDL)


def _run_id(owner: RunnerFactAuthority | CrucibleRunnerDeploymentCommandV1) -> UUID:
    return uuid5(
        _NAMESPACE,
        json.dumps(
            [
                owner.tenant_id,
                owner.trading_mode,
                str(owner.runner_id),
                str(owner.deployment_instance_id),
                str(owner.deployment_spec_id),
                owner.deployment_spec_digest,
                owner.generation,
            ],
            separators=(",", ":"),
        ),
    )


def remember_platform_history_grant(
    connection: sqlite3.Connection,
    command: CrucibleRunnerDeploymentCommandV1,
    authority_digest: str,
) -> None:
    """Retain the exact verified command binding after replacement by another generation."""
    # Persisting verified intent precedes runtime admission, including live promotion checks.
    spec = command.deployment_spec
    execution = RunnerExecutionConfigV1.model_validate(spec["execution_config"])
    scope = CredentialScopeRefV1.model_validate(spec["credential_scope"])
    source = command.artifact_source
    config = json.dumps(
        execution.strategy_config, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    run = ExecutionHistoryRun(
        run_id=_run_id(command),
        mode=command.trading_mode,
        origin="platform_signed",
        account_scope=scope.scope_digest,
        connector=execution.connector,
        strategy_digest=(
            source.snapshot.artifact_digest
            if isinstance(source, StrategyReleaseArtifactSourceV1)
            else source.snapshot.source_sha256
        ),
        configuration_digest=hashlib.sha256(config.encode()).hexdigest(),
        platform=PlatformHistoryIdentity(
            command.tenant_id, command.deployment_instance_id, command.deployment_spec_digest
        ),
    )
    record = run.canonical_json(), authority_digest
    connection.execute(
        "INSERT OR IGNORE INTO execution_history_platform_grant VALUES (?,?,?)",
        (str(run.run_id), *record),
    )
    row = connection.execute(
        "SELECT document,authority_digest FROM execution_history_platform_grant WHERE run_id=?",
        (str(run.run_id),),
    ).fetchone()
    if tuple(row) != record:
        raise RuntimeAuthorityError("signed execution history grant changed")
    register_history_observer(connection, run)


def capture_platform_history(
    connection: sqlite3.Connection,
    authority: RunnerFactAuthority,
    facts: Sequence[Mapping[str, Any]],
    *,
    process_generation: int,
    replay_only: bool = False,
) -> None:
    observations = [fact for fact in facts if fact["kind"] in _HISTORICAL_KINDS]
    if not observations:
        return
    run_id = str(_run_id(authority))
    grant = connection.execute(
        "SELECT document,authority_digest FROM execution_history_platform_grant WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if grant is None:
        if (
            connection.execute(
                "SELECT 1 FROM execution_history_run WHERE run_id=?", (run_id,)
            ).fetchone()
            is not None
        ):
            raise RuntimeStorageUnavailable(
                "registered platform execution history grant is missing"
            )
        if replay_only:
            return
        # Existing stores may have the exact current verified command but predate history capture.
        desired = connection.execute(
            """SELECT canonical_command,exact_event_bytes,verified_event_bytes_digest
               FROM desired_deployments WHERE deployment_instance_id=? AND tenant_id=?
               AND trading_mode=? AND runner_id=? AND deployment_spec_id=?
               AND deployment_spec_digest=? AND generation=?""",
            (
                str(authority.deployment_instance_id),
                authority.tenant_id,
                authority.trading_mode,
                str(authority.runner_id),
                str(authority.deployment_spec_id),
                authority.deployment_spec_digest,
                authority.generation,
            ),
        ).fetchone()
        if desired is None:
            return
        document, exact_bytes, digest = desired
        command = CrucibleRunnerDeploymentCommandV1.model_validate_json(document)
        if str(_run_id(command)) != run_id or hashlib.sha256(exact_bytes).hexdigest() != digest:
            raise RuntimeAuthorityError("history differs from the durable signed deployment")
        remember_platform_history_grant(connection, command, digest)
        grant = connection.execute(
            "SELECT document,authority_digest FROM execution_history_platform_grant WHERE run_id=?",
            (run_id,),
        ).fetchone()
    run = ExecutionHistoryRun.from_json(grant[0])
    for fact in observations:
        if (
            replay_only
            and connection.execute(
                "SELECT 1 FROM execution_event WHERE run_id=? AND event_id=?",
                (run_id, fact["event_id"]),
            ).fetchone()
            is None
        ):
            # A fact accepted before history capture has no original history record to verify.
            continue
        payload = {
            key: value for key, value in fact.items() if key not in {"kind", "event_id", "seq"}
        }
        append_history_observation(
            connection,
            run=run,
            event_id=fact["event_id"],
            kind=fact["kind"],
            payload=payload,
            source_time_ns=observed_time_ns(fact.get("occurred_at") or fact.get("observed_at")),
            authorization_digest=grant[1],
            authorization_epoch=authority.generation,
            process_generation=process_generation,
        )


def current_position_fills(
    connection: sqlite3.Connection, authority: RunnerFactAuthority
) -> list[dict[str, str]]:
    """The single-instrument takeover stream since the last signed position close."""
    from custos.core.execution_history import read_history

    run_id = _run_id(authority)
    grant = connection.execute(
        "SELECT document, authority_digest FROM execution_history_platform_grant WHERE run_id=?",
        (str(run_id),),
    ).fetchone()
    if grant is None:
        raise RuntimeStorageUnavailable("recovered close has no signed history grant")
    after = connection.execute(
        """SELECT COALESCE(MAX(h.sequence),0) FROM execution_history_event h
           JOIN execution_event e ON e.sequence=h.execution_sequence AND e.run_id=h.run_id
           WHERE h.run_id=? AND e.kind='position_closed'""",
        (str(run_id),),
    ).fetchone()[0]
    fills = []
    while True:
        batch = read_history(connection, run_id, after=after, limit=1000)
        if (
            batch.run.canonical_json() != grant[0]
            or batch.run.run_id != run_id
            or batch.run.origin != "platform_signed"
            or batch.run.connector != "binance_perpetual"
            or batch.run.mode != authority.trading_mode
            or batch.run.platform
            != PlatformHistoryIdentity(
                authority.tenant_id,
                authority.deployment_instance_id,
                authority.deployment_spec_digest,
            )
        ):
            raise RuntimeAuthorityError("recovered close differs from the signed history run")
        for event in batch.events:
            if (
                event.authorization_digest != grant[1]
                or event.authorization_epoch != authority.generation
                or event.kind in {"RunnerFillCorrectionFact.v1", "position_closed"}
            ):
                raise RuntimeAuthorityError("recovered close has unresolved execution history")
            if event.kind == "execution_fill":
                fills.append(json.loads(event.payload_json))
            after = event.sequence
        if after == batch.head:
            return fills
