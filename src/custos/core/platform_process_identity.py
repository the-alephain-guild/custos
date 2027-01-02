"""Closed platform ownership identities, independent of execution permission."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, get_args
from uuid import UUID

from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.runtime_authority import RuntimeAccountIdentity, RuntimeAuthorityError

RECOVERED_OPENING_FACTS_TABLE = "runner_recovered_opening_facts"
RECOVERED_OPENING_FACTS_MARKER = "runner_recovered_opening_facts_required"
PAPERTRADE_OPENING_DISPATCH_TABLE = "runner_papertrade_opening_dispatch"
PAPERTRADE_OPENING_DISPATCH_MARKER = "runner_papertrade_opening_dispatch_required"
PAPERTRADE_NATIVE_SEND_TABLE = "runner_papertrade_native_send"
PAPERTRADE_NATIVE_SEND_MARKER = "runner_papertrade_native_send_required"
OPENING_EXTENSION_MARKERS = {
    RECOVERED_OPENING_FACTS_TABLE: RECOVERED_OPENING_FACTS_MARKER,
    PAPERTRADE_OPENING_DISPATCH_TABLE: PAPERTRADE_OPENING_DISPATCH_MARKER,
    PAPERTRADE_NATIVE_SEND_TABLE: PAPERTRADE_NATIVE_SEND_MARKER,
}
PLATFORM_HISTORY_TABLES = frozenset(
    "execution_run execution_event execution_history_run execution_history_event "
    "execution_history_writer execution_history_platform_grant".split()
)
PLATFORM_HISTORY_MARKER = "platform_execution_history_required"
# A refusal signed as stopped waits here while the node of its instance cannot be
# stopped. Kept only for the life of the process that wrote it: a restart ends
# the node, so the next startup settles or clears every row.
REFUSAL_PENDING_STOP_TABLE = "runner_refusal_pending_stop"
REFUSAL_PENDING_STOP_DDL = """
    CREATE TABLE IF NOT EXISTS runner_refusal_pending_stop (
      deployment_instance_id TEXT PRIMARY KEY,
      generation INTEGER NOT NULL CHECK (generation > 0),
      command_fingerprint TEXT NOT NULL,
      delivery_id TEXT NOT NULL,
      outcome TEXT NOT NULL CHECK (outcome IN ('retry_exhausted', 'conflict')),
      reason_code TEXT NOT NULL,
      stage TEXT NOT NULL CHECK (stage IN ('stop', 'sign')),
      running_generation INTEGER CHECK (running_generation IS NULL OR running_generation > 0),
      running_command_fingerprint TEXT,
      exact_subject TEXT NOT NULL,
      verification_receipt TEXT NOT NULL,
      canonical_command TEXT NOT NULL,
      exact_event_bytes BLOB NOT NULL,
      attempts INTEGER NOT NULL CHECK (attempts > 0),
      recorded_at_ns INTEGER NOT NULL,
      updated_at_ns INTEGER NOT NULL
    )
"""
# The name the engine gave a deployment's strategy. It is part of the id of every position
# of that strategy, so a fill learned before the engine runs can be booked under that id.
# And whether a run of it has kept its risk state: one that then finds none has lost it.
ENGINE_STRATEGY_TABLE = "runner_engine_strategy"
ENGINE_STRATEGY_DDL = """
    CREATE TABLE IF NOT EXISTS runner_engine_strategy (
      deployment_instance_id TEXT PRIMARY KEY,
      strategy_id TEXT NOT NULL,
      recorded_at_ns INTEGER NOT NULL,
      keeps_risk_state INTEGER NOT NULL DEFAULT 0 CHECK (keeps_risk_state IN (0, 1))
    )
"""
# When a deployment could only reduce its position, why, and who let it add again.
REDUCE_ONLY_TABLE = "runner_reduce_only"
REDUCE_ONLY_DDL = """
    CREATE TABLE IF NOT EXISTS runner_reduce_only (
      takeover_id TEXT PRIMARY KEY,
      deployment_instance_id TEXT NOT NULL,
      generation INTEGER NOT NULL CHECK (generation > 0),
      cause TEXT NOT NULL CHECK (cause IN ('takeover', 'operator')),
      operator TEXT,
      reason TEXT,
      entered_at_ns INTEGER NOT NULL,
      released_at_ns INTEGER,
      released_by TEXT,
      release_reason TEXT,
      CHECK ((released_at_ns IS NULL) = (released_by IS NULL))
    )
