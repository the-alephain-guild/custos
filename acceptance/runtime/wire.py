"""The wire formats a control plane speaks to a Runner, written out independently.

These are restated on purpose rather than imported: a harness that borrowed the
Runner's own encoders would agree with any mistake in them. Unit tests compare
them with the Runner's, and so does every scenario that a real Runner passes.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import nkeys  # type: ignore[import-untyped]
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

ENROLLMENT = "crucible.runner.enrollment.pop.v1"
ROTATION = "crucible.runner.credential.rotation.pop.v1"
REQUEST = "crucible.runner.machine.request.v1"
CAPABILITY = "crucible.runner_capability.publish.v1"
NATS_KEY = "crucible.runner.nats-key-possession.v1"
FACT_DOMAIN = b"CRUCIBLE-RUNNER-FACT-BATCH-V1\0"
FINGERPRINT_DOMAIN = b"CRUCIBLE-RUNNER-COMMAND-FINGERPRINT-V1\0"
TRANSPORT_PROFILE = "crucible.runner-nats-transport.v1"
FACT_STREAM = "CRUCIBLE_RUNNER_FACT_V1"
FACT_SUBJECTS = "crucible.runner.fact.v1.*.*.*"
SIGNAL_STREAM = "CRUCIBLE_RUNNER_STRATEGY_SIGNAL_V1"
SIGNAL_SUBJECTS = "crucible.runner.strategy-signal.v1.*.*.*"
SCOPE_BINDINGS = (
    ("settlement", "settlement_scope_bindings"),
    ("risk", "risk_scope_bindings"),
    ("reconciliation", "reconciliation_scope_bindings"),
    ("health", "health_scope_bindings"),
    ("deployment_lifecycle", "deployment_lifecycle_scope_bindings"),
)


def sha256(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical(value: object, *, ascii_only: bool = True) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=ascii_only, allow_nan=False
    ).encode("utf-8")


def digest(value: object) -> str:
    return sha256(canonical(value))


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def key_id(public_key: bytes) -> str:
    return f"ed25519-{sha256(public_key)[:32]}"


def proof(domain: str, fields: Mapping[str, object]) -> bytes:
    return "\n".join((domain, *(f"{name}={value}" for name, value in fields.items()))).encode()


def verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
    except (InvalidSignature, ValueError):
        return False
    return True


def verify_user_key(public_nkey: str, message: bytes, signature: bytes) -> bool:
    raw = base64.b32decode(public_nkey + "=" * (-len(public_nkey) % 8))
    return verify(raw[1:33], message, signature)


def framed(domain: bytes, subject: str, event: bytes) -> bytes:
    name = subject.encode("utf-8")
    return b"".join(
        (domain, len(name).to_bytes(4, "big"), name, len(event).to_bytes(8, "big"), event)
    )


def command_fingerprint(subject: str, event: bytes) -> str:
    return sha256(framed(FINGERPRINT_DOMAIN, subject, event))


def event_of(envelope: bytes) -> tuple[bytes, dict[str, Any]]:
    """The exact signed event bytes of an envelope and the document they hold."""
    raw = b64url_decode(json.loads(envelope)["event_bytes"])
    return raw, json.loads(raw)


# Capability publication -------------------------------------------------------------


def binding_evidence_digest(tenant: str, runner: str, manifest: Mapping[str, Any]) -> str:
    rows = []
    for projector, field in SCOPE_BINDINGS:
        for row in manifest.get(field, []):
            rows.append(
                {
                    "projector": projector,
                    "trading_mode": row["trading_mode"],
                    "deployment_instance_id": row["deployment_instance_id"],
                    "deployment_spec_id": row["deployment_spec_id"],
                    "deployment_spec_digest": row["deployment_spec_digest"],
                    "strategy_id": row["strategy_id"],
                    "source_policy_digest": row.get("source_policy_digest"),
                    "required_venues": [
                        {"venue": venue["venue"], "ledger_source": venue["ledger_source"]}
                        for venue in row.get("required_venues", [])
                    ],
                }
            )
    return digest({"schema_version": 1, "tenant_id": tenant, "runner_id": runner, "bindings": rows})


def bound_manifest(base: Mapping[str, Any], commands: Sequence[Mapping[str, Any]]) -> dict:
    """The candidate's own capability manifest, bound to the instances under test."""
    manifest = json.loads(canonical(base))
    # The Runner declares the runtime it observes in itself; a template must not.
    manifest.pop("runtime", None)
    for _, field in SCOPE_BINDINGS:
        template = manifest[field][0]
        rows = []
        for command in commands:
            row = dict(
                template,
                trading_mode=command["mode"],
                deployment_instance_id=command["deployment_instance_id"],
                deployment_spec_id=command["deployment_spec_id"],
                deployment_spec_digest=command["deployment_spec_digest"],
                strategy_id=command["deployment_spec"]["strategy_id"],
            )
            if "resource_id" in row:
                row["resource_id"] = command["deployment_instance_id"]
            if "source_policy_digest" in row:
                row["source_policy_digest"] = command["deployment_spec"]["source_policy_digest"]
                row["required_venues"] = command["deployment_spec"]["venue_source_policy"]
            rows.append(row)
        manifest[field] = rows
    return manifest


