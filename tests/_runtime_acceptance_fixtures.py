"""A throwaway fixture set for developing the acceptance harness.

It is signed with a key made for one test run and carries the `local_test` profile,
so it can show that the harness works and can never support a receipt.
"""

from __future__ import annotations

import csv
import io
import json
import stat
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from acceptance.runtime import fixtures, wire

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "docs/authority/runner-deployment-command-golden-v1.json"
POLICY = ROOT / "docs/authority/vendor/crucible-runner-safety-policy-golden-v1.json"
KEY_ID = "local-harness-test"
TENANT = "acme"
RUNNER_A = "10000000-0000-4000-8000-000000000001"
RUNNER_B = "10000000-0000-4000-8000-0000000000b2"
INSTANCE_A = "2a000000-0000-4000-8000-00000000000a"
INSTANCE_B = "2b000000-0000-4000-8000-00000000000b"
PRODUCER = "example/acceptance-fixtures"
SIGNATURE_DOMAIN = b"CRUCIBLE-DOMAIN-EVENT-V1\0"
GROUP = "alephain.strategy_runtime.v1"
ENTRY_POINT = "acceptance_strategy.runtime:RuntimeAdapter"
MODULE = b'''"""A strategy that trades nothing, for acceptance runs."""

from types import SimpleNamespace


class RuntimeAdapter:
    def build_config(self, effective_config, execution_context):
        del execution_context
        return dict(effective_config)

    def build_strategy(self, config):
        del config
        # The scope the engine compares with the signed deployment.
        trading = SimpleNamespace(connector="binance_perpetual", leverage=1)
        return SimpleNamespace(
            config=SimpleNamespace(
                trading=trading, external_order_instrument_ids=("BTCUSDT-PERP.BINANCE",)
            )
        )
'''


def _text(value: object) -> bytes:
    return wire.canonical(value, ascii_only=False)


def _wheel() -> bytes:
    info = "acceptance_strategy-1.0.0.dist-info"
    files = {
        "acceptance_strategy/__init__.py": b"",
        "acceptance_strategy/runtime.py": MODULE,
        f"{info}/entry_points.txt": f"[{GROUP}]\nacceptance = {ENTRY_POINT}\n".encode(),
        f"{info}/WHEEL": b"Wheel-Version: 1.0\nGenerator: acceptance\n"
        b"Root-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/METADATA": b"Metadata-Version: 2.3\nName: acceptance-strategy\nVersion: 1.0.0\n",
    }
    record = io.StringIO(newline="")
    rows = csv.writer(record, lineterminator="\n")
    for name, content in files.items():
        hashed = wire.b64url(bytes.fromhex(wire.sha256(content)))
        rows.writerow([name, f"sha256={hashed}", len(content)])
    rows.writerow([f"{info}/RECORD", "", ""])
    files[f"{info}/RECORD"] = record.getvalue().encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            member = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(member, content)
    return buffer.getvalue()


