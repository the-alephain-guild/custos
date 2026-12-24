"""Atomic opening decisions and generation-scoped platform execution permissions."""

from __future__ import annotations

import base64
import json
import time
from decimal import Context, Decimal, localcontext
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from custos.core.platform_process_identity import (
    PAPERTRADE_NATIVE_SEND_TABLE,
    PAPERTRADE_OPENING_DISPATCH_TABLE,
    RECOVERED_OPENING_FACTS_TABLE,
)

RECOVERED_OPENING_FACTS_DDL = """
    CREATE TABLE IF NOT EXISTS runner_recovered_opening_facts (
      event_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, scope BLOB NOT NULL, facts BLOB NOT NULL
    )
"""
PAPERTRADE_OPENING_DISPATCH_DDL = """
    CREATE TABLE IF NOT EXISTS runner_papertrade_opening_dispatch (
      instance_id TEXT NOT NULL, client_order_id TEXT NOT NULL,
      owner_id TEXT NOT NULL REFERENCES platform_process_bindings(owner_id),
      journal_id TEXT NOT NULL, minimum_revision INTEGER NOT NULL CHECK(minimum_revision>0),
      policy_id TEXT NOT NULL, reserved_notional TEXT NOT NULL,
      phase TEXT NOT NULL CHECK(phase IN ('queued','attempted')),
      PRIMARY KEY(instance_id,client_order_id),
      FOREIGN KEY(instance_id,client_order_id)
        REFERENCES order_reservation(deployment_instance_id,client_order_id)
    )
"""
PAPERTRADE_NATIVE_SEND_DDL = """
    CREATE TABLE IF NOT EXISTS runner_papertrade_native_send (
      instance_id TEXT NOT NULL, client_order_id TEXT NOT NULL,
      owner_id TEXT NOT NULL REFERENCES platform_process_bindings(owner_id),
      journal_id TEXT NOT NULL, minimum_revision INTEGER NOT NULL CHECK(minimum_revision>0),
      binding_json BLOB NOT NULL CHECK(typeof(binding_json)='blob'),
      receipt_json BLOB CHECK(receipt_json IS NULL OR typeof(receipt_json)='blob'),
      PRIMARY KEY(instance_id,client_order_id)
    )
"""
OPENING_EXTENSION_DDL = {
    RECOVERED_OPENING_FACTS_TABLE: RECOVERED_OPENING_FACTS_DDL,
    PAPERTRADE_OPENING_DISPATCH_TABLE: PAPERTRADE_OPENING_DISPATCH_DDL,
    PAPERTRADE_NATIVE_SEND_TABLE: PAPERTRADE_NATIVE_SEND_DDL,
}


def install(connection):
    statements = """
        CREATE TABLE IF NOT EXISTS runner_opening_acknowledgements (
          release_id TEXT PRIMARY KEY, instance_id TEXT NOT NULL, generation INTEGER NOT NULL,
          command_fingerprint TEXT NOT NULL, account_identity BLOB NOT NULL,
          fact_batch_id TEXT NOT NULL, signed_fact_batch BLOB NOT NULL,
          observation BLOB NOT NULL, recorded_at_ns INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runner_opening_permissions (
          instance_id TEXT NOT NULL, generation INTEGER NOT NULL, owner_id TEXT NOT NULL,
          process_epoch INTEGER NOT NULL, command_fingerprint TEXT NOT NULL,
          release_id TEXT NOT NULL REFERENCES runner_opening_acknowledgements(release_id),
          continuity_inventory BLOB NOT NULL, recorded_at_ns INTEGER NOT NULL,
          PRIMARY KEY(instance_id,generation,owner_id)
        );
        CREATE TABLE IF NOT EXISTS runner_opening_confirmations (
          release_id TEXT PRIMARY KEY REFERENCES runner_opening_acknowledgements(release_id),
          event_id TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL, process_epoch INTEGER NOT NULL,
          exact_subject TEXT NOT NULL, exact_event_bytes BLOB NOT NULL, signed_envelope BLOB NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runner_opening_trade_events (
          event_id TEXT PRIMARY KEY, stream_key TEXT NOT NULL, generation INTEGER NOT NULL,
          seq INTEGER NOT NULL, kind TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS runner_opening_lifecycle (
          instance_id TEXT NOT NULL, generation INTEGER NOT NULL, lifecycle_state TEXT NOT NULL,
          command_fingerprint TEXT NOT NULL, PRIMARY KEY(instance_id,generation)
        );
        """
    for statement in statements.split(";"):
        if statement.strip():
            connection.execute(statement)
    for ddl in OPENING_EXTENSION_DDL.values():
        connection.execute(ddl)
    present = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
    }
    for name, statement in evidence_triggers().items():
        if name not in present:
            connection.execute(statement)


