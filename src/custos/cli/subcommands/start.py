"""Fail-closed ``arx-runner start`` composition."""

from __future__ import annotations

import argparse
import asyncio
import os
import stat
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

if TYPE_CHECKING:
    from custos.core.runtime_admission import Admission, AdmissionInputs
    from custos.engines.nautilus.external_source_runner_runtime import SourceRunnerOptions

from custos.core.machine_credential_vault import (
    MachineCredentialError,
    MachineCredentialVault,
)
from custos.core.machine_rotation import identity_lock, journal_for, rotate
from custos.core.nats_transport import RunnerNatsTransportError
from custos.core.runner_toml import (
    RunnerToml,
    UnattestedRunnerIdentity,
    require_attested,
)

DEFAULT_RUNNER_TOML = Path.home() / ".arx" / "runner.toml"
DEFAULT_VAULT_DIR = Path.home() / ".arx" / "vault"
DEFAULT_READY_FILE = Path.home() / ".arx" / "state" / "runner-ready.json"
DEFAULT_RUNNER_CAPABILITY = Path.home() / ".arx" / "runner-capability.json"
DEFAULT_RUNNER_FACT_OUTBOX = Path.home() / ".arx" / "state" / "runner-fact-outbox.db"
DEFAULT_CRUCIBLE_DOMAIN_PUBLIC_KEY = Path.home() / ".arx" / "crucible-domain-event.pub"
DEFAULT_NATS_TRANSPORT_VAULT_DIR = Path.home() / ".arx" / "vault" / "runner-nats-transport"
DEFAULT_NATS_CA = Path.home() / ".arx" / "certs" / "crucible-nats-ca.pem"
DEFAULT_DEVELOPMENT_ARTIFACT_ROOT = Path.home() / ".alephain" / "v1-team" / "strategy-artifacts"
DEFAULT_ARTIFACT_QUARANTINE_DIR = Path.home() / ".arx" / "state" / "artifact-quarantine"
DEFAULT_ARTIFACT_ACTIVATION_DIR = Path.home() / ".arx" / "state" / "artifact-activations"
DEFAULT_ARTIFACT_CACHE_DIR = Path.home() / ".arx" / "state" / "artifact-cache"