def capability_contract_digest(manifest: Mapping[str, Any]) -> str:
    """What a capability promises, without who runs it or which instances it is bound to."""
    left_out = {"agent_version", "runtime", *(field for _, field in SCOPE_BINDINGS)}
    return digest({name: value for name, value in manifest.items() if name not in left_out})


# Runner material --------------------------------------------------------------------


def development_material(subject: str, envelope: bytes, source_path: str) -> dict[str, Any]:
    event, document = event_of(envelope)
    command = document["payload"]
    spec = command["deployment_spec"]
    snapshot = spec["artifact_source"]["snapshot"]
    config_digest = digest(spec["execution_config"])
    identity = {
        "deployment_instance_id": command["deployment_instance_id"],
        "deployment_spec_id": command["deployment_spec_id"],
        "deployment_spec_digest": command["deployment_spec_digest"],
        "generation": command["generation"],
    }
    binding = {
        "kind": "development_source",
        "binding": {
            "schema_version": 1,
            **identity,
            "effective_config_digest": config_digest,
            "source_sha256": snapshot["source_sha256"],
            "publication_receipt_digest": snapshot["publication_receipt_digest"],
            "development_snapshot_digest": snapshot["snapshot_digest"],
            "promotable": False,
        },
    }
    return {
        "schema_version": 1,
        "tenant_id": command["tenant_id"],
        "runner_id": command["runner_id"],
        "trading_mode": command["mode"],
        **identity,
        "command_subject": subject,
        "command_event_sha256": sha256(event),
        "command_fingerprint": command_fingerprint(subject, event),
        "stored_command_fingerprint": digest(
            {
                "schema_version": 1,
                **identity,
                "artifact_source_digest": snapshot["snapshot_digest"],
                "effective_config_digest": config_digest,
                "desired_lifecycle_state": command["lifecycle_state"],
            }
        ),
        "artifact_binding_digest": digest(binding),
        "artifact_binding": binding,
        "development_source_ref": {
            "schema_version": 1,
            "source_path": source_path,
            "source_sha256": snapshot["source_sha256"],
            "trading_mode": command["mode"],
            "promotable": False,
        },
        "strategy_release_material": None,
    }


def strategy_material(subject: str, envelope: bytes, material: dict[str, Any]) -> dict[str, Any]:
    """Bind the reviewed release to the exact command. No signing happens here."""
    event, document = event_of(envelope)
    command = document["payload"]
    spec = command["deployment_spec"]
    source = spec["artifact_source"]["snapshot"]
    identity = {
        key: command[key]
        for key in (
            "deployment_instance_id",
            "deployment_spec_id",
            "deployment_spec_digest",
            "generation",
        )
    }
    config = sha256(canonical(spec["execution_config"], ascii_only=False))
    release = material["artifact_binding"]
    binding = {
        "kind": "strategy_release",
        "binding": {
            "schema_version": 1,
            **identity,
            "effective_config_digest": config,
            "strategy_release_id": source["release_id"],
            "release_bom_digest": release["release_bom_digest"],
            "artifact_ref": release["artifact_ref"],
        },
    }
    return {
        "schema_version": 1,
        **identity,
        "tenant_id": command["tenant_id"],
        "runner_id": command["runner_id"],
        "trading_mode": command["mode"],
        "command_subject": subject,
        "command_event_sha256": sha256(event),
        "command_fingerprint": command_fingerprint(subject, event),
        "stored_command_fingerprint": digest(
            {
                "schema_version": 1,
                **identity,
                "artifact_source_digest": source["snapshot_digest"],
                "effective_config_digest": config,
                "desired_lifecycle_state": command["lifecycle_state"],
            }
        ),
        "artifact_binding_digest": sha256(canonical(binding, ascii_only=False)),
        "artifact_binding": binding,
        "development_source_ref": None,
        "strategy_release_material": material,
    }


# NATS authority ---------------------------------------------------------------------


def nkey_pair(prefix: int) -> tuple[Any, bytes, str]:
    seed = nkeys.encode_seed(os.urandom(32), prefix)
    pair = nkeys.from_seed(bytearray(seed))
    return pair, bytes(seed), pair.public_key.decode("ascii")


def nats_jwt(
    signer: Any,
    subject: str,
    claims: Mapping[str, Any],
    *,
    issued_at: datetime,
    expires_at: datetime | None = None,
) -> str:
    def compact(value: object) -> bytes:
        return json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()

    expiry = {} if expires_at is None else {"exp": int(expires_at.timestamp())}
    body = {
        "iat": int(issued_at.timestamp()),
        "iss": signer.public_key.decode("ascii"),
        "sub": subject,
    }
    fingerprint = hashlib.new("sha512_256", compact({**expiry, **body})).digest()
    payload = {
        **expiry,
        "jti": base64.b32encode(fingerprint).decode("ascii").rstrip("="),
        **body,
        "nats": claims,
    }
    header = b64url(compact({"typ": "JWT", "alg": "ed25519-nkey"}))
    signed = f"{header}.{b64url(compact(payload))}"
    return f"{signed}.{b64url(signer.sign(signed.encode('ascii')))}"