def evidence_triggers():
    triggers = {}
    for table in (
        "runner_opening_acknowledgements",
        "runner_opening_permissions",
        "runner_opening_confirmations",
        "runner_opening_trade_events",
        "runner_opening_lifecycle",
    ):
        for operation in ("UPDATE", "DELETE"):
            name = f"{table}_no_{operation.lower()}"
            triggers[name] = (
                f"CREATE TRIGGER {name} "
                f"BEFORE {operation} ON {table} BEGIN "
                "SELECT RAISE(ABORT,'opening execution evidence is retained'); END"
            )
        name = f"{table}_no_replace"
        triggers[name] = (
            f"CREATE TRIGGER {name} BEFORE INSERT ON {table} "
            f"WHEN EXISTS(SELECT 1 FROM {table} WHERE "
            + (
                "instance_id=NEW.instance_id AND generation=NEW.generation AND owner_id=NEW.owner_id"
                if table == "runner_opening_permissions"
                else "instance_id=NEW.instance_id AND generation=NEW.generation"
                if table == "runner_opening_lifecycle"
                else "release_id=NEW.release_id"
                if table in {"runner_opening_acknowledgements", "runner_opening_confirmations"}
                else "event_id=NEW.event_id"
            )
            + ") BEGIN SELECT RAISE(ABORT,'opening execution evidence is retained'); END"
        )

    return triggers


def _verified_ack(identity, row):
    from custos.core.runner_fact import RunnerStateDurabilityError, runner_fact_signing_preimage
    from custos.core.runner_opening_release_fact import RunnerOpeningReleaseFactV1

    try:
        payload = bytes(row["signed_fact_batch"])
        batch = json.loads(payload)
        Ed25519PublicKey.from_public_bytes(identity.public_key_bytes).verify(
            base64.urlsafe_b64decode(batch["signature"] + "=="), runner_fact_signing_preimage(batch)
        )
        (raw_fact,) = batch["facts"]
        fact = RunnerOpeningReleaseFactV1.model_validate(
            {key: value for key, value in raw_fact.items() if key != "seq"}
        )
        if (
            batch["batch_id"] != row["fact_batch_id"]
            or batch["deployment_instance_id"] != row["instance_id"]
            or batch["generation"] != row["generation"]
            or fact.outcome != "acknowledged"
            or fact.release_id != row["release_id"]
            or json.loads(row["account_identity"])
            != fact.account_inventory.observations.identity.rows[0].model_dump(mode="json")
        ):
            raise ValueError("acknowledgement identity differs")
        return UUID(row["fact_batch_id"]), payload
    except Exception as error:
        raise RunnerStateDurabilityError("opening acknowledgement history is invalid") from error