def _optional_path_from_environment(name: str) -> Path | None:
    value = os.environ.get(name, "").strip()
    return Path(value) if value else None


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser(
        "start", help="Start only after machine authority passes fail-closed verification."
    )
    parser.add_argument(
        "--runner-toml", dest="runner_toml_path", type=Path, default=DEFAULT_RUNNER_TOML
    )
    parser.add_argument(
        "--machine-vault",
        type=Path,
        default=None,
        help="Optional exact override; must equal runner.toml machine_vault_path.",
    )
    parser.add_argument(
        "--nats-transport-vault-dir",
        type=Path,
        default=DEFAULT_NATS_TRANSPORT_VAULT_DIR,
    )
    parser.add_argument(
        "--enabled-mode",
        action="append",
        choices=("sandbox", "testnet", "live"),
        default=None,
        help=(
            "Repeat for every exact mode session hosted by this supervisor. "
            "Required by the signed lane; the offline lane takes its mode from the spec."
        ),
    )
    parser.add_argument(
        "--development-local-nats-url",
        default=os.environ.get("CUSTOS_DEVELOPMENT_LOCAL_NATS_URL", ""),
        help=(
            "Explicit non-promotable sandbox-only loopback NATS endpoint; "
            "production transport vault, TLS and issuer pin remain mandatory otherwise."
        ),
    )
    parser.add_argument("--nats-sim-url", default=os.environ.get("CRUCIBLE_NATS_SIM_URL", ""))
    parser.add_argument("--nats-sim-ca", type=Path, default=DEFAULT_NATS_CA)
    parser.add_argument(
        "--nats-sim-server-name",
        default=os.environ.get("CRUCIBLE_NATS_SIM_SERVER_NAME", ""),
    )
    parser.add_argument(
        "--nats-sim-issuer-public-key",
        default=os.environ.get("CRUCIBLE_NATS_SIM_ISSUER_PUBLIC_KEY", ""),
    )
    parser.add_argument("--nats-live-url", default=os.environ.get("CRUCIBLE_NATS_LIVE_URL", ""))
    parser.add_argument("--nats-live-ca", type=Path, default=DEFAULT_NATS_CA)
    parser.add_argument(
        "--nats-live-server-name",
        default=os.environ.get("CRUCIBLE_NATS_LIVE_SERVER_NAME", ""),
    )
    parser.add_argument(
        "--nats-live-issuer-public-key",
        default=os.environ.get("CRUCIBLE_NATS_LIVE_ISSUER_PUBLIC_KEY", ""),
    )
    parser.add_argument("--vault-dir", type=Path, default=DEFAULT_VAULT_DIR)
    subscription = parser.add_mutually_exclusive_group()
    subscription.add_argument(
        "--account-review-only",
        action="store_true",
        help="Run only the offline account reader on an isolated live execution host.",
    )
    subscription.add_argument("--reconcile", action="store_true")
    subscription.add_argument(
        "--deployment-subscription",
        action="append",
        choices=("transport", "signed"),
        help=(
            "For a single-mode production state root: transport connects without consuming "
            "deployment commands; signed uses the same verified command path as --reconcile."
        ),
    )
    parser.add_argument(
        "--reconcile-strategy-id",
        default=None,
        help=(
            "Run the offline lane for this strategy instead of the signed one. "
            "Sandbox and testnet only; live is refused."
        ),
    )
    parser.add_argument(
        "--runner-label",
        default=None,
        help=(
            "Name this runner publishes offline status under. Defaults to runner_id, "
            "which is a UUID; a label lets an operator's probe subscribe without first "
            "reading generated state."
        ),
    )
    parser.add_argument("--nats-url", default="nats://localhost:4222")
    parser.add_argument(
        "--offline-state", type=Path, default=Path.home() / ".arx" / "state" / "offline-lane.db"
    )
    parser.add_argument(
        "--crucible-domain-public-key",
        type=Path,
        default=DEFAULT_CRUCIBLE_DOMAIN_PUBLIC_KEY,
    )
    parser.add_argument(
        "--crucible-domain-key-id",
        default=os.environ.get("CRUCIBLE_DOMAIN_EVENT_KEY_ID", ""),
    )
    parser.add_argument("--engine", choices=["nautilus", "sandbox-sim"], default="nautilus")
    parser.add_argument("--ready-file", type=Path, default=DEFAULT_READY_FILE)
    parser.add_argument("--runner-capability", type=Path, default=DEFAULT_RUNNER_CAPABILITY)
    parser.add_argument(
        "--native-runtime-bundle",
        type=Path,
        help="Measure a build-selected local native candidate bundle before host creation",
    )
    parser.add_argument("--runner-fact-outbox", type=Path, default=DEFAULT_RUNNER_FACT_OUTBOX)
    parser.add_argument(
        "--development-artifact-root",
        type=Path,
        default=Path(
            os.environ.get(
                "CUSTOS_DEVELOPMENT_ARTIFACT_ROOT",
                str(DEFAULT_DEVELOPMENT_ARTIFACT_ROOT),
            )
        ),
        help="Shared content-addressed artifact store for sandbox and testnet.",
    )
    parser.add_argument(
        "--development-producer-repository",
        action="append",
        default=[
            repository.strip()
            for repository in os.environ.get("CUSTOS_DEVELOPMENT_PRODUCER_REPOSITORIES", "").split(
                ","
            )
            if repository.strip()
        ],
        metavar="OWNER/REPOSITORY",
        help=(
            "A repository whose development sources this runner accepts; repeat for "
            "each. None is accepted by default."
        ),
    )
    parser.add_argument(
        "--artifact-quarantine-dir",
        type=Path,
        default=DEFAULT_ARTIFACT_QUARANTINE_DIR,
    )
    parser.add_argument(
        "--artifact-activation-dir",
        type=Path,
        default=DEFAULT_ARTIFACT_ACTIVATION_DIR,
    )
    parser.add_argument(
        "--artifact-cache-dir",
        type=Path,
        default=Path(os.environ.get("CUSTOS_ARTIFACT_CACHE_DIR", str(DEFAULT_ARTIFACT_CACHE_DIR))),
    )
    parser.add_argument(
        "--artifact-registry",
        default=os.environ.get("CUSTOS_ARTIFACT_REGISTRY", "ghcr.io"),
    )
    parser.add_argument(
        "--artifact-registry-username",
        default=os.environ.get("CUSTOS_ARTIFACT_REGISTRY_USERNAME", ""),
    )
    parser.add_argument(
        "--artifact-release-policy-envelope",
        type=Path,
        default=_optional_path_from_environment("CUSTOS_ARTIFACT_RELEASE_POLICY_ENVELOPE"),
    )
    parser.add_argument(
        "--artifact-release-policy-key-id",
        default=os.environ.get("CUSTOS_ARTIFACT_RELEASE_POLICY_KEY_ID", ""),
    )
    parser.add_argument(
        "--artifact-release-policy-public-key",
        type=Path,
        default=_optional_path_from_environment("CUSTOS_ARTIFACT_RELEASE_POLICY_PUBLIC_KEY"),
    )
    parser.add_argument(
        "--artifact-sigstore-trusted-root",
        type=Path,
        default=_optional_path_from_environment("CUSTOS_ARTIFACT_SIGSTORE_TRUSTED_ROOT"),
    )
    parser.add_argument("--runner-fact-snapshot-interval-secs", type=float, default=10.0)
    parser.add_argument("--runner-fact-period-secs", type=int, default=86_400)
    parser.add_argument("--runner-fact-period-retry-secs", type=float, default=30.0)
    parser.add_argument("--runtime-promotion-receipt", type=Path)
    parser.add_argument("--runtime-promotion-bundle", type=Path)
    parser.add_argument("--runtime-sigstore-trusted-root", type=Path)
    parser.add_argument("--runtime-image-digest")
    parser.add_argument("--runtime-source-revision")
    parser.add_argument(
        "--production-state-root",
        type=Path,
        default=None,
        help=(
            "Bind every mutable signed-lane authority and runtime state path below "
            "one persistent root. Offline development uses its separate composition."
        ),
    )
    parser.add_argument(
        "--external-source-instance-id",
        type=UUID,
        help="Select an active signed instance for optional sandbox/testnet source intake.",
    )
    parser.add_argument(
        "--external-source-authorization",
        type=Path,
        help="Owner-only local source subscription authorization JSON.",
    )
    parser.add_argument(
        "--external-source-nats-credentials",
        type=Path,
        help="Separate owner-only NATS JWT credential file bound by that authorization.",
    )
    parser.set_defaults(
        artifact_registry_token=os.environ.get("CUSTOS_ARTIFACT_REGISTRY_TOKEN", ""),
        handler=run,
    )