def transport_domain(mode: str) -> str:
    return "live" if mode == "live" else "sim"


def control_stream(mode: str) -> str:
    return f"CRUCIBLE_RUNNER_CONTROL_{transport_domain(mode).upper()}_V1"


def durable_name(tenant: str, runner: str, mode: str) -> str:
    return f"custos-control-v1-{tenant}-{runner}-{mode}"


def delivery_subject(tenant: str, runner: str, mode: str) -> str:
    return f"custos.runner.control.v1.delivery.{tenant}.{runner}.{mode}"


def control_subjects(tenant: str, runner: str, mode: str) -> list[str]:
    return [f"crucible.runner.{kind}.v1.{tenant}.{runner}.{mode}" for kind in ("command", "policy")]


def permission_profile(tenant: str, runner: str, mode: str) -> dict[str, Any]:
    stream, durable = control_stream(mode), durable_name(tenant, runner, mode)
    return {
        "schema_version": 1,
        "profile": TRANSPORT_PROFILE,
        "tenant_id": tenant,
        "runner_id": runner,
        "trading_mode": mode,
        "transport_domain": transport_domain(mode),
        "publish_allow": [
            f"crucible.runner.fact.v1.{tenant}.{runner}.{mode}",
            f"crucible.runner.strategy-signal.v1.{tenant}.{runner}.{mode}",
            f"$JS.ACK.{stream}.{durable}.>",
            f"$JS.API.CONSUMER.INFO.{stream}.{durable}",
        ],
        "subscribe_allow": [delivery_subject(tenant, runner, mode), "_INBOX.>"],
        "publish_deny": [
            "$JS.API.STREAM.>",
            "$JS.API.CONSUMER.CREATE.>",
            "$JS.API.CONSUMER.DURABLE.CREATE.>",
            "$JS.API.CONSUMER.DELETE.>",
            "$SYS.>",
        ],
        "subscribe_deny": ["$SYS.>"],
    }


def durable_config(tenant: str, runner: str, mode: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "transport_domain": transport_domain(mode),
        "stream_name": control_stream(mode),
        "durable_name": durable_name(tenant, runner, mode),
        "delivery_subject": delivery_subject(tenant, runner, mode),
        "filter_subjects": control_subjects(tenant, runner, mode),
        "deliver_policy": "all",
        "ack_policy": "explicit",
        "replay_policy": "instant",
        "max_ack_pending": 1,
        "consumer_mode": "push_existing_only",
    }


def transport_authority(
    account: Any,
    *,
    tenant: str,
    runner: str,
    mode: str,
    generation: int,
    user_key: str,
    operation_id: str,
    issued_at: datetime,
    expires_at: datetime,
) -> dict[str, Any]:
    permission = permission_profile(tenant, runner, mode)
    durable = durable_config(tenant, runner, mode)
    token = nats_jwt(
        account,
        user_key,
        {
            "pub": {"allow": permission["publish_allow"], "deny": permission["publish_deny"]},
            "sub": {"allow": permission["subscribe_allow"], "deny": permission["subscribe_deny"]},
            "subs": -1,
            "data": -1,
            "payload": -1,
            "type": "user",
            "version": 2,
        },
        issued_at=issued_at,
        expires_at=expires_at,
    )
    document: dict[str, Any] = {
        "schema_version": 1,
        "authority_coordinate": TRANSPORT_PROFILE,
        "authority_id": str(uuid4()),
        "tenant_id": tenant,
        "runner_id": runner,
        "trading_mode": mode,
        "transport_domain": transport_domain(mode),
        "credential_generation": generation,
        "user_public_key": user_key,
        "user_jwt": token,
        "user_jwt_sha256": sha256(token.encode()),
        "issuer_public_key": account.public_key.decode("ascii"),
        "signing_key_id": "acceptance-account",
        "claims_sha256": sha256(token.split(".")[1].encode()),
        "permission_profile": permission,
        "permission_profile_sha256": digest(permission),
        "durable_config": durable,
        "durable_config_sha256": digest(durable),
        "issued_at": timestamp(issued_at),
        "not_before": timestamp(issued_at),
        "expires_at": timestamp(expires_at),
        "status": "active",
        "operation_id": operation_id,
    }
    return {**document, "authority_digest": digest(document)}


def fact_batch(payload: bytes, public_key: bytes) -> dict[str, Any]:
    """Check a published fact batch against the Runner's enrolled key and return it."""
    batch = json.loads(payload)
    if canonical(batch) != payload:
        raise ValueError("fact batch is not canonical")
    header = {k: v for k, v in batch.items() if k not in {"facts", "signature"}}
    if digest(batch["facts"]) != batch["payload_digest"]:
        raise ValueError("fact batch payload digest differs")
    if batch["key_id"] != key_id(public_key):
        raise ValueError("fact batch is signed by another key")
    if not verify(public_key, FACT_DOMAIN + canonical(header), b64url_decode(batch["signature"])):
        raise ValueError("fact batch signature does not verify")
    return batch