"""
# Restarts of the runner a person announced, so that they use up no restart of a deployment.
PLANNED_RESTART_TABLE = "runner_planned_restart"
PLANNED_RESTART_DDL = """
    CREATE TABLE IF NOT EXISTS runner_planned_restart (
      registration_id TEXT PRIMARY KEY,
      deployment_instance_id TEXT NOT NULL,
      generation INTEGER NOT NULL CHECK (generation > 0),
      command_fingerprint TEXT NOT NULL,
      cause TEXT NOT NULL CHECK (cause IN ('host_maintenance')),
      operator TEXT NOT NULL,
      reason TEXT NOT NULL,
      registered_at_ns INTEGER NOT NULL,
      valid_until_ns INTEGER NOT NULL,
      outcome TEXT CHECK (outcome IN ('used', 'lapsed')),
      ended_at_ns INTEGER,
      CHECK ((outcome IS NULL) = (ended_at_ns IS NULL))
    )
"""
# The end of the last ledger period a deployment reported.
LEDGER_PERIOD_TABLE = "runner_ledger_period"
LEDGER_PERIOD_DDL = """
    CREATE TABLE IF NOT EXISTS runner_ledger_period (
      deployment_instance_id TEXT PRIMARY KEY,
      generation INTEGER NOT NULL CHECK (generation > 0),
      reported_through TEXT NOT NULL,
      recorded_at_ns INTEGER NOT NULL
    )
"""
# The wallet balance a deployment was last matched at, one row for each settled currency.
WALLET_BALANCE_TABLE = "runner_wallet_balance"
WALLET_BALANCE_DDL = """
    CREATE TABLE IF NOT EXISTS runner_wallet_balance (
      deployment_instance_id TEXT NOT NULL,
      currency TEXT NOT NULL,
      account TEXT NOT NULL,
      since_ms INTEGER NOT NULL CHECK (since_ms >= 0),
      balance TEXT NOT NULL,
      asked_ms INTEGER NOT NULL CHECK (asked_ms >= 0),
      answered_ms INTEGER NOT NULL CHECK (answered_ms >= asked_ms),
      counted TEXT NOT NULL,
      recorded_at_ns INTEGER NOT NULL,
      PRIMARY KEY (deployment_instance_id, currency)
    )
"""
# A probe has no deployment instance. Its outstanding amount is included in
# the same runner exposure as normal reservations until verified closure.
PROBE_RESERVATION_TABLE = "runner_probe_reservation"
PROBE_RESERVATION_DDL = """
    CREATE TABLE IF NOT EXISTS runner_probe_reservation (
      approval_id TEXT PRIMARY KEY NOT NULL,
      execution_id TEXT UNIQUE NOT NULL,
      binding_digest TEXT NOT NULL CHECK(length(binding_digest)=64),
      policy_id TEXT NOT NULL REFERENCES runner_cap_policy(policy_id),
      reserved_notional TEXT NOT NULL,
      released INTEGER NOT NULL DEFAULT 0 CHECK(released IN (0,1))
    )
"""
# Matched wallet movements awaiting a signed period. Keep the existing
# balance and period tables readable when upgrading from earlier releases.
LEDGER_CLOSE_TABLE = "runner_ledger_close_request"
LEDGER_CLOSE_DDL = """
    CREATE TABLE IF NOT EXISTS runner_ledger_close_request (
      deployment_instance_id TEXT NOT NULL,
      generation INTEGER NOT NULL CHECK (generation > 0),
      through_second INTEGER NOT NULL CHECK (through_second > 0),
      PRIMARY KEY (deployment_instance_id, generation, through_second)
    )