def _run_offline_lane(args: argparse.Namespace, metadata: Any, credential: Any) -> int:
    """Run the offline lane instead of the signed daemon.

    A separate composition, not a mode of the signed one: there is no control
    plane to verify against here, and stubbing that check to reuse the signed
    path would hollow out the check itself.
    """

    from custos.cli._daemon import _build_host
    from custos.core.readiness import ReadinessFile
    from custos.offline.daemon import run_offline_lane

    engine = _build_host(
        argparse.Namespace(
            engine=args.engine,
            tenant_id=metadata.tenant_id,
            runner_id=metadata.runner_id,
        )
    )
    readiness = ReadinessFile(
        args.ready_file,
        tenant_id=metadata.tenant_id,
        runner_id=metadata.runner_id,
        credential_id=str(credential.credential_id),
        credential_version=credential.credential_version,
        credential_valid_until=metadata.credential_valid_until,
        machine_key_id=credential.machine_key_id,
    )
    try:
        return asyncio.run(
            run_offline_lane(
                tenant_id=metadata.tenant_id,
                runner_id=metadata.runner_id,
                runner_label=args.runner_label,
                strategy_id=args.reconcile_strategy_id,
                nats_url=args.nats_url,
                vault_dir=args.vault_dir,
                engine=engine,
                ready_file=args.ready_file,
                state_path=args.offline_state,
                readiness=readiness,
            )
        )
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"offline lane failed: {exc}", file=sys.stderr)
        return 1