def development_artifact(mode: str = "sandbox") -> tuple[dict[str, bytes], str, str]:
    """The files of a content-addressed development artifact and its two digests."""
    wheel, version = _wheel(), "0.1.0"
    manifest = _text(
        {
            "base_contracts_version": version,
            "engine": "nautilus",
            "engine_toolkit_version": version,
            "entry_point": ENTRY_POINT,
            "entry_point_group": GROUP,
            "schema_version": 1,
        }
    )
    names = {
        "strategy_wheel": ("layers/acceptance_strategy-1.0.0-py3-none-any.whl", wheel),
        "strategy_manifest": ("layers/strategy-manifest-v1.json", manifest),
    }
    shared = {
        "producer_repository": PRODUCER,
        "strategy_coordinate": "test://strategy/acceptance@1.0.0",
        "strategy_source_tree_sha256": wire.sha256(MODULE),
        "toolkit_source_sha256": wire.sha256(b"toolkit"),
        "toolkit_version": version,
    }
    build = _text(
        {
            **shared,
            "artifacts": {
                role: {"path": path, "sha256": wire.sha256(data), "size_bytes": len(data)}
                for role, (path, data) in names.items()
            },
            "entry_point_group": GROUP,
            "entry_point_name": ENTRY_POINT,
            "schema_version": "alephain.strategy-development-build-manifest.v1",
            "toolkit_source_digest_profile": "sha256-canonical-custos-toolkit-source-v1",
        }
    )
    files = {"development-build-manifest-v1.json": build, **dict(names.values())}
    framed = b"CUSTOS-DEVELOPMENT-SOURCE-DIRECTORY-V1\0" + b"".join(
        len(part).to_bytes(8, "big") + part
        for path, content in sorted(files.items())
        for part in (path.encode(), content)
    )
    source = wire.sha256(framed)
    receipt = _text(
        {
            **shared,
            "build_manifest_sha256": wire.sha256(build),
            "external_publication_completed": False,
            "promotable": False,
            "publication_kind": "content-addressed-directory-v1",
            "schema_version": "alephain.strategy-artifact-development-publication-receipt.v1",
            "source_digest_profile": "sha256-canonical-directory-v1",
            "source_sha256": source,
            "trading_mode": mode,
        }
    )
    receipt_digest = wire.sha256(receipt)
    tree = {f"sha256/{source}/{path}": content for path, content in files.items()}
    return (
        {**tree, f"receipts/sha256/{receipt_digest}.json": receipt},
        source,
        receipt_digest,
    )


def _sorted(value: Any) -> Any:
    if isinstance(value, dict):
        return {name: _sorted(value[name]) for name in sorted(value)}
    return [_sorted(item) for item in value] if isinstance(value, list) else value


def encode(document: dict[str, Any]) -> bytes:
    """An event as its owner writes it: fixed order outside, sorted at every level inside."""
    ordered = {**document, "payload": _sorted(document["payload"])}
    return json.dumps(ordered, separators=(",", ":"), ensure_ascii=False).encode()


def sign(key: Ed25519PrivateKey, subject: str, document: dict[str, Any], key_id: str) -> bytes:
    event = encode(document)
    return json.dumps(
        {
            "schema_version": 1,
            "signature_profile": "crucible-domain-event-v1-exact-bytes",
            "event_encoding": "application/json;base64url",
            "event_bytes": wire.b64url(event),
            "signature_key_id": key_id,
            "signature": wire.b64url(key.sign(wire.framed(SIGNATURE_DOMAIN, subject, event))),
        }
    ).encode()