"""

# Tables added to the runner state after the opening extensions, by DDL, oldest release
# first. A store written before one of them existed is upgraded in place by creating it.
RUNNER_STATE_EXTENSION_STEPS = (
    {REFUSAL_PENDING_STOP_TABLE: REFUSAL_PENDING_STOP_DDL},
    {
        ENGINE_STRATEGY_TABLE: ENGINE_STRATEGY_DDL,
        REDUCE_ONLY_TABLE: REDUCE_ONLY_DDL,
        PLANNED_RESTART_TABLE: PLANNED_RESTART_DDL,
        LEDGER_PERIOD_TABLE: LEDGER_PERIOD_DDL,
        WALLET_BALANCE_TABLE: WALLET_BALANCE_DDL,
    },
    {PROBE_RESERVATION_TABLE: PROBE_RESERVATION_DDL},
    {LEDGER_CLOSE_TABLE: LEDGER_CLOSE_DDL},
)
RUNNER_STATE_EXTENSION_DDL = {
    table: ddl for step in RUNNER_STATE_EXTENSION_STEPS for table, ddl in step.items()
}

PLATFORM_STATE_TABLES = (
    frozenset(
        """runner_fact_stream runner_fact_atomic_group runner_fact_seen_event runner_fact_outbox
    runner_fact_last_equity runner_fact_owed_month_close runner_terminal_valuation_fact
    runner_fact_stream_seal runner_fact_publication_receipt strategy_signal_stream
    strategy_signal_seen runner_order_identity runner_order_identity_release
    strategy_signal_outbox strategy_signal_publication_receipt runner_state_schema
    desired_deployments runner_opening_gate runner_opening_release_inbox
    runner_opening_acknowledgements runner_opening_permissions runner_opening_trade_events
    runner_opening_lifecycle runner_opening_confirmations
    artifact_activation runner_cap_policy
    runner_cap_policy_head runner_risk_latch runner_breaker_state applied_deployments
    command_outcomes runner_last_running_generation runner_stop_terminal runner_stop_pending_reap
    kept_command_unbound_notice command_in_progress_lease order_reservation
    runner_exposure_checkpoint runner_position_exposure_lot runner_order_reservation_event
    platform_process_bindings platform_process_heads""".split()
    )
    | frozenset(OPENING_EXTENSION_MARKERS)
    | PLATFORM_HISTORY_TABLES
    | frozenset(RUNNER_STATE_EXTENSION_DDL)
)


def platform_counter_triggers(
    *, omitted_opening_tables: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Return the closed trigger definition used by both installation and verification."""
    triggers = {
        "platform_store_identity_no_reinsert": """CREATE TRIGGER platform_store_identity_no_reinsert
            BEFORE INSERT ON runner_store_identity
            WHEN EXISTS(SELECT 1 FROM runner_store_identity)
            BEGIN SELECT RAISE(ABORT,'platform store identity is immutable'); END""",
        "platform_store_identity_immutable": """CREATE TRIGGER platform_store_identity_immutable
            BEFORE UPDATE ON runner_store_identity
            WHEN NEW.singleton<>OLD.singleton OR NEW.store_id<>OLD.store_id
              OR NEW.schema_revision<>OLD.schema_revision
              OR typeof(NEW.mutation_seq)<>'integer' OR NEW.mutation_seq<>OLD.mutation_seq+1
            BEGIN SELECT RAISE(ABORT,'platform store identity is immutable'); END""",
        "platform_store_identity_no_delete": """CREATE TRIGGER platform_store_identity_no_delete
            BEFORE DELETE ON runner_store_identity
            BEGIN SELECT RAISE(ABORT,'platform store identity is immutable'); END""",
    }
    for operation in ("UPDATE", "DELETE"):
        name = f"platform_process_bindings_no_{operation.lower()}"
        triggers[name] = (
            f"CREATE TRIGGER {name} BEFORE {operation} ON platform_process_bindings "
            "BEGIN SELECT RAISE(ABORT,'platform process binding is append-only'); END"
        )
    triggers["platform_process_bindings_no_replace"] = (
        "CREATE TRIGGER platform_process_bindings_no_replace BEFORE INSERT ON platform_process_bindings "
        "WHEN EXISTS(SELECT 1 FROM platform_process_bindings WHERE owner_id=NEW.owner_id) "
        "BEGIN SELECT RAISE(ABORT,'platform process binding is append-only'); END"
    )
    for table, marker in OPENING_EXTENSION_MARKERS.items():
        if table in omitted_opening_tables:
            continue
        subject = {
            RECOVERED_OPENING_FACTS_TABLE: "recovered opening facts",
            PAPERTRADE_OPENING_DISPATCH_TABLE: "Papertrade opening dispatch",
            PAPERTRADE_NATIVE_SEND_TABLE: "Papertrade Native send",
        }[table]
        triggers[marker] = (
            f"CREATE TRIGGER {marker} "
            "BEFORE UPDATE ON runner_state_schema "
            "WHEN NOT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' "
            f"AND name='{table}') "
            f"BEGIN SELECT RAISE(ABORT,'{subject} table is required'); END"
        )
    if not (PLATFORM_HISTORY_TABLES & omitted_opening_tables):
        tables = ",".join(f"'{table}'" for table in sorted(PLATFORM_HISTORY_TABLES))
        triggers[PLATFORM_HISTORY_MARKER] = (
            f"CREATE TRIGGER {PLATFORM_HISTORY_MARKER} BEFORE UPDATE ON runner_state_schema "
            f"WHEN (SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ({tables}))"
            f"<>{len(PLATFORM_HISTORY_TABLES)} "
            "BEGIN SELECT RAISE(ABORT,'platform execution history is required'); END"
        )
    if RECOVERED_OPENING_FACTS_TABLE not in omitted_opening_tables:
        triggers["runner_recovered_opening_facts_no_update"] = (
            "CREATE TRIGGER runner_recovered_opening_facts_no_update "
            "BEFORE UPDATE ON runner_recovered_opening_facts "
            "BEGIN SELECT RAISE(ABORT,'recovered opening facts are immutable'); END"
        )
        triggers["runner_recovered_opening_facts_no_replace"] = (
            "CREATE TRIGGER runner_recovered_opening_facts_no_replace "
            "BEFORE INSERT ON runner_recovered_opening_facts "
            "WHEN EXISTS(SELECT 1 FROM runner_recovered_opening_facts WHERE event_id=NEW.event_id) "
            "BEGIN SELECT RAISE(ABORT,'recovered opening facts are immutable'); END"
        )
    if PAPERTRADE_OPENING_DISPATCH_TABLE not in omitted_opening_tables:
        table = PAPERTRADE_OPENING_DISPATCH_TABLE
        triggers[f"{table}_guard_update"] = (
            f"CREATE TRIGGER {table}_guard_update BEFORE UPDATE ON {table} "
            "WHEN OLD.phase<>'queued' OR NEW.phase<>'attempted' "
            "OR NEW.instance_id<>OLD.instance_id OR NEW.client_order_id<>OLD.client_order_id "
            "OR NEW.owner_id<>OLD.owner_id OR NEW.journal_id<>OLD.journal_id "
            "OR NEW.minimum_revision<>OLD.minimum_revision "
            "OR NEW.policy_id<>OLD.policy_id OR NEW.reserved_notional<>OLD.reserved_notional "
            "BEGIN SELECT RAISE(ABORT,'Papertrade dispatch history is immutable'); END"
        )
        triggers[f"{table}_no_delete"] = (
            f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} "
            "BEGIN SELECT RAISE(ABORT,'Papertrade dispatch history is retained'); END"
        )
        triggers[f"{table}_no_replace"] = (
            f"CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table} "
            f"WHEN EXISTS(SELECT 1 FROM {table} WHERE instance_id=NEW.instance_id "
            "AND client_order_id=NEW.client_order_id) "
            "BEGIN SELECT RAISE(ABORT,'Papertrade dispatch history is retained'); END"
        )
    if PAPERTRADE_NATIVE_SEND_TABLE not in omitted_opening_tables:
        table = PAPERTRADE_NATIVE_SEND_TABLE
        immutable = " OR ".join(
            f"NEW.{column} IS NOT OLD.{column}"
            for column in (
                "instance_id",
                "client_order_id",
                "owner_id",
                "journal_id",
                "minimum_revision",
                "binding_json",
            )
        )
        triggers[f"{table}_guard_update"] = (
            f"CREATE TRIGGER {table}_guard_update BEFORE UPDATE ON {table} "
            f"WHEN OLD.receipt_json IS NOT NULL OR NEW.receipt_json IS NULL OR {immutable} "
            "BEGIN SELECT RAISE(ABORT,'Papertrade Native send is immutable'); END"
        )
        triggers[f"{table}_no_delete"] = (
            f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table} "
            "BEGIN SELECT RAISE(ABORT,'Papertrade Native send is retained'); END"
        )
        triggers[f"{table}_guard_insert"] = (
            f"CREATE TRIGGER {table}_guard_insert BEFORE INSERT ON {table} "
            f"WHEN NEW.receipt_json IS NOT NULL OR EXISTS(SELECT 1 FROM {table} "
            "WHERE instance_id=NEW.instance_id AND client_order_id=NEW.client_order_id) "
            "BEGIN SELECT RAISE(ABORT,'Papertrade Native send requires a fresh arm'); END"
        )
    # A writer attachment allocates provenance for future observations. Opening
    # the database does not itself advance the paired execution-store watermark.
    for table in sorted(
        PLATFORM_STATE_TABLES - omitted_opening_tables - {"execution_history_writer"}
    ):
        for operation in ("INSERT", "UPDATE", "DELETE"):
            name = f"platform_mutation_{table}_{operation.lower()}"
            triggers[name] = (
                f"CREATE TRIGGER {name} AFTER {operation} ON {table} "
                "BEGIN UPDATE runner_store_identity SET mutation_seq=mutation_seq+1 "
                "WHERE singleton=1; END"
            )
    return triggers