def _require_production_state_root(args: argparse.Namespace) -> Path | None:
    configured = args.production_state_root
    if configured is None:
        return None
    if args.reconcile_strategy_id:
        raise ValueError("--production-state-root cannot select the offline lane")
    source = configured.expanduser()
    try:
        source_metadata = source.lstat()
    except OSError as exc:
        raise ValueError("production state root is not accessible") from exc
    if stat.S_ISLNK(source_metadata.st_mode) or not stat.S_ISDIR(source_metadata.st_mode):
        raise ValueError("production state root must be a real directory")
    if stat.S_IMODE(source_metadata.st_mode) & 0o022:
        raise ValueError("production state root must not be group- or world-writable")
    root = source.resolve(strict=True)
    bindings = (
        ("runner_toml_path", DEFAULT_RUNNER_TOML, "runner.toml"),
        ("vault_dir", DEFAULT_VAULT_DIR, "vault"),
        (
            "nats_transport_vault_dir",
            DEFAULT_NATS_TRANSPORT_VAULT_DIR,
            "vault/runner-nats-transport",
        ),
        ("ready_file", DEFAULT_READY_FILE, "state/runner-ready.json"),
        ("runner_capability", DEFAULT_RUNNER_CAPABILITY, "runner-capability.json"),
        ("runner_fact_outbox", DEFAULT_RUNNER_FACT_OUTBOX, "state/runner-fact-outbox.db"),
        (
            "development_artifact_root",
            DEFAULT_DEVELOPMENT_ARTIFACT_ROOT,
            "artifacts/development",
        ),
        ("artifact_quarantine_dir", DEFAULT_ARTIFACT_QUARANTINE_DIR, "artifacts/quarantine"),
        ("artifact_activation_dir", DEFAULT_ARTIFACT_ACTIVATION_DIR, "artifacts/activation"),
        ("artifact_cache_dir", DEFAULT_ARTIFACT_CACHE_DIR, "artifacts/cache"),
    )
    for attribute, default, relative in bindings:
        current = Path(getattr(args, attribute)).expanduser().resolve()
        expected = (root / relative).resolve()
        if current != default.expanduser().resolve() and current != expected:
            label = attribute.replace("_", " ")
            raise ValueError(f"{label} must use its canonical --production-state-root path")
        setattr(args, attribute, expected)
    args.production_state_root = root
    return root


def _source_runner_options(args: argparse.Namespace) -> SourceRunnerOptions | None:
    selected = (
        getattr(args, "external_source_instance_id", None),
        getattr(args, "external_source_authorization", None),
        getattr(args, "external_source_nats_credentials", None),
    )
    if not any(value is not None for value in selected):
        return None
    instance_id, authorization, credentials = selected
    if instance_id is None or authorization is None or credentials is None:
        raise ValueError("external source subscription requires all three explicit flags")
    if (
        getattr(args, "reconcile_strategy_id", None)
        or not getattr(args, "reconcile", False)
        or getattr(args, "engine", "nautilus") != "nautilus"
        or not getattr(args, "enabled_mode", None)
        or "live" in args.enabled_mode
        or getattr(args, "development_local_nats_url", "")
    ):
        raise ValueError("external source requires the signed non-live Nautilus lane")
    if (
        not getattr(args, "nats_sim_url", "")
        or not getattr(args, "nats_sim_server_name", "")
        or getattr(args, "nats_sim_ca", None) is None
    ):
        raise ValueError("external source requires the signed SIM NATS TLS endpoint")
    root = getattr(args, "production_state_root", None)
    if root is not None:
        for value in (authorization, credentials):
            candidate = Path(value).expanduser().resolve()
            if candidate != root and root not in candidate.parents:
                raise ValueError("external source files must be under production state root")
    from custos.engines.nautilus.external_source_runner_runtime import SourceRunnerOptions

    return SourceRunnerOptions(
        instance_id=instance_id,
        authorization_path=authorization,
        credentials_path=credentials,
        inbox_path=args.runner_fact_outbox.parent / f"external-source-{instance_id}.db",
        nats_url=args.nats_sim_url,
        nats_ca=args.nats_sim_ca,
        nats_server_name=args.nats_sim_server_name,
    )


def _runtime_admission_inputs(args: argparse.Namespace) -> AdmissionInputs:
    """The options first, then the environment. The revocation list has no option."""
    from custos.core.runtime_admission import AdmissionInputs

    return AdmissionInputs(
        promotion_receipt=getattr(args, "runtime_promotion_receipt", None),
        promotion_bundle=getattr(args, "runtime_promotion_bundle", None),
        sigstore_trusted_root=getattr(args, "runtime_sigstore_trusted_root", None),
        image_digest=getattr(args, "runtime_image_digest", None),
        source_revision=getattr(args, "runtime_source_revision", None),
    ).over(AdmissionInputs.from_environment(os.environ))