def record_confirmation(store, verified, signed_envelope):
    """Retain MODE's confirmation for the original local ACK and process owner."""
    from custos.core.runner_fact import RunnerStateAuthorityError

    receipt = verified.confirmation
    event = json.loads(verified.exact_signed_event_bytes)
    with store._outbox.scoped_connection(write=True) as connection:
        prior = connection.execute(
            "SELECT * FROM runner_opening_confirmations WHERE release_id=? OR event_id=?",
            (receipt.release_id, event["event_id"]),
        ).fetchall()
        if prior:
            if (
                len(prior) != 1
                or prior[0]["exact_subject"] != verified.exact_subject
                or bytes(prior[0]["exact_event_bytes"]) != verified.exact_signed_event_bytes
            ):
                raise RunnerStateAuthorityError("opening confirmation identity differs")
            return "replayed"

        desired, _ = _require_confirmation_ack(store, connection, receipt)
        permission = connection.execute(
            "SELECT p.owner_id,p.process_epoch FROM runner_opening_permissions p "
            "JOIN platform_process_heads h ON h.instance_id=p.instance_id AND h.owner_id=p.owner_id "
            "JOIN platform_process_bindings b ON b.owner_id=p.owner_id AND b.process_epoch=p.process_epoch "
            "WHERE p.release_id=? AND p.instance_id=? AND p.generation=? AND p.command_fingerprint=?",
            (
                receipt.release_id,
                receipt.deployment_instance_id,
                receipt.generation,
                desired.command_fingerprint,
            ),
        ).fetchone()
        if permission is None:
            raise RunnerStateAuthorityError("opening confirmation has no current ACK process owner")
        connection.execute(
            "INSERT INTO runner_opening_confirmations VALUES(?,?,?,?,?,?,?)",
            (
                receipt.release_id,
                event["event_id"],
                permission["owner_id"],
                permission["process_epoch"],
                verified.exact_subject,
                verified.exact_signed_event_bytes,
                signed_envelope,
            ),
        )
        return "recorded"


def _require_confirmation_ack(store, connection, receipt):
    from custos.core.runner_fact import RunnerStateAuthorityError, _sha256_hex
    from custos.core.utc_time import render_utc_nanos, utc_timestamp_key

    desired = store._decode_durable_desired_command(
        connection.execute(
            "SELECT * FROM desired_deployments WHERE deployment_instance_id=?",
            (receipt.deployment_instance_id,),
        ).fetchone(),
        UUID(receipt.deployment_instance_id),
    )
    command = desired.command
    if command.lifecycle_state != "running" or not command.is_papertrade_opening_start:
        raise RunnerStateAuthorityError("opening confirmation requires the held desired command")
    venue = command.deployment_spec["execution_config"]["nautilus_config"]["venue"]
    risk_until = venue.get("execution_window", {}).get("risk_increase_until")
    if (
        type(risk_until) is not int
        or not 0 < risk_until <= (2**64 - 1) // 10**9
        or receipt.expires_at != render_utc_nanos(risk_until * 10**9)
        or utc_timestamp_key(render_utc_nanos(time.time_ns()))
        >= utc_timestamp_key(receipt.expires_at)
    ):
        raise RunnerStateAuthorityError("opening confirmation differs from the signed window")

    ack = connection.execute(
        "SELECT * FROM runner_opening_acknowledgements WHERE release_id=?",
        (receipt.release_id,),
    ).fetchone()
    if ack is None or ack["command_fingerprint"] != desired.command_fingerprint:
        raise RunnerStateAuthorityError("opening confirmation has no current local ACK")
    _, payload = _verified_ack(store._identity, ack)
    batch = json.loads(payload)
    (fact,) = batch["facts"]
    scope = (
        "tenant_id",
        "trading_mode",
        "runner_id",
        "deployment_instance_id",
        "deployment_spec_id",
        "deployment_spec_digest",
        "generation",
    )
    if (
        any(getattr(receipt, field) != batch[field] for field in scope)
        or receipt.startup_event_id != json.loads(command.exact_signed_event_bytes)["event_id"]
        or receipt.release_command_event_id != fact["release_command_event_id"]
        or receipt.basis_version_digest != fact["basis_version_digest"]
        or receipt.ack_event_id != fact["event_id"]
        or receipt.ack_batch_id != batch["batch_id"]
        or receipt.ack_envelope_digest != _sha256_hex(payload)
        or utc_timestamp_key(receipt.confirmed_at) < utc_timestamp_key(batch["emitted_at"])
    ):
        raise RunnerStateAuthorityError("opening confirmation differs from the exact local ACK")
    return desired, ack