def _command_events(source: str, receipt: str) -> dict[str, tuple[str, dict[str, Any]]]:
    golden = json.loads(GOLDEN.read_bytes())["cases"]
    by_name = {case["name"]: case["event_document"] for case in golden}
    template = by_name["deployment_spec_ready_for_runner_development_source"]
    change = by_name["deployment_instance_desired_state_changed"]

    def command(
        runner: str,
        instance: str,
        edit: Callable[[dict[str, Any]], None] = lambda event: None,
        spec_edit: Callable[[dict[str, Any]], None] = lambda spec: None,
    ) -> tuple[str, dict[str, Any]]:
        event = json.loads(json.dumps(template))
        payload = event["payload"]
        spec = payload["deployment_spec"]
        snapshot = spec["artifact_source"]["snapshot"]
        snapshot.update(source_sha256=source, publication_receipt_digest=receipt)
        snapshot["snapshot_digest"] = wire.sha256(
            _text(
                {
                    "schema_version": 1,
                    "definition_id": snapshot["definition_id"],
                    "source_sha256": source,
                    "publication_receipt_digest": receipt,
                    "promotable": False,
                }
            )
        )
        spec["target_runner_id"] = payload["runner_id"] = runner
        payload["deployment_instance_id"] = event["aggregate_id"] = instance
        event["event_type"] = f"DeploymentSpecReadyForRunner.{runner}.{instance}"
        spec_edit(spec)
        payload["deployment_spec_digest"] = wire.sha256(_text(spec))
        edit(event)
        return f"crucible.runner.command.v1.{TENANT}.{runner}.sandbox", event

    def next_generation(state: str) -> Callable[[dict[str, Any]], None]:
        def edit(event: dict[str, Any]) -> None:
            runner, instance = event["payload"]["runner_id"], event["aggregate_id"]
            event["event_type"] = change["event_type"].split(".")[0] + f".{runner}.{instance}"
            event["aggregate_version"] = event["payload"]["generation"] = 2
            event["payload"]["lifecycle_state"] = state

        return edit

    def other_bytes(event: dict[str, Any]) -> None:
        event["correlation_id"] = "harness-conflicting-correlation"

    def other_version(event: dict[str, Any]) -> None:
        event["aggregate_version"] = 9

    # Names a release that does not exist, so it can never reach the admission gate.
    live = json.loads(json.dumps(by_name["deployment_spec_ready_for_runner"]))
    spec = live["payload"]["deployment_spec"]
    spec.update(
        trading_mode="live",
        promotion_id="51000000-0000-4000-8000-000000000051",
        promotion_evidence_digest="5" * 64,
    )
    live["payload"].update(mode="live", deployment_spec_digest=wire.sha256(_text(spec)))
    live["event_plane"]["trading_mode"] = "live"

    return {
        "start-live": (f"crucible.runner.command.v1.{TENANT}.{RUNNER_A}.live", live),
        "start": command(RUNNER_A, INSTANCE_A),
        "start-conflict": command(RUNNER_A, INSTANCE_A, other_bytes),
        "pause": command(RUNNER_A, INSTANCE_A, next_generation("paused")),
        "start-other-runner": command(RUNNER_B, INSTANCE_B),
        "mode": command(
            RUNNER_A, INSTANCE_A, spec_edit=lambda spec: spec.update(trading_mode="testnet")
        ),
        "generation": command(RUNNER_A, INSTANCE_A, other_version),
        "digest": command(
            RUNNER_A,
            INSTANCE_A,
            spec_edit=lambda spec: spec["artifact_source"]["snapshot"].update(
                snapshot_digest="0" * 64
            ),
        ),
    }


def _policy_event(
    runner: str,
    *,
    mode: str = "sandbox",
    revision: int = 1,
    expired: bool = False,
    previous: dict | None = None,
) -> tuple[str, dict[str, Any]]:
    policy = json.loads(json.loads(POLICY.read_bytes())["canonical_json"])
    now = datetime.now(UTC).replace(microsecond=0)
    expiry = now - timedelta(days=1) if expired else now + timedelta(days=30)
    policy.update(
        policy_id=f"99999999-9999-4999-8999-{revision:012d}",
        runner_id=runner,
        trading_mode=mode,
        revision=revision,
        effective_at=wire.timestamp(now - timedelta(days=20)),
        expires_at=wire.timestamp(expiry),
        previous=previous,
    )
    del policy["policy_digest"]
    policy["policy_digest"] = wire.sha256(_text(policy))
    subject = f"crucible.runner.policy.v1.{TENANT}.{runner}.{mode}"
    return subject, {
        "schema_version": 1,
        "event_id": "77777777-7777-4777-8777-777777777777",
        "tenant_id": TENANT,
        "event_plane": {"kind": "mode", "trading_mode": mode},
        "bounded_context": "risk",
        "aggregate_type": "runner_safety_policy",
        "aggregate_id": policy["policy_id"],
        "aggregate_version": revision,
        "event_type": "RunnerSafetyPolicyPublished",
        "payload": {
            "exact_subject": subject,
            "policy": policy,
            "policy_digest": policy["policy_digest"],
            "policy_id": policy["policy_id"],
            "revision": revision,
        },
        "correlation_id": "88888888-8888-4888-8888-888888888888",
        "actor_assertion_jti": "66666666-6666-4666-8666-666666666666",
        "occurred_at": policy["effective_at"],
    }


REFUSALS = {
    "issuer": ("issuer", "invalid_signature", "signed command key id is not trusted"),
    "changed-byte": ("integrity", "invalid_signature", "signature verification failed"),
    "mode": ("mode", "invalid_schema", "deployment_spec.trading_mode differs"),
    "generation": (
        "generation",
        "invalid_schema",
        "event authority differs from command authority",
    ),
    "digest": ("artifact", "invalid_schema", "development artifact snapshot digest differs"),
    "expired-policy": ("expiry", None, "verified runner policy is expired"),
    "start-conflict": ("conflict", "same_generation_different_exact_bytes", "conflict"),
}