def _admit_runtime(
    args: argparse.Namespace, inputs: AdmissionInputs, state_root: Path | None
) -> Admission | None:
    if args.reconcile_strategy_id:
        return None
    from custos.core.runtime_admission import admit

    admission = admit(inputs, state_root)
    print(admission.decision.line("receipts"), file=sys.stderr, flush=True)
    return admission


def _select_subscription(args: argparse.Namespace) -> None:
    selection = getattr(args, "deployment_subscription", None)
    if selection is None:
        return
    if (
        selection not in (["transport"], ["signed"])
        or args.production_state_root is None
        or len(args.enabled_mode or ()) != 1
        or args.engine != "nautilus"
        or args.development_local_nats_url
        or args.reconcile_strategy_id
        or args.reconcile
    ):
        raise ValueError(
            "select one production subscription and one mode on an attested Nautilus node"
        )
    # This is a request, not readiness. The daemon still authenticates commands,
    # synchronizes the effective safety policy and reports the actual subscription.
    args.reconcile = selection == ["signed"]


def run(args: argparse.Namespace) -> int:
    review = getattr(args, "account_review_only", False)
    live = "live" in (args.enabled_mode or ())
    if review and (
        not args.production_state_root
        or args.enabled_mode != ["live"]
        or args.engine != "nautilus"
        or args.reconcile_strategy_id
        or args.development_local_nats_url
        or args.native_runtime_bundle
        or args.external_source_instance_id
    ):
        print("account review requires a dedicated production live state root", file=sys.stderr)
        return 1
    if live and args.production_state_root is None:
        print("live execution requires --production-state-root", file=sys.stderr)
        return 1
    if not live:
        return _run(args, None)
    from custos.core.execution_fence import execution_fence

    try:
        root = _require_production_state_root(args)
        assert root is not None
        with execution_fence(root, review=review) as fence:
            return _run(args, fence if review else None)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Runner execution unavailable: {type(exc).__name__}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace, review_fence) -> int:
    try:
        _select_subscription(args)
        if args.reconcile_strategy_id and getattr(args, "native_runtime_bundle", None) is not None:
            raise ValueError("native runtime bundle applies only to the signed lane")
        admission_inputs = _runtime_admission_inputs(args)
        if args.reconcile_strategy_id and admission_inputs.given:
            raise ValueError("runtime promotion evidence applies only to the signed lane")
        production_state_root = (
            args.production_state_root
            if "live" in (args.enabled_mode or ())
            else _require_production_state_root(args)
        )
        source_runner_options = _source_runner_options(args)
        # Decided and said before any key or machine identity is read.
        runtime_admission = _admit_runtime(args, admission_inputs, production_state_root)
        args.ready_file.expanduser().resolve().unlink(missing_ok=True)
        metadata = RunnerToml.read(args.runner_toml_path)
        bound_vault_path = Path(metadata.machine_vault_path).expanduser().resolve()
        if (
            production_state_root is not None
            and bound_vault_path != production_state_root
            and production_state_root not in bound_vault_path.parents
        ):
            raise MachineCredentialError(
                "runner.toml machine vault must be contained by --production-state-root"
            )
        if (
            args.machine_vault is not None
            and args.machine_vault.expanduser().resolve() != bound_vault_path
        ):
            raise MachineCredentialError(
                "--machine-vault differs from runner.toml authority binding"
            )
        if journal_for(metadata).path.exists():
            try:
                rotate(args.runner_toml_path)
                if journal_for(metadata).path.exists():
                    raise MachineCredentialError("rotation pending, retry the maintenance command")
            except (OSError, ValueError, MachineCredentialError):
                print(
                    '{"event":"machine_credential_rotation_unfinished","level":"error"}',
                    file=sys.stderr,
                )
                raise
            metadata = RunnerToml.read(args.runner_toml_path)
            if Path(metadata.machine_vault_path).expanduser().resolve() != bound_vault_path:
                raise MachineCredentialError("machine vault changed during recovery")
        with identity_lock(args.runner_toml_path, exclusive=False):
            if (
                journal_for(metadata).path.exists()
                or RunnerToml.read(args.runner_toml_path) != metadata
            ):
                raise MachineCredentialError("machine rotation unfinished")
            credential = MachineCredentialVault(bound_vault_path).load()
            credential.assert_binding(metadata)
            return _run_bound(
                args,
                review_fence,
                metadata,
                credential,
                bound_vault_path,
                runtime_admission,
                source_runner_options,
                production_state_root,
            )
    except (OSError, ValueError, MachineCredentialError) as exc:
        print(f"Runner startup authority check failed: {exc}", file=sys.stderr)
        return 1