def require_native_confirmation(store, connection, lease, observation, authenticator):
    """Read the signed confirmation for this already held Native lease only."""
    from custos.core.runner_command_intake import VerifiedOpeningConfirmation
    from custos.core.runner_fact import RunnerStateAuthorityError
    from custos.core.utc_time import utc_timestamp_key

    rows = connection.execute(
        "SELECT c.* FROM runner_opening_confirmations c "
        "JOIN runner_opening_permissions p USING(release_id) "
        "WHERE p.instance_id=? AND p.generation=? AND p.owner_id=? AND p.process_epoch=? "
        "AND c.owner_id=p.owner_id AND c.process_epoch=p.process_epoch",
        (
            str(lease.authority.deployment_instance_id),
            lease.authority.generation,
            str(lease.owner_id),
            lease.process_epoch,
        ),
    ).fetchall()
    if not rows:
        return False
    if len(rows) != 1:
        raise RunnerStateAuthorityError("the held node has ambiguous MODE confirmations")
    row = rows[0]
    verified = authenticator.verify_opening_control(
        subject=row["exact_subject"], signed_envelope_bytes=bytes(row["signed_envelope"])
    )
    if (
        not isinstance(verified, VerifiedOpeningConfirmation)
        or verified.confirmation.release_id != row["release_id"]
        or verified.exact_signed_event_bytes != bytes(row["exact_event_bytes"])
        or json.loads(verified.exact_signed_event_bytes)["event_id"] != row["event_id"]
    ):
        raise RunnerStateAuthorityError("retained MODE confirmation differs from its signed bytes")
    desired, ack = _require_confirmation_ack(store, connection, verified.confirmation)
    inventory = observation.inventory
    original = json.loads(ack["observation"])
    if (
        desired.command_fingerprint != observation.token.command_fingerprint
        or observation.native is None
        or inventory["native_capture"]["kind"] != "papertrade_flat"
        or inventory["native_capture"]["native_journal_id"]
        != original["native_capture"]["native_journal_id"]
        or inventory["equity_binding"]["amount"] != original["equity_binding"]["amount"]
        or utc_timestamp_key(inventory["equity_binding"]["observed_at"])
        < utc_timestamp_key(verified.confirmation.confirmed_at)
    ):
        raise RunnerStateAuthorityError("opening confirmation requires fresh matching held cash")
    lease.require_observed_account(inventory)
    return True


def _require_observation(store, desired, observation, manifest, *, initial=True):
    from custos.core.opening_inventory_contract import (
        PapertradeCashCapture,
        normalize_opening_inventory,
        require_opening_inventory_support,
    )
    from custos.core.opening_observation import OpeningObservationBundle
    from custos.core.runner_command_intake import VerifiedRunnerCommand
    from custos.core.runner_fact import (
        RunnerStateAuthorityError,
        _canonical_json_bytes,
        _sha256_hex,
        _signed_decimal,
    )

    authority = store._authority_resolver(
        VerifiedRunnerCommand(
            desired.command,
            desired.command_fingerprint,
            desired.verification_receipt,
        )
    )
    command = desired.command
    expected_authority = {
        "tenant_id": command.tenant_id,
        "trading_mode": command.trading_mode,
        "runner_id": command.runner_id,
        "deployment_instance_id": command.deployment_instance_id,
        "deployment_spec_id": command.deployment_spec_id,
        "deployment_spec_digest": command.deployment_spec_digest,
        "generation": command.generation,
        "strategy_id": command.strategy_id,
    }
    if any(getattr(authority, field) != expected for field, expected in expected_authority.items()):
        raise RunnerStateAuthorityError(
            "opening observation signing authority differs from current verified desired"
        )
    if (
        not isinstance(observation, OpeningObservationBundle)
        or observation.authority != authority
        or observation.token.source_kind != "platform"
        or observation.token.command_fingerprint != desired.command_fingerprint
        or (initial and observation.native is None)
        or observation.trading_gate != "awaiting_release"
        or _sha256_hex(_canonical_json_bytes(manifest)) != authority.capability_manifest_digest
        or manifest.get("fact_kind_projectors", {}).get("RunnerOpeningReleaseFact.v1") != "risk"
        or manifest.get("runner_fact_contracts", {}).get("risk", {}).get("opening_release") != "v1"
    ):
        raise RunnerStateAuthorityError(
            "opening acknowledgement lacks its current registered observation"
        )
    from custos.core.opening_observation import IndependentRiskSample

    sample = observation.native or observation.independent
    if observation.native is None and not isinstance(sample, IndependentRiskSample):
        raise RunnerStateAuthorityError(
            "opening continuity has no independently observed risk equity"
        )
    inventory = normalize_opening_inventory(
        observation.inventory,
        authority=authority,
        amount=_signed_decimal(sample.equity, "opening observation equity", bounded=True),
        currency=observation.currency,
        observed_at=sample.observed_at,
    )
    require_opening_inventory_support(inventory, manifest)
    capture = inventory["native_capture"]
    if isinstance(capture, dict) and capture.get("kind") == "papertrade_flat":
        PapertradeCashCapture.model_validate(capture).require_fresh(now=time.time())
    return authority, sample, inventory