def contracts() -> dict[str, Any]:
    """This checkout's own contract bytes, stated the way the owner states them."""
    index = json.loads((ROOT / fixtures.CONTRACT_INDEX).read_bytes())["contracts"]
    pins = json.loads((ROOT / fixtures.CONTRACT_PINS).read_bytes())["contracts"]
    return {
        name: {
            "revision": rows[name]["revision"],
            "inputs": {asset[path]: f"sha256:{asset['sha256']}" for asset in rows[name]["assets"]},
        }
        for name, rows, path in (
            ("alephain.custos.runner_fact_batch.v1", index, "path"),
            ("alephain.crucible.runner_deployment_command.v1", pins, "producer_path"),
            ("alephain.crucible.runner_safety_policy.v1", pins, "producer_path"),
        )
    }


def build(layout: Path, *, profile: str = fixtures.LOCAL) -> str:
    """Write an OCI layout like the owner's and return its manifest digest."""
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    artifact, source, receipt = development_artifact()
    events = _command_events(source, receipt)
    first = _policy_event(RUNNER_A)
    ref = {
        name: first[1]["payload"]["policy"][name]
        for name in ("policy_id", "revision", "policy_digest")
    }
    events["policy"] = first
    events["policy-live"] = _policy_event(RUNNER_A, mode="live")
    events["policy-next"] = _policy_event(RUNNER_A, revision=2, previous=ref)
    events["expired-policy"] = _policy_event(RUNNER_A, expired=True)
    events["policy-other-runner"] = _policy_event(RUNNER_B)
    payloads = {
        f"{name}.json": (subject, sign(key, subject, event, KEY_ID))
        for name, (subject, event) in events.items()
    }
    subject, event = events["start"]
    payloads["issuer.json"] = (
        subject,
        sign(Ed25519PrivateKey.generate(), subject, event, "another-domain"),
    )
    envelope = json.loads(payloads["start.json"][1])
    raw = bytearray(wire.b64url_decode(envelope["event_bytes"]))
    place = raw.index(event["correlation_id"].encode())
    raw[place] ^= 1
    envelope["event_bytes"] = wire.b64url(bytes(raw))
    payloads["changed-byte.json"] = (subject, json.dumps(envelope).encode())

    cases = []
    for name, (where, _) in sorted(payloads.items()):
        case: dict[str, Any] = {
            "id": name[:-5],
            "file": name,
            "subject": where,
            "expect": "accept",
        }
        if case["id"] in REFUSALS:
            stage, code, message = REFUSALS[case["id"]]
            case["expect"] = stage
            case["refusal"] = {"message": message, **({"reason_code": code} if code else {})}
        cases.append(case)
    files = {name: content for name, (_, content) in payloads.items()}
    files.update({f"{fixtures.ARTIFACTS}{path}": data for path, data in artifact.items()})

    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)

    def store(kind: str, content: bytes) -> dict[str, Any]:
        (blobs / wire.sha256(content)).write_bytes(content)
        return {
            "mediaType": kind,
            "size": len(content),
            "digest": f"sha256:{wire.sha256(content)}",
        }

    layers = [store(fixtures.INPUT_TYPE, files[path]) for path in sorted(files)]
    now = datetime.now(UTC)
    config = {
        "schema_version": 1,
        "profile": profile,
        "source_revision": "0" * 40,
        "contracts": contracts(),
        "window": {
            "start": (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end": (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "test_public_keys": {KEY_ID: public.hex()},
        "strategy_refs": [],
        "files": [
            {**layer, "path": path} for layer, path in zip(layers, sorted(files), strict=True)
        ],
        "cases": cases,
    }
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": store(fixtures.CONFIG_TYPE, wire.canonical(config)),
        "layers": layers,
    }
    return str(store(manifest["mediaType"], wire.canonical(manifest))["digest"])
