"""Publish a RunnerFact capability revision using the enrolled machine identity."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from importlib.metadata import version
from pathlib import Path
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from custos.core.machine_credential_vault import (
    MachineCredentialError,
    MachineCredentialHttpClient,
    MachineCredentialVault,
)
from custos.core.runner_fact import (
    RunnerCapabilityReceipt,
    RunnerFactError,
    RunnerFactIdentity,
    capability_binding_evidence_digest,
    capability_scope_binding_values,
    normalize_capability_scope_bindings,
    runner_fact_capability_shape,
)
from custos.core.runner_toml import RunnerToml, require_attested
from custos.core.runtime_identity import OCI_IMAGE, declare_runtime, observe_runtime_identity
from custos.core.utc_time import normalize_utc_timestamp

_PUBLICATION_PATH = "/api/v1/runner/capability-publications"


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "publish-capability",
        help="Publish the next Runner capability revision with the enrolled machine key.",
    )
    parser.add_argument(
        "--trading-mode",
        choices=("testnet", "live"),
        help="Check the live machine authority before the first publication.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--manifest", type=Path)
    source.add_argument(
        "--initial-onboarding",
        nargs=3,
        metavar=("TENANT", "RUNNER", "REVISION"),
        help="Publish the first unbound image capability once or read back its exact receipt.",
    )
    parser.add_argument(
        "--existing-only",
        action="store_true",
        help="Require a matching initial receipt without contacting the service.",
    )
    parser.add_argument("--runner-toml", type=Path, default=Path.home() / ".arx" / "runner.toml")
    parser.add_argument(
        "--authority-path",
        type=Path,
        default=Path.home() / ".arx" / "runner-capability.json",
    )
    parser.add_argument("--idempotency-key", type=_non_nil_uuid, default=None)
    parser.add_argument("--capability-version-id", type=_non_nil_uuid, default=None)
    parser.add_argument("--capability-version", type=_positive_int, default=None)
    parser.set_defaults(handler=run)


def run(args: argparse.Namespace) -> int:
    initial = getattr(args, "initial_onboarding", None)
    # Serialize the local receipt check and installation across one-off containers.
    import fcntl

    try:
        args.runner_toml = args.runner_toml.expanduser()
        args.authority_path = args.authority_path.expanduser()
        root = args.authority_path.resolve().parent
        if initial is None:
            if getattr(args, "trading_mode", None) is not None:
                raise ValueError("only initial onboarding takes a trading mode")
            if getattr(args, "existing_only", False):
                raise ValueError("existing-only is limited to initial publication")
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif (
            args.runner_toml.resolve() != root / "runner.toml"
            or args.authority_path.resolve() != root / "runner-capability.json"
            or args.authority_path.is_symlink()
            or args.manifest is not None
            or args.capability_version is not None
            or args.capability_version_id is not None
            or args.idempotency_key is not None
        ):
            raise ValueError("unexpected initial publication input")
        descriptor = os.open(root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if initial is None and (
                os.path.lexists(pending_path(args.authority_path))
                or os.path.lexists(draft_path(args.authority_path))
            ):
                raise ValueError("a live scope still awaits validation")
            return _publish(args, initial=initial)
        finally:
            os.close(descriptor)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        print("Runner capability publication unavailable.", file=sys.stderr)
        return 1


def _initial_manifest() -> dict[str, object]:
    projectors, contracts = runner_fact_capability_shape(opening_release=True)
    return {
        "schema_version": 1,
        "agent_version": version("custos-runner"),
        "contract": "custos.runner_fact.capability.v1",
        "closed_fact_union": True,
        "unknown_fact_kind": "terminal_unsupported_contract",
        "fact_kind_projectors": projectors,
        "runner_fact_contracts": contracts,
    }


def _is_key_start(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        normalize_utc_timestamp(value)
    except (ValueError, OverflowError):
        return False
    return True


def _initial_result(path: Path, expected: dict[str, object], tenant: str, state: str) -> int:
    if not path.is_file() or path.is_symlink():
        raise ValueError("initial receipt must be a regular file")
    receipt = RunnerCapabilityReceipt.load(path)
    document = json.loads(path.read_bytes())
    if (
        receipt.tenant_id != tenant
        or not _is_lower_sha256(document.get("key_authority_digest"))
        or not _is_lower_sha256(document.get("proof_digest"))
        or not isinstance(document.get("valid_from"), str)
        or receipt.scope_bindings
        or any(document.get(field) != value for field, value in expected.items())
        or document.get("restart_required") is not True
    ):
        raise ValueError("initial receipt differs from this runner or image")
    print(
        json.dumps(
            {
                "state": state,
                "tenant_id": tenant,
                "runner_id": str(receipt.runner_id),
                "capability_version": receipt.capability_version,
                "capability_version_id": str(receipt.capability_version_id),
                "manifest_digest": receipt.manifest_digest,
                "restart_required": True,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


def _publish(args: argparse.Namespace, *, initial: list[str] | None) -> int:
    try:
        observed_runtime = observe_runtime_identity(os.environ)
        runner = require_attested(
            RunnerToml.read(args.runner_toml), action="publish a capability receipt"
        )
        if initial is not None and (
            Path(runner.machine_vault_path).expanduser().resolve()
            != args.runner_toml.parent.resolve() / "vault/runner-machine.enc"
        ):
            raise ValueError("unexpected machine vault path")
        credential = MachineCredentialVault(Path(runner.machine_vault_path)).load()
        credential.assert_binding(runner)
        if initial is None:
            document = json.loads(args.manifest.read_text(encoding="utf-8"))
            capability_version = _next_capability_version(
                args.authority_path, args.capability_version
            )
            capability_id = args.capability_version_id
            idempotency = args.idempotency_key
        else:
            tenant, runner_id, revision = initial
            if (
                tenant != runner.tenant_id
                or runner_id != runner.runner_id
                or observed_runtime["distribution"] != OCI_IMAGE
                or observed_runtime["source_revision"] != revision
            ):
                raise ValueError("initial publication identity differs")
            document = _initial_manifest()
            capability_version = 1
            # A lost response or a failed local write must repeat the same operation.
            # A changed body then conflicts at the owner instead of advancing the head.
            coordinate = f"custos.runner-capability.v1/{tenant}/{runner_id}/1"
            capability_id = uuid5(NAMESPACE_URL, coordinate + "/version")
            idempotency = uuid5(NAMESPACE_URL, coordinate + "/publication")
        if not isinstance(document, dict):
            raise ValueError("manifest root must be an object")
        document = declare_runtime(document, observed_runtime)
        scope_bindings = normalize_capability_scope_bindings(document)
        identity = RunnerFactIdentity.from_private_bytes(
            credential.private_key_bytes, credential.machine_key_id
        )
        request_body = identity.publication_request(
            tenant_id=runner.tenant_id,
            runner_id=UUID(runner.runner_id),
            capability_manifest=document,
            capability_version=capability_version,
            capability_version_id=capability_id,
            idempotency_key=idempotency,
        )
    except (OSError, ValueError, TypeError, RunnerFactError, MachineCredentialError) as exc:
        if initial is not None:
            raise
        print(f"Runner capability publication failed: {exc}", file=sys.stderr)
        return 1

    expected = {
        "runner_id": runner.runner_id,
        "capability_version_id": str(request_body.capability_version_id),
        "capability_version": request_body.capability_version,
        "manifest_digest": request_body.manifest_digest,
        "key_id": identity.key_id,
        "key_version": 1,
        "public_key_digest": hashlib.sha256(
            base64.b64decode(request_body.body["public_key_base64"], validate=True)
        ).hexdigest(),
    }
    if initial is not None:
        expected["proof_digest"] = hashlib.sha256(
            base64.b64decode(request_body.body["proof_signature_base64"], validate=True)
        ).hexdigest()
        if os.path.lexists(args.authority_path):
            return _initial_result(args.authority_path, expected, runner.tenant_id, "existing")
        if args.existing_only:
            raise ValueError("initial receipt is missing")
    try:
        client = MachineCredentialHttpClient(runner.backend_url, credential)
        if getattr(args, "trading_mode", None) == "live":
            client.verify_active(require_live=True)
        else:
            client.verify_active()
        response = client.post(
            _PUBLICATION_PATH, request_body.body, correlation_id=request_body.idempotency_key
        )
    except (OSError, ValueError, TypeError, RunnerFactError, MachineCredentialError) as exc:
        if initial is not None:
            raise
        print(f"Runner capability publication failed: {exc}", file=sys.stderr)
        return 1
    if not isinstance(response, dict) or any(
        response.get(field) != value for field, value in expected.items()
    ):
        print("Runner capability response does not match signed authority", file=sys.stderr)
        return 1
    if initial is not None and (
        response.get("restart_required") is not True
        or response.get("binding_status") != "validated"
        or type(response["capability_version"]) is not int
        or type(response["key_version"]) is not int
    ):
        raise ValueError("incomplete initial publication response")
    binding_status = response.get("binding_status")
    binding_evidence_digest = response.get("binding_evidence_digest")
    if (
        not _is_key_start(response.get("valid_from"))
        or not _is_lower_sha256(response.get("key_authority_digest"))
        or not _is_lower_sha256(response.get("proof_digest"))
        or binding_status not in {"validated", "pending_projection"}
        or (binding_status == "validated") != _is_lower_sha256(binding_evidence_digest)
        or type(response.get("restart_required")) is not bool
    ):
        print("Runner capability response authority is invalid", file=sys.stderr)
        return 1
    if (
        binding_status == "validated"
        and binding_evidence_digest
        != capability_binding_evidence_digest(runner.tenant_id, runner.runner_id, scope_bindings)
    ):
        print("Runner capability binding evidence does not match the manifest", file=sys.stderr)
        return 1
    receipt = {
        "schema_version": 1,
        "tenant_id": runner.tenant_id,
        **expected,
        "capability_manifest": document,
        "scope_bindings": capability_scope_binding_values(scope_bindings),
        "algorithm": "ed25519",
        "valid_from": response.get("valid_from"),
        "key_authority_digest": response.get("key_authority_digest"),
        "proof_digest": response.get("proof_digest"),
        "binding_status": binding_status,
        "binding_evidence_digest": binding_evidence_digest,
        "restart_required": response["restart_required"],
    }
    try:
        if (
            binding_status == "pending_projection"
            and scope_bindings
            and all(b.trading_mode == "live" for b in scope_bindings)
        ):
            if (
                observed_runtime["distribution"] != OCI_IMAGE
                or response["proof_digest"]
                != hashlib.sha256(
                    base64.b64decode(request_body.body["proof_signature_base64"], validate=True)
                ).hexdigest()
                or binding_evidence_digest is not None
                or not response["restart_required"]
            ):
                raise ValueError("invalid pending LIVE publication")
            # Keep the previous authority for offline cancellation during restart.
            _write_receipt(
                pending_path(args.authority_path),
                {**receipt, "publication_id": str(request_body.idempotency_key)},
            )
        else:
            _write_receipt(args.authority_path, receipt)
    except OSError as exc:
        if initial is not None:
            raise
        print(f"Cannot persist Runner capability receipt: {exc}", file=sys.stderr)
        return 1
    if initial is not None:
        return _initial_result(args.authority_path, expected, runner.tenant_id, "published")
    print(
        "Runner capability published: "
        f"capability_version_id={expected['capability_version_id']} "
        f"capability_version={expected['capability_version']} "
        f"key_id={identity.key_id} restart_required={receipt['restart_required']}"
    )
    return 0


def draft_path(path: Path) -> Path:
    return path.with_name(path.name + ".preparing-live")


def pending_path(path: Path) -> Path:
    return path.with_name(path.name + ".pending-live")


def confirm_pending_live(
    path: Path,
    tenant: str,
    runner_id: UUID,
    client: MachineCredentialHttpClient,
    identity: RunnerFactIdentity,
) -> RunnerCapabilityReceipt:
    """Called only after local probe recovery and live credential verification."""
    import fcntl

    descriptor = os.open(path.resolve().parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _confirm_locked(path, tenant, runner_id, client, identity)
    finally:
        os.close(descriptor)


def _confirm_locked(
    path: Path,
    tenant: str,
    runner_id: UUID,
    client: MachineCredentialHttpClient,
    identity: RunnerFactIdentity,
) -> RunnerCapabilityReceipt:
    pending = pending_path(path)
    if path.is_symlink() or pending.is_symlink():
        raise RunnerFactError("invalid live capability path")
    original = pending.read_bytes()
    document = json.loads(original)
    if not isinstance(document, dict) or document.get("binding_status") != "pending_projection":
        raise RunnerFactError("invalid pending capability")
    manifest = document["capability_manifest"]
    bindings = normalize_capability_scope_bindings(manifest)
    observed = observe_runtime_identity(os.environ)
    version = UUID(document["capability_version_id"])
    if (
        not bindings
        or any(b.trading_mode != "live" for b in bindings)
        or document["tenant_id"] != tenant
        or document["runner_id"] != str(runner_id)
        or document["key_id"] != identity.key_id
        or document["public_key_digest"] != hashlib.sha256(identity.public_key_bytes).hexdigest()
        or document["scope_bindings"] != capability_scope_binding_values(bindings)
        or document.get("binding_evidence_digest") is not None
        or observed["distribution"] != OCI_IMAGE
        or manifest["runtime"] != observed
    ):
        raise RunnerFactError("pending deployment does not match this live node")

    def signed(operation: UUID):
        return identity.publication_request(
            tenant_id=tenant,
            runner_id=runner_id,
            capability_manifest=manifest,
            capability_version=document["capability_version"],
            capability_version_id=version,
            idempotency_key=operation,
        )

    def proof(body) -> str:
        return hashlib.sha256(
            base64.b64decode(body["proof_signature_base64"], validate=True)
        ).hexdigest()

    first = signed(UUID(document["publication_id"]))
    if (
        first.manifest_digest != document["manifest_digest"]
        or proof(first.body) != document["proof_digest"]
    ):
        raise RunnerFactError("pending publication differs from the signed request")
    request = signed(uuid5(version, "crucible.runner_capability.confirm_live.v1"))
    # A retry signs a fresh machine envelope around the same inner operation.
    response = client.post(
        "/api/v1/runner/capability-confirmations", request.body, correlation_id=uuid4()
    )
    if (
        any(
            response.get(k) != document[k]
            for k in (
                "runner_id",
                "capability_version_id",
                "capability_version",
                "manifest_digest",
                "key_id",
                "key_version",
                "public_key_digest",
                "valid_from",
                "key_authority_digest",
            )
        )
        or type(response.get("capability_version")) is not int
        or type(response.get("key_version")) is not int
        or response.get("binding_status") != "validated"
        or response.get("restart_required") is not True
        or response.get("proof_digest") != proof(request.body)
        or response.get("binding_evidence_digest")
        != capability_binding_evidence_digest(tenant, str(runner_id), bindings)
    ):
        raise RunnerFactError("live deployment binding confirmation mismatch")
    confirmed = {
        **document,
        "binding_status": "validated",
        "binding_evidence_digest": response["binding_evidence_digest"],
        "proof_digest": response["proof_digest"],
    }
    confirmed.pop("publication_id")
    result = RunnerCapabilityReceipt.from_document(confirmed)
    if pending.read_bytes() != original:
        raise RunnerFactError("live deployment changed during confirmation")
    if path.exists():
        previous = RunnerCapabilityReceipt.load(path)
        if (
            previous.tenant_id != tenant
            or previous.runner_id != runner_id
            or previous.capability_version > result.capability_version
            or (previous.capability_version == result.capability_version and previous != result)
        ):
            raise RunnerFactError("live confirmation would replace another authority")
    _write_receipt(path, confirmed)
    pending.unlink(missing_ok=True)
    return result


def _write_receipt(path: Path, receipt: dict[str, object]) -> None:
    path = path.expanduser()
    if path.is_symlink():
        raise OSError("invalid capability path")
    path = path.resolve()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.parent / f".{path.name}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode())
            handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _next_capability_version(path: Path, requested: int | None) -> int:
    if requested is not None:
        return requested
    authority_path = path.expanduser().resolve()
    if not authority_path.exists():
        return 1
    document = json.loads(authority_path.read_text(encoding="utf-8"))
    current = document.get("capability_version") if isinstance(document, dict) else None
    if type(current) is not int or current < 1:
        raise ValueError("existing Runner capability receipt has no valid revision")
    return current + 1


def _is_lower_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _non_nil_uuid(value: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be a UUID") from exc
    if parsed.int == 0:
        raise argparse.ArgumentTypeError("UUID must not be nil")
    return parsed


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("value must be an integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be positive")
    return parsed