def _require_owner(owner, lease, observation):
    from custos.core.platform_opening_observation import PlatformOpeningObservation
    from custos.core.runner_fact import RunnerStateAuthorityError

    if (
        not isinstance(owner, PlatformOpeningObservation)
        or owner.process_lease is not lease
        or owner.token != observation.token
        or owner.authority != observation.authority
    ):
        raise RunnerStateAuthorityError("opening observation lacks its synchronous host owner")
    owner.require_inventory(observation.inventory)


def commit_acknowledged(store, authenticator, release_id, lease, manifest, observation, owner=None):
    from custos.core.runner_fact import (
        RunnerStateAuthorityError,
        _canonical_json_bytes,
        _signed_decimal,
    )
    from custos.core.runner_opening_release_fact import opening_release_fact
    from custos.core.utc_time import utc_timestamp_key

    with store._outbox._connect() as connection:
        prior = connection.execute(
            "SELECT * FROM runner_opening_acknowledgements WHERE release_id=?", (str(release_id),)
        ).fetchone()
        if prior is not None:
            return _verified_ack(store._identity, prior)
        retained = connection.execute(
            "SELECT * FROM runner_opening_release_inbox WHERE release_id=?", (str(release_id),)
        ).fetchone()
    if retained is None:
        raise RunnerStateAuthorityError("opening release is absent")
    verified = authenticator.verify_opening_release(
        subject=retained["exact_subject"],
        signed_envelope_bytes=bytes(retained["signed_envelope"]),
    )
    if lease is None or lease.authority.deployment_instance_id != UUID(
        verified.command.deployment_instance_id
    ):
        raise RunnerStateAuthorityError(
            "opening acknowledgement requires its held platform process"
        )
    _require_owner(owner, lease, observation)
    with (
        store.opening_control_action(lease.authority, observation_owner=owner) as connection,
        lease.dispatch_control(connection),
    ):
        prior = connection.execute(
            "SELECT * FROM runner_opening_acknowledgements WHERE release_id=?", (str(release_id),)
        ).fetchone()
        if prior is not None:
            return _verified_ack(store._identity, prior)
        current = connection.execute(
            "SELECT * FROM runner_opening_release_inbox WHERE release_id=?", (str(release_id),)
        ).fetchone()
        if current is None or current["state"] != "awaiting_observation":
            raise RunnerStateAuthorityError("opening attempt is no longer awaiting observation")
        if bytes(current["exact_event_bytes"]) != verified.exact_signed_event_bytes:
            raise RunnerStateAuthorityError("opening command differs from retained bytes")
        desired = store._require_opening_release_desired(connection, verified)
        authority, sample, inventory = _require_observation(store, desired, observation, manifest)
        command = verified.command
        command.require_current_target(desired.command, inventory_identity(inventory))
        lease.require_observed_account(inventory)
        if utc_timestamp_key(sample.observed_at) < utc_timestamp_key(command.issued_at):
            raise RunnerStateAuthorityError("opening observation predates release")
        with localcontext(Context(prec=64)):
            if abs(sample.equity - Decimal(command.basis_amount)) > Decimal("0.00000001"):
                raise RunnerStateAuthorityError(
                    "opening observation does not match the frozen basis"
                )
        if connection.execute(
            "SELECT 1 FROM runner_opening_trade_events WHERE stream_key=?", (authority.stream_key,)
        ).fetchone():
            raise RunnerStateAuthorityError("the instance traded before opening acknowledgement")
        fact = opening_release_fact(
            authority=authority,
            release_id=command.release_id,
            release_command_event_id=json.loads(verified.exact_signed_event_bytes)["event_id"],
            basis_version_digest=command.basis_version_digest,
            outcome="acknowledged",
            reason=None,
            amount=_signed_decimal(sample.equity, "opening acknowledgement equity", bounded=True),
            currency=sample.currency,
            observed_at=sample.observed_at,
            account_inventory=inventory,
        )
        batch_id = store._outbox._enqueue_in_transaction(
            connection,
            authority,
            store._identity,
            [fact],
            opening_release_id=command.release_id,
        )
        if batch_id is None:
            raise RunnerStateAuthorityError("opening acknowledgement lost its atomic signed batch")
        payload = bytes(
            connection.execute(
                "SELECT payload FROM runner_fact_outbox WHERE batch_id=?", (str(batch_id),)
            ).fetchone()[0]
        )
        identity = _canonical_json_bytes(inventory["observations"]["identity"]["rows"][0])
        connection.execute(
            "INSERT INTO runner_opening_acknowledgements VALUES(?,?,?,?,?,?,?,?,?)",
            (
                command.release_id,
                command.deployment_instance_id,
                command.generation,
                desired.command_fingerprint,
                identity,
                str(batch_id),
                payload,
                _canonical_json_bytes(inventory),
                time.time_ns(),
            ),
        )
        _insert_permission(connection, lease, desired, command.release_id, inventory)
        connection.execute(
            "UPDATE runner_opening_release_inbox SET state='retired',retired_at_ns=? WHERE release_id=?",
            (time.time_ns(), command.release_id),
        )
        return batch_id, payload