PlatformFenceReason = Literal[
    "unsupported_storage",
    "unsupported_account_identity",
    "platform_account_occupied",
    "platform_account_identity_invalid",
    "platform_account_aliases_differ",
    "platform_adapter_identity_differs",
    "platform_alias_lock_replaced",
    "platform_alias_lock_unavailable",
    "platform_desired_invalid",
    "platform_desired_stale",
    "platform_desired_not_running",
    "platform_epoch_exhausted",
    "platform_handoff_account_unavailable",
    "platform_owner_stale",
    "platform_owner_still_held",
    "platform_registry_already_exists",
    "platform_registry_binding_invalid",
    "platform_registry_continuity_regressed",
    "platform_registry_process_stale",
    "platform_registry_replaced",
    "platform_registry_schema_differs",
    "platform_registry_storage_unavailable",
    "platform_registry_storage_unsafe",
    "platform_registry_unavailable",
    "platform_stop_evidence_unavailable",
    "platform_storage_binding_differs",
    "platform_storage_continuity_regressed",
    "platform_storage_identity_invalid",
    "platform_storage_identity_missing",
    "platform_storage_replaced",
    "platform_storage_schema_differs",
    "platform_storage_unavailable",
    "platform_storage_unregistered",
]


class PlatformFenceError(RuntimeError):
    """A platform ownership or storage requirement cannot be proven."""

    def __init__(self, reason_code: PlatformFenceReason) -> None:
        if reason_code not in get_args(PlatformFenceReason):
            raise ValueError("unknown platform fence reason")
        self.reason_code = reason_code
        super().__init__(reason_code)