def _run_bound(
    args,
    review_fence,
    metadata,
    credential,
    bound_vault_path,
    runtime_admission,
    source_runner_options,
    production_state_root,
) -> int:
    if args.reconcile_strategy_id:
        return _run_offline_lane(args, metadata, credential)

    try:
        require_attested(metadata, action="start the signed lane")
    except UnattestedRunnerIdentity as exc:
        print(f"Runner startup authority check failed: {exc}", file=sys.stderr)
        return 1

    if not args.enabled_mode:
        print(
            "the signed lane requires at least one --enabled-mode; the offline lane "
            "is selected with --reconcile-strategy-id",
            file=sys.stderr,
        )
        return 2

    namespace = argparse.Namespace(
        tenant_id=metadata.tenant_id,
        runner_id=metadata.runner_id,
        runner_toml_path=args.runner_toml_path.expanduser().resolve(),
        machine_vault=bound_vault_path,
        enabled_modes=tuple(args.enabled_mode),
        development_local_nats_url=args.development_local_nats_url,
        nats_transport_vault_dir=args.nats_transport_vault_dir,
        nats_sim_url=args.nats_sim_url,
        nats_sim_ca=args.nats_sim_ca,
        nats_sim_server_name=args.nats_sim_server_name,
        nats_sim_issuer_public_key=args.nats_sim_issuer_public_key,
        nats_live_url=args.nats_live_url,
        nats_live_ca=args.nats_live_ca,
        nats_live_server_name=args.nats_live_server_name,
        nats_live_issuer_public_key=args.nats_live_issuer_public_key,
        vault_dir=args.vault_dir,
        reconcile=args.reconcile,
        crucible_domain_public_key=args.crucible_domain_public_key,
        crucible_domain_key_id=args.crucible_domain_key_id,
        engine=args.engine,
        ready_file=args.ready_file,
        runner_capability=args.runner_capability,
        native_runtime_bundle=args.native_runtime_bundle,
        runner_fact_outbox=args.runner_fact_outbox,
        development_artifact_root=args.development_artifact_root,
        development_producer_repositories=tuple(args.development_producer_repository),
        artifact_quarantine_dir=args.artifact_quarantine_dir,
        artifact_activation_dir=args.artifact_activation_dir,
        artifact_cache_dir=args.artifact_cache_dir,
        artifact_registry=args.artifact_registry,
        artifact_registry_username=args.artifact_registry_username,
        artifact_registry_token=args.artifact_registry_token,
        artifact_release_policy_envelope=args.artifact_release_policy_envelope,
        artifact_release_policy_key_id=args.artifact_release_policy_key_id,
        artifact_release_policy_public_key=args.artifact_release_policy_public_key,
        artifact_sigstore_trusted_root=args.artifact_sigstore_trusted_root,
        runner_fact_snapshot_interval_secs=args.runner_fact_snapshot_interval_secs,
        runner_fact_period_secs=args.runner_fact_period_secs,
        runner_fact_period_retry_secs=args.runner_fact_period_retry_secs,
        production_state_root=production_state_root,
        runtime_admission=runtime_admission,
        source_runner_options=source_runner_options,
    )
    from custos.cli._daemon import run_daemon

    try:
        if review_fence is not None:
            from custos.cli._daemon import _review_accounts

            return asyncio.run(_review_accounts(namespace, review_fence))
        return asyncio.run(run_daemon(namespace))
    except (
        OSError,
        ValueError,
        MachineCredentialError,
        RunnerNatsTransportError,
        RuntimeError,
    ) as exc:
        args.ready_file.expanduser().resolve().unlink(missing_ok=True)
        print(f"Runner startup failed closed: {exc}", file=sys.stderr)
        return 1