def inventory_identity(inventory):
    from custos.core.opening_inventory_contract import (
        BinanceIdentity,
        NativeIdentity,
        PapertradeIdentity,
        ReportedIdentity,
    )

    (identity,) = inventory["observations"]["identity"]["rows"]
    kind = identity["kind"]
    if kind == "sandbox_account":
        return NativeIdentity.model_validate(identity)
    if kind == "papertrade_account":
        return PapertradeIdentity.model_validate(identity)
    if kind == "binance_account":
        return BinanceIdentity.model_validate(identity)
    return ReportedIdentity.model_validate(identity)


def _insert_permission(connection, lease, desired, release_id, inventory):
    from custos.core.runner_fact import _canonical_json_bytes

    connection.execute(
        "INSERT INTO runner_opening_permissions VALUES(?,?,?,?,?,?,?,?)",
        (
            str(lease.authority.deployment_instance_id),
            lease.authority.generation,
            str(lease.owner_id),
            lease.process_epoch,
            desired.command_fingerprint,
            release_id,
            _canonical_json_bytes(inventory),
            time.time_ns(),
        ),
    )


def require_permission(identity, connection, authority, lease=None):
    from custos.core.runner_fact import RunnerStateAuthorityError

    rows = connection.execute(
        "SELECT permission.*,ack.signed_fact_batch,ack.fact_batch_id,ack.account_identity,"
        "ack.observation,ack.command_fingerprint AS original_fingerprint,ack.generation AS original_generation "
        "FROM runner_opening_permissions permission JOIN runner_opening_acknowledgements ack USING(release_id) "
        "WHERE permission.instance_id=? AND permission.generation=?",
        (str(authority.deployment_instance_id), authority.generation),
    ).fetchall()
    for row in rows:
        if lease is not None and (
            row["owner_id"] != str(lease.owner_id) or row["process_epoch"] != lease.process_epoch
        ):
            continue
        desired = connection.execute(
            "SELECT command_fingerprint FROM desired_deployments WHERE deployment_instance_id=?",
            (row["instance_id"],),
        ).fetchone()
        if desired is None or row["command_fingerprint"] != desired[0]:
            continue
        ack = dict(row)
        ack["generation"] = row["original_generation"]
        _verified_ack(identity, ack)
        return
    raise RunnerStateAuthorityError(
        "opening execution permission is absent for the current process"
    )