@dataclass(frozen=True, slots=True)
class PlatformStorageSnapshot:
    path: Path
    store_id: UUID
    mutation_seq: int
    file_identity: tuple[int, int]

    def __post_init__(self) -> None:
        if (
            not isinstance(self.store_id, UUID)
            or self.store_id.int == 0
            or not isinstance(self.path, Path)
            or not self.path.is_absolute()
            or type(self.mutation_seq) is not int
            or not 0 <= self.mutation_seq < 2**63
            or not isinstance(self.file_identity, tuple)
            or len(self.file_identity) != 2
            or any(type(value) is not int or value < 0 for value in self.file_identity)
        ):
            raise PlatformFenceError("platform_storage_identity_invalid")


def canonical_platform_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


@dataclass(frozen=True, slots=True)
class PlatformProcessContext:
    tenant_id: str
    runner_id: UUID
    authority: EngineLifecycleAuthority
    command_fingerprint: str
    _spec_bytes: bytes

    def __post_init__(self) -> None:
        if (
            not isinstance(self.authority, EngineLifecycleAuthority)
            or not isinstance(self.runner_id, UUID)
            or self.runner_id.int == 0
            or not isinstance(self.tenant_id, str)
            or not self.tenant_id
            or not isinstance(self.command_fingerprint, str)
            or re.fullmatch("[0-9a-f]{64}", self.command_fingerprint) is None
            or type(self._spec_bytes) is not bytes
        ):
            raise PlatformFenceError("platform_desired_invalid")
        try:
            value = json.loads(self._spec_bytes)
        except (ValueError, UnicodeError) as error:
            raise PlatformFenceError("platform_desired_invalid") from error
        if not isinstance(value, dict) or canonical_platform_bytes(value) != self._spec_bytes:
            raise PlatformFenceError("platform_desired_invalid")

    @property
    def spec(self) -> dict:
        return json.loads(self._spec_bytes)

    @property
    def binding_bytes(self) -> bytes:
        return canonical_platform_bytes(
            {
                "tenant_id": self.tenant_id,
                "runner_id": str(self.runner_id),
                "command_fingerprint": self.command_fingerprint,
                "spec": self.spec,
            }
        )

    @classmethod
    def from_binding_bytes(cls, raw: bytes) -> PlatformProcessContext:
        try:
            value = json.loads(raw)
            spec = value["spec"]
            context = cls(
                value["tenant_id"],
                UUID(value["runner_id"]),
                EngineLifecycleAuthority.from_spec(spec),
                value["command_fingerprint"],
                canonical_platform_bytes(spec),
            )
            if context.binding_bytes != raw:
                raise ValueError("platform process context is not canonical")
            return context
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise PlatformFenceError("platform_storage_binding_differs") from error

    @classmethod
    def from_durable_desired(cls, desired) -> PlatformProcessContext:
        from custos.core.runner_fact import DurableDesiredCommand

        if (
            not isinstance(desired, DurableDesiredCommand)
            or desired.command.lifecycle_state != "running"
        ):
            raise PlatformFenceError("platform_desired_not_running")
        command = desired.command
        spec = command.to_runtime_spec().model_dump(mode="json")
        if spec["connector"] == "papertrade" and not command.is_papertrade_opening_start:
            raise PlatformFenceError("platform_desired_invalid")
        return cls(
            command.tenant_id,
            command.runner_id,
            EngineLifecycleAuthority.from_verified_command(desired),
            desired.command_fingerprint,
            canonical_platform_bytes(spec),
        )


@dataclass(frozen=True, order=True, slots=True)
class PlatformAccountAlias:
    trading_mode: str
    kind: str
    value: str

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            canonical_platform_bytes(
                {
                    "domain": "custos.platform-process-alias.v1",
                    "trading_mode": self.trading_mode,
                    "kind": self.kind,
                    "value": self.value,
                }
            )
        ).hexdigest()


def papertrade_opening_account(context: PlatformProcessContext) -> RuntimeAccountIdentity:
    spec = context.spec
    try:
        venue = spec["nautilus_config"]["venue"]
        return RuntimeAccountIdentity(
            connector=spec["connector"],
            trading_mode=context.authority.trading_mode,
            chain_id=venue["chain_id"],
            exchange=venue["exchange"],
            wallet_address=venue["wallet_address"],
        )
    except (KeyError, TypeError, RuntimeAuthorityError) as error:
        raise RuntimeAuthorityError("platform opening account is invalid") from error


# Largest account id a consumer that reads JSON numbers as doubles still keeps exact.
_BINANCE_ACCOUNT_UID_MAX = 2**53 - 1
_BINANCE_ACCOUNT_UID = re.compile(r"[1-9][0-9]{0,15}")


def specified_binance_uid(spec: Mapping[str, Any]) -> int:
    """The Binance account a signed specification names: a decimal string, exactly."""

    config = spec.get("nautilus_config")
    venue = config.get("venue") if isinstance(config, Mapping) else None
    value = venue.get("binance_uid") if isinstance(venue, Mapping) else None
    if not isinstance(value, str) or _BINANCE_ACCOUNT_UID.fullmatch(value) is None:
        raise ValueError("the specification names no exact Binance account")
    if int(value) > _BINANCE_ACCOUNT_UID_MAX:
        raise ValueError("the specified Binance account is outside its exact range")
    return int(value)