def node_permission_is_valid(identity, connection, authority, lease, fingerprint) -> bool:
    """Whether this process was released on its own generation, after a later command.

    ``require_permission`` binds a permission to the current desired command, which a
    later command has replaced, so this binds it to the node's own running command
    instead. No row for this owner means the process was never released: a restarted
    process has a new owner and never inherits its predecessor's release. A row that
    exists but does not match, or cannot be verified, raises; it is never read as
    "never released"."""
    from custos.core.runner_fact import RunnerStateAuthorityError

    row = connection.execute(
        "SELECT permission.*,ack.signed_fact_batch,ack.fact_batch_id,ack.account_identity,"
        "ack.observation,ack.generation AS original_generation "
        "FROM runner_opening_permissions permission JOIN runner_opening_acknowledgements ack "
        "USING(release_id) "
        "WHERE permission.instance_id=? AND permission.generation=? AND permission.owner_id=?",
        (str(authority.deployment_instance_id), authority.generation, str(lease.owner_id)),
    ).fetchone()
    if row is None:
        if connection.execute(
            "SELECT 1 FROM runner_opening_permissions "
            "WHERE instance_id=? AND generation=? AND owner_id=?",
            (str(authority.deployment_instance_id), authority.generation, str(lease.owner_id)),
        ).fetchone():
            raise RunnerStateAuthorityError("opening permission has no retained acknowledgement")
        return False
    if row["process_epoch"] != lease.process_epoch or row["command_fingerprint"] != fingerprint:
        raise RunnerStateAuthorityError("opening permission differs from the retiring process")
    ack = dict(row)
    ack["generation"] = row["original_generation"]
    _verified_ack(identity, ack)
    return True


def _require_binance_continuity(prior, command, inventory, captures) -> None:
    """The account is the exchange's own, so a later complete reading of it continues a release.

    The capture names no process: a new one proves the account again instead of the
    node. ``inventory_complete`` is not required, because a released account may hold a
    position; every dimension must still be proven.
    """
    from custos.core.opening_inventory_contract import BinanceBracketCapture
    from custos.core.runner_fact import RunnerStateAuthorityError
    from custos.core.utc_time import utc_timestamp_key

    capture = BinanceBracketCapture.model_validate(inventory["native_capture"])
    if (
        inventory["status"] != "observed"
        or not all(value is True for value in inventory["completeness"].values())
        or inventory["observations"]["identity"]["rows"] != [json.loads(prior["account_identity"])]
        or utc_timestamp_key(capture.observed_at) < utc_timestamp_key(command.issued_at)
        or any(
            previous.get("kind") != "binance_usdm_bracket"
            or capture.server_time_ms <= previous["server_time_ms"]
            for previous in captures
        )
    ):
        raise RunnerStateAuthorityError("opening account continuity is unproven or reset")