def signed_account_aliases(context: PlatformProcessContext) -> tuple[PlatformAccountAlias, ...]:
    mode = context.authority.trading_mode
    spec = context.spec
    if spec["connector"] == "papertrade":
        try:
            account = papertrade_opening_account(context)
            scope = UUID(str(spec["credential_scope"]["scope_id"]))
            if scope.int == 0:
                raise ValueError("credential scope must not be nil")
        except (KeyError, TypeError, ValueError) as error:
            raise PlatformFenceError("platform_account_identity_invalid") from error
        return (
            PlatformAccountAlias(mode, "credential_scope", str(scope)),
            PlatformAccountAlias(mode, "venue_papertrade_account", account.scope_digest),
        )
    if mode == "sandbox":
        return (
            PlatformAccountAlias(
                mode, "platform_instance", str(context.authority.deployment_instance_id)
            ),
        )
    if spec["connector"] in {"binance", "binance_perpetual"}:
        try:
            uid = specified_binance_uid(spec)
            scope = UUID(str(spec["credential_scope"]["scope_id"]))
            if scope.int == 0:
                raise ValueError("credential scope must not be nil")
        except (KeyError, TypeError, ValueError) as error:
            raise PlatformFenceError("platform_account_identity_invalid") from error
        # Spot and perpetual are one account, so the prefix is the exchange and never
        # the venue name a specification may choose.
        return (
            PlatformAccountAlias(mode, "credential_scope", str(scope)),
            PlatformAccountAlias(mode, "venue_binance_uid", f"binance:{uid}"),
        )
    if spec["connector"] not in {"sodex", "sodex_perpetual"}:
        raise PlatformFenceError("unsupported_account_identity")
    options = spec.get("nautilus_config", {}).get("venue", {})
    raw_wallet = options.get("wallet_address")
    if not isinstance(raw_wallet, str):
        raise PlatformFenceError("platform_account_identity_invalid")
    wallet = raw_wallet.strip(" ").lower()
    wallet = wallet.removeprefix("0x")
    if re.fullmatch("[0-9a-f]{40}", wallet) is None or int(wallet, 16) == 0:
        raise PlatformFenceError("platform_account_identity_invalid")
    account = options.get("sodex_account_id")
    if isinstance(account, str) and re.fullmatch("0|[1-9][0-9]*", account):
        account = int(account)
    if type(account) is not int or not 0 < account < 2**64:
        raise PlatformFenceError("platform_account_identity_invalid")
    scope = UUID(str(spec["credential_scope"]["scope_id"]))
    if scope.int == 0:
        raise PlatformFenceError("platform_account_identity_invalid")
    # This is the CONTROL resolved spec venue alias, not the native ordinal account id.
    venue = str(options.get("name", spec["connector"])).strip(" ").lower()
    if re.fullmatch("[a-z0-9_-]+", venue) is None:
        raise PlatformFenceError("platform_account_identity_invalid")
    return tuple(
        sorted(
            (
                PlatformAccountAlias(mode, "credential_scope", str(scope)),
                PlatformAccountAlias(mode, "venue_wallet_address", "0x" + wallet),
                PlatformAccountAlias(mode, "venue_sodex_account_id", f"{venue}:{account}"),
            )
        )
    )


@dataclass(frozen=True, slots=True, init=False)
class PlatformAccountAliases:
    context: PlatformProcessContext
    aliases: tuple[PlatformAccountAlias, ...]
    adapter_binding: bytes

    def __init__(self, *args, **kwargs) -> None:
        raise PlatformFenceError("platform_adapter_identity_differs")

    @classmethod
    def _from_native_resolution(cls, context, aliases, adapter_binding):
        """Internal construction after the native resolver checks the real config."""
        result = object.__new__(cls)
        object.__setattr__(result, "context", context)
        object.__setattr__(result, "aliases", aliases)
        object.__setattr__(result, "adapter_binding", adapter_binding)
        result.__post_init__()
        return result

    def __post_init__(self) -> None:
        if (
            not isinstance(self.context, PlatformProcessContext)
            or type(self.aliases) is not tuple
            or self.aliases != signed_account_aliases(self.context)
        ):
            raise PlatformFenceError("platform_account_aliases_differ")
        if type(self.adapter_binding) is not bytes:
            raise PlatformFenceError("platform_adapter_identity_differs")
        try:
            value = json.loads(self.adapter_binding)
        except (ValueError, UnicodeError) as error:
            raise PlatformFenceError("platform_adapter_identity_differs") from error
        if not isinstance(value, dict) or canonical_platform_bytes(value) != self.adapter_binding:
            raise PlatformFenceError("platform_adapter_identity_differs")
        connector = self.context.spec["connector"]
        if value.get("connector") != connector:
            raise PlatformFenceError("platform_adapter_identity_differs")
        if connector == "papertrade":
            try:
                physical_binding = asdict(papertrade_opening_account(self.context))
            except RuntimeAuthorityError as error:
                raise PlatformFenceError("platform_adapter_identity_differs") from error
            if self.adapter_binding != canonical_platform_bytes(physical_binding):
                raise PlatformFenceError("platform_adapter_identity_differs")
        elif self.context.authority.trading_mode == "sandbox":
            if (
                set(value) != {"connector", "venue", "account_id", "account_type"}
                or not isinstance(value["venue"], str)
                or not value["venue"]
                or not isinstance(value["account_id"], str)
                or value["account_id"] in {"", "None"}
                or value["account_type"] not in {"CASH", "MARGIN", "BETTING", "WALLET"}
            ):
                raise PlatformFenceError("platform_adapter_identity_differs")
        elif connector in {"binance", "binance_perpetual"}:
            if value != {
                "connector": connector,
                "network": (
                    "testnet" if self.context.authority.trading_mode == "testnet" else "mainnet"
                ),
                "product": "usdm" if connector == "binance_perpetual" else "spot",
                "account_uid": specified_binance_uid(self.context.spec),
            }:
                raise PlatformFenceError("platform_adapter_identity_differs")
        else:
            expected_network = (
                "Network.TESTNET"
                if self.context.authority.trading_mode == "testnet"
                else "Network.MAINNET"
            )
            expected_market = "Market.PERPS" if connector == "sodex_perpetual" else "Market.SPOT"
            wallet = next(a.value for a in self.aliases if a.kind == "venue_wallet_address")
            account = int(self.context.spec["nautilus_config"]["venue"]["sodex_account_id"])
            if (
                set(value) != {"connector", "network", "market", "wallet_address", "account_id"}
                or value["network"] != expected_network
                or value["market"] != expected_market
                or value["wallet_address"] != wallet
                or type(value["account_id"]) is not int
                or value["account_id"] != account
            ):
                raise PlatformFenceError("platform_adapter_identity_differs")

    @property
    def aliases_bytes(self) -> bytes:
        return canonical_platform_bytes(
            [
                {"trading_mode": a.trading_mode, "kind": a.kind, "value": a.value}
                for a in self.aliases
            ]
        )


@dataclass(frozen=True, slots=True)
class PlatformProcessSnapshot:
    storage: PlatformStorageSnapshot
    context: PlatformProcessContext
    mirrors: tuple[PlatformProcessBinding, ...] = ()
    current_owner_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class PlatformProcessBinding:
    owner_id: UUID
    registry_id: UUID
    process_epoch: int
    aliases_bytes: bytes
    context_bytes: bytes
    adapter_binding: bytes


@dataclass(frozen=True, slots=True)
class PlatformAuthorityBinding:
    authority_root: Path
    registry_id: UUID
    host_scope_id: UUID
    schema_version: int = 1

    def __post_init__(self) -> None:
        if (
            not isinstance(self.authority_root, Path)
            or not self.authority_root.is_absolute()
            or ".." in self.authority_root.parts
            or not isinstance(self.registry_id, UUID)
            or self.registry_id.int == 0
            or not isinstance(self.host_scope_id, UUID)
            or self.host_scope_id.int == 0
            or type(self.schema_version) is not int
            or self.schema_version != 1
        ):
            raise PlatformFenceError("platform_registry_binding_invalid")