def rebind(store, lease, manifest, observation, owner=None):
    from custos.core.reduce_only import enter, takeover_id
    from custos.core.runner_fact import RunnerStateAuthorityError
    from custos.core.utc_time import render_utc_nanos, utc_timestamp_key

    if lease is None:
        raise RunnerStateAuthorityError("opening continuity requires its held platform process")
    _require_owner(owner, lease, observation)
    with (
        store.opening_control_action(lease.authority, observation_owner=owner) as connection,
        lease.dispatch_control(connection),
    ):
        current = connection.execute(
            "SELECT * FROM desired_deployments WHERE deployment_instance_id=?",
            (str(lease.authority.deployment_instance_id),),
        ).fetchone()
        desired = store._decode_durable_desired_command(
            current, lease.authority.deployment_instance_id
        )
        if desired.command.lifecycle_state != "running":
            raise RunnerStateAuthorityError(
                "opening continuity requires the current running command"
            )
        prior = connection.execute(
            "SELECT * FROM runner_opening_acknowledgements WHERE instance_id=? ORDER BY generation DESC LIMIT 1",
            (str(lease.authority.deployment_instance_id),),
        ).fetchone()
        if prior is None:
            raise RunnerStateAuthorityError("an unanswered opening attempt cannot be inherited")
        _, signed = _verified_ack(store._identity, prior)
        batch = json.loads(signed)
        command = desired.command
        for field in (
            "tenant_id",
            "trading_mode",
            "runner_id",
            "deployment_instance_id",
            "deployment_spec_id",
            "deployment_spec_digest",
        ):
            if batch[field] != str(getattr(command, field)):
                raise RunnerStateAuthorityError(
                    "opening continuity differs from the released scope"
                )
        if (
            command.generation < prior["generation"]
            or connection.execute(
                "SELECT 1 FROM runner_opening_lifecycle WHERE instance_id=? AND generation>? "
                "AND lifecycle_state IN ('stopped','archived')",
                (prior["instance_id"], prior["generation"]),
            ).fetchone()
        ):
            raise RunnerStateAuthorityError("a stopped opening authority cannot be resumed")
        existing = connection.execute(
            "SELECT 1 FROM runner_opening_permissions WHERE instance_id=? AND generation=? AND owner_id=?",
            (
                str(lease.authority.deployment_instance_id),
                lease.authority.generation,
                str(lease.owner_id),
            ),
        ).fetchone()
        if existing is not None:
            require_permission(store._identity, connection, lease.authority, lease)
            return prior["release_id"]
        _, sample, inventory = _require_observation(
            store, desired, observation, manifest, initial=False
        )
        captures = [
            json.loads(row[0])["native_capture"]
            for row in connection.execute(
                "SELECT continuity_inventory FROM runner_opening_permissions WHERE instance_id=? AND release_id=?",
                (prior["instance_id"], prior["release_id"]),
            )
        ]
        capture = inventory["native_capture"]
        if isinstance(capture, dict) and capture.get("kind") == "papertrade_flat":
            raise RunnerStateAuthorityError(
                "Papertrade release continuity requires its own recovery proof"
            )
        if isinstance(capture, dict) and capture.get("kind") == "binance_usdm_bracket":
            _require_binance_continuity(prior, command, inventory, captures)
            lease.require_observed_account(inventory)
            _insert_permission(connection, lease, desired, prior["release_id"], inventory)
            # With the permission or not at all: a position taken over may only be reduced
            # until a person has looked at it.
            enter(
                connection,
                lease.authority.deployment_instance_id,
                lease.authority.generation,
                takeover_id(lease),
                "takeover",
            )
            require_permission(store._identity, connection, lease.authority, lease)
            return prior["release_id"]
        if (
            inventory["status"] != "observed"
            or inventory["native_capture"] is None
            or not all(value is True for value in inventory["completeness"].values())
            or inventory["observations"]["identity"]["rows"]
            != [json.loads(prior["account_identity"])]
            or utc_timestamp_key(render_utc_nanos(capture["observed_at_ns"]))
            < utc_timestamp_key(command.issued_at)
            or any(
                capture["observed_at_ns"] < previous["observed_at_ns"]
                or (
                    capture["node_instance_id"] == previous["node_instance_id"]
                    and capture["capture_sequence"] <= previous["capture_sequence"]
                )
                for previous in captures
            )
            or utc_timestamp_key(sample.observed_at) < utc_timestamp_key(command.issued_at)
        ):
            raise RunnerStateAuthorityError("opening account continuity is unproven or reset")
        lease.require_observed_account(inventory)
        _insert_permission(connection, lease, desired, prior["release_id"], inventory)
        require_permission(store._identity, connection, lease.authority, lease)
        return prior["release_id"]


def released_generation(store, instance):
    """The generation whose opening release this runner acknowledged last, or None.

    Taken from the acknowledgement: a permission also carries a later generation that only
    continued the release.
    """
    with store._outbox._connect() as connection:
        row = connection.execute(
            "SELECT * FROM runner_opening_acknowledgements WHERE instance_id=? ORDER BY generation DESC LIMIT 1",
            (str(instance),),
        ).fetchone()
        if row is None:
            return None
        _verified_ack(store._identity, row)
        return int(row["generation"])


def has_acknowledgement(store, instance):
    return released_generation(store, instance) is not None
