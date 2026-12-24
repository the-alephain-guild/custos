"""Inspect material for a prospective local Custos run."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import stat
import sys
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from uuid import UUID

from custos.core.toolkit_identity import TOOLKIT_IDENTITY_FILE

if TYPE_CHECKING:
    from custos.local.history_archive import HistoryArchive

_MAX_LOCAL_INPUT_BYTES = 128 * 1024


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("local", help="Inspect material for an independent local run.")
    actions = parser.add_subparsers(dest="local_action", required=True)
    prepare = actions.add_parser(
        "prepare", help="Check pinned strategy material and configuration without running it."
    )
    _register_material(prepare)
    prepare.set_defaults(handler=_prepare)
    authorize = actions.add_parser(
        "authorize", help="Issue a signed local permit as the configured operator."
    )
    authorize.add_argument("--run-manifest", type=Path, required=True)
    authorize.add_argument("--authorization-epoch", type=int, required=True)
    authorize.add_argument("--not-before-utc")
    authorize.add_argument("--expires-at-utc", required=True)
    authorize.add_argument("--exit-until-utc", required=True)
    authorize.set_defaults(handler=_authorize)
    handoff = actions.add_parser(
        "authorize-handoff", help="Sign a local source drain request as the configured operator."
    )
    handoff.add_argument("--run-manifest", type=Path, required=True)
    handoff.add_argument("--authorization-epoch", type=int, required=True)
    handoff.add_argument("--transfer-id", type=UUID, required=True)
    handoff.add_argument("--target-run-id", type=UUID, required=True)
    handoff.add_argument("--target-descriptor-sha256", required=True)
    handoff.set_defaults(handler=_authorize_handoff)
    initialize = actions.add_parser(
        "simulation-init", help="Initialize a private state directory for a simulated venue."
    )
    initialize.add_argument("--state-root", type=Path, required=True)
    initialize.set_defaults(handler=_simulation_init)
    start = actions.add_parser("start", help="Run a signed local strategy on a loopback venue.")
    _register_material(start)
    for name in ("state-root", "permit", "operator-public-key", "simulation-session-file"):
        start.add_argument("--" + name, type=Path, required=True)
    start.add_argument("--operator-id", required=True)
    start.add_argument("--simulation-origin", required=True)
    start.set_defaults(handler=_start)
    status = actions.add_parser(
        "production-status", help="Inspect the registered local production account state."
    )
    status.add_argument("--run-manifest", type=Path, required=True)
    status.set_defaults(handler=_production_status)
    handoff_check = actions.add_parser(
        "production-handoff-check", help="Read the venue after the original handoff source stops."
    )
    handoff_check.add_argument("--run-manifest", type=Path, required=True)
    handoff_check.add_argument(
        "--chain-check", action="store_true", help="Also read old sessions on finalized HyperEVM."
    )
    handoff_check.set_defaults(handler=_production_handoff_check, source_permit=None)
    handoff_flat = actions.add_parser(
        "production-handoff-verify-flat", help="Record the independently verified flat source."
    )
    handoff_flat.add_argument("--run-manifest", type=Path, required=True)
    handoff_flat.add_argument("--permit", dest="source_permit", type=Path, required=True)
    handoff_flat.set_defaults(handler=_production_handoff_check, chain_check=False)
    handoff_export = actions.add_parser(
        "production-handoff-export", help="Export the recorded flat handoff boundary."
    )
    handoff_export.add_argument("--run-manifest", type=Path, required=True)
    handoff_export.add_argument("--permit", type=Path, required=True)
    handoff_export.set_defaults(handler=_production_handoff_export)
    handoff_prepared = actions.add_parser(
        "production-handoff-verify-prepared",
        help="Verify a prepared target against the recorded source.",
    )
    handoff_prepared.add_argument("--run-manifest", type=Path, required=True)
    handoff_prepared.add_argument("--permit", type=Path, required=True)
    handoff_prepared.add_argument("--prepared-receipt", type=Path, required=True)
    handoff_prepared.set_defaults(handler=_production_handoff_verify_prepared)
    handoff_commit = actions.add_parser(
        "production-handoff-commit", help="Recheck the venue and commit platform ownership."
    )
    handoff_commit.add_argument("--run-manifest", type=Path, required=True)
    handoff_commit.add_argument("--permit", type=Path, required=True)
    handoff_commit.add_argument("--prepared-receipt", type=Path, required=True)
    handoff_commit.set_defaults(handler=_production_handoff_commit)
    commit_export = actions.add_parser(
        "production-handoff-export-commit", help="Sign and export the durable ownership receipt."
    )
    commit_export.add_argument("--run-manifest", type=Path, required=True)
    commit_export.add_argument("--permit", type=Path, required=True)
    commit_export.set_defaults(handler=_production_handoff_export_commit)
    opening_export = actions.add_parser(
        "production-handoff-export-opening",
        help="Read and sign fresh opening evidence for the committed target.",
    )
    opening_export.add_argument("--run-manifest", type=Path, required=True)
    opening_export.add_argument("--permit", type=Path, required=True)
    opening_export.set_defaults(handler=_production_handoff_export_opening)
    return_source = actions.add_parser(
        "production-handoff-export-return-source",
        help="Read and sign evidence for the retired platform deployment.",
    )
    return_source.add_argument("--run-manifest", type=Path, required=True)
    return_source.add_argument("--deployment-instance-id", type=UUID, required=True)
    return_source.set_defaults(handler=_production_handoff_export_return_source)
    return_commit = actions.add_parser(
        "production-handoff-return-commit",
        help="Verify both return approvals and commit local ownership.",
    )
    return_commit.add_argument("--run-manifest", type=Path, required=True)
    return_commit.add_argument("--permit", type=Path, required=True)
    return_commit.add_argument("--return-authorization", type=Path, required=True)
    return_commit.set_defaults(handler=_production_handoff_return_commit)
    for name, help_text, handler in (
        (
            "production-preflight",
            "Verify protected production inputs and read the venue account.",
            _production_preflight,
        ),
        (
            "production-start",
            "Run a signed strategy on Papertrade using the protected production identity.",
            _production_start,
        ),
    ):
        production = actions.add_parser(name, help=help_text)
        _register_material(production, allow_identity_override=False)
        production.add_argument("--permit", type=Path, required=True)
        production.set_defaults(handler=handler)

    from custos.local.cex_vault import CONNECTORS

    seal = actions.add_parser("cex-seal", help="Seal a Demo read-only key using protected prompts.")
    preflight = actions.add_parser(
        "cex-preflight", help="Reconcile a Demo account without an execution client."
    )
    for cex in (seal, preflight):
        cex.add_argument("--credential-id", required=True)
        cex.add_argument("--connector", choices=CONNECTORS, required=True)
        cex.add_argument("--pair", required=True)
        cex.add_argument("--region", choices=("global", "eea", "us"), default="global")
    seal.add_argument("--age-recipient", required=True)
    seal.add_argument("--sops", required=True, type=Path)
    seal.add_argument("--output", required=True, type=Path)
    seal.set_defaults(handler=_cex_seal)
    preflight.add_argument(
        "--initialize", action="store_true", help="Register a new observer store once."
    )
    preflight.add_argument(
        "--watch", action="store_true", help="Reconcile again on each poll until stopped."
    )
    preflight.set_defaults(handler=_cex_preflight)

    history_export = actions.add_parser(
        "history-export", help="Copy a run's execution history into a new archive."
    )
    history_export.add_argument("--store", required=True, type=Path)
    history_verify = actions.add_parser(
        "history-verify", help="Recheck every event of an execution history archive."
    )
    history_restore = actions.add_parser(
        "history-restore", help="Write an archived store to a new path."
    )
    for archived in (history_verify, history_restore):
        archived.add_argument("--archive", required=True, type=Path)
        archived.add_argument(
            "--expected-sha256", help="Manifest digest recorded when the archive was exported."
        )
    for written in (history_export, history_restore):
        written.add_argument("--output", required=True, type=Path)
    history_export.set_defaults(handler=_history_export)
    history_verify.set_defaults(handler=_history_verify)
    history_restore.set_defaults(handler=_history_restore)


def _register_material(
    parser: argparse.ArgumentParser, *, allow_identity_override: bool = True
) -> None:
    for name in (
        "run-manifest",
        "strategy-wheel",
        "strategy-manifest",
        "release-bom",
        "effective-config",
    ):
        parser.add_argument("--" + name, type=Path, required=True)
    if allow_identity_override:
        parser.add_argument("--toolkit-identity", type=Path, default=TOOLKIT_IDENTITY_FILE)


def _read_input(path: Path, *, private: bool = False) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_LOCAL_INPUT_BYTES:
            raise ValueError("local prepare document must be a bounded regular file")
        if private and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise ValueError("local simulation credential must be private")
        payload = stream.read(_MAX_LOCAL_INPUT_BYTES + 1)
        after = os.fstat(stream.fileno())
    if len(payload) != info.st_size or (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
        after.st_size,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ):
        raise ValueError("local prepare document changed while reading")
    return payload


def _authorize(args: argparse.Namespace) -> int:
    from custos.local.permit_issuer import issue_operator_permit

    try:
        envelope = issue_operator_permit(
            run_manifest=args.run_manifest,
            authorization_epoch=args.authorization_epoch,
            not_before_utc=args.not_before_utc,
            expires_at_utc=args.expires_at_utc,
            exit_until_utc=args.exit_until_utc,
        )
    except (OSError, ValueError) as error:
        print(f"local permit issuance refused: {type(error).__name__}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(envelope)
    return 0


def _authorize_handoff(args: argparse.Namespace) -> int:
    from custos.local.permit_issuer import issue_operator_handoff

    try:
        envelope = issue_operator_handoff(
            run_manifest=args.run_manifest,
            authorization_epoch=args.authorization_epoch,
            transfer_id=args.transfer_id,
            target_run_id=args.target_run_id,
            target_descriptor_sha256=args.target_descriptor_sha256,
        )
    except (OSError, ValueError) as error:
        print(f"local handoff issuance refused: {type(error).__name__}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(envelope)
    return 0


def _simulation_init(args: argparse.Namespace) -> int:
    from custos.core.execution_events import ExecutionEventStore
    from custos.core.local_runtime_state import RuntimeAuthorityRegistry
    from custos.local.production_identity import require_simulation_state_path

    root = args.state_root
    try:
        if not root.is_absolute() or root.resolve() != root:
            raise ValueError("simulation state root must be canonical")
        require_simulation_state_path(root)
        root.mkdir(mode=0o700)
        registry = RuntimeAuthorityRegistry.initialize(
            root / "control", identity_probe=lambda path: ExecutionEventStore.open(path).identity()
        )
    except (OSError, ValueError) as error:
        print(f"local simulation initialization refused: {type(error).__name__}", file=sys.stderr)
        return 1
    print(
        json.dumps({"status": "simulation_initialized", "registry_id": str(registry.registry_id)})
    )
    return 0


@contextmanager
def _stop_on_signal():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed = []
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        yield stop
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


def _cex_seal(args: argparse.Namespace) -> int:
    import getpass
    import subprocess

    from custos.local.cex_vault import seal_demo_cex_credential

    try:
        seal_demo_cex_credential(
            alias=args.credential_id,
            connector=args.connector,
            pair=args.pair,
            region=args.region,
            recipient=args.age_recipient,
            sops=args.sops,
            output=args.output,
        )
    except (
        OSError,
        ValueError,
        EOFError,
        getpass.GetPassWarning,
        subprocess.SubprocessError,
    ) as exc:
        print(f"local CEX credential sealing refused: {type(exc).__name__}", file=sys.stderr)
        return 1
    print("CEX Demo credential sealed")
    return 0


def _history_export(args: argparse.Namespace) -> int:
    from custos.local.history_archive import export_history

    return _history_command("export", "exported", lambda: export_history(args.store, args.output))


def _history_verify(args: argparse.Namespace) -> int:
    from custos.local.history_archive import verify_history

    return _history_command(
        "verify",
        "verified",
        lambda: verify_history(args.archive, expected_sha256=args.expected_sha256),
    )


def _history_restore(args: argparse.Namespace) -> int:
    from custos.local.history_archive import restore_history

    return _history_command(
        "restore",
        "restored",
        lambda: restore_history(args.archive, args.output, expected_sha256=args.expected_sha256),
    )


def _history_command(name: str, status: str, action: Callable[[], HistoryArchive]) -> int:
    from custos.core.runtime_authority import RuntimeAuthorityError

    try:
        archive = action()
    except RuntimeAuthorityError as error:
        print(f"local history {name} refused: {error}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "status": status,
                "store_kind": archive.store_kind,
                "store_id": str(archive.store_id),
                "revision": archive.revision,
                "runs": len(archive.runs),
                "events": sum(run.head for run in archive.runs),
                "manifest_sha256": archive.manifest_sha256,
            }
        )
    )
    return 0


async def _cex_preflight(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
    from custos.engines.nautilus.local_cex_host import run_local_cex_observer
    from custos.engines.nautilus.okx_ledger import OkxVenueLedgerSource
    from custos.local.cex_vault import read_demo_cex_credential
    from custos.local.production_identity import PRODUCTION_STATE_ROOT, load_production_identity

    def report(state, status):
        record = {"status": state, "execution_enabled": False}
        if status is not None:
            record.update(
                covered_through=status.covered_through.isoformat(),
                pending_orders=status.pending_orders,
                wallet_movement_count=status.wallet_movement_count,
                venue_reported_cash_flows_complete=status.venue_reported_cash_flows_complete,
            )
            if args.connector == "okx_perpetual":
                covered = status.funding_covered_through
                record.update(
                    funding_wallet_covered_through=None if covered is None else covered.isoformat(),
                    funding_wallet_movement_count=status.funding_movement_count,
                )
        print(json.dumps(record), flush=True)

    try:
        profile = load_production_identity()
        credential = read_demo_cex_credential(
            profile, args.credential_id, args.connector, args.pair, args.region
        )
        spec = {"connector": args.connector, "trading_mode": "testnet", "pairs": [args.pair]}
        if args.connector == "okx_perpetual":
            source = OkxVenueLedgerSource(
                {**spec, "nautilus_config": {"venue": {"region": args.region}}},
                credential,
                direct=True,
            )
        else:
            source = BinanceVenueLedgerSource(spec=spec, credential=credential)
        with _stop_on_signal() as stop:
            status = await run_local_cex_observer(
                PRODUCTION_STATE_ROOT,
                args.credential_id,
                args.pair,
                source,
                initialize=args.initialize,
                stop=stop if args.watch else None,
                report=report,
            )
        if status is not None:
            report("reconciled", status)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"local CEX preflight refused: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


async def _start(args: argparse.Namespace) -> int:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from pydantic import SecretStr

    from custos.artifacts.errors import ArtifactVerificationError
    from custos.artifacts.local_context import prepare_local_strategy_material
    from custos.artifacts.policy import ArchiveLimitsV1
    from custos.core.toolkit_identity import observe_runtime_toolkit_snapshot
    from custos.engines.nautilus.local_host import LoopbackPapertrade, run_local_papertrade
    from custos.local.authorization import (
        LocalOperatorAuthority,
        LocalPermitAuthenticator,
        local_operator_key_id,
    )
    from custos.local.manifest import parse_local_manifest

    try:
        venue = LoopbackPapertrade(args.simulation_origin)
        venue.check_environment()
        manifest = _read_input(args.run_manifest)
        permit = _read_input(args.permit)
        run = parse_local_manifest(manifest)
        public = Ed25519PublicKey.from_public_bytes(_read_input(args.operator_public_key))
        verifier = LocalPermitAuthenticator(
            {local_operator_key_id(public): LocalOperatorAuthority(args.operator_id, public)}
        )
        toolkit = observe_runtime_toolkit_snapshot(
            args.toolkit_identity,
            report=lambda event, _fields: print(event, file=sys.stderr),
        )
        with (
            _stop_on_signal() as stop,
            TemporaryDirectory(prefix="custos-local-start-") as temporary,
        ):
            material = prepare_local_strategy_material(
                wheel_path=args.strategy_wheel,
                artifact_ref=run.artifact,
                manifest_bytes=_read_input(args.strategy_manifest),
                release_bom_bytes=_read_input(args.release_bom),
                quarantine_parent=Path(temporary),
                limits=ArchiveLimitsV1(),
            )
            clean = await run_local_papertrade(
                state_root=args.state_root,
                venue=venue,
                manifest_bytes=manifest,
                permit_bytes=permit,
                authenticator=verifier,
                material=material,
                toolkit=toolkit,
                stop_requested=stop,
                effective_config=_read_input(args.effective_config),
                session_key=SecretStr(
                    _read_input(args.simulation_session_file, private=True).decode().strip()
                ),
                emit=lambda status: print(json.dumps({"status": status}), flush=True),
            )
        return 0 if clean else 1
    except (OSError, ValueError, RuntimeError, ImportError, ArtifactVerificationError) as error:
        # Some Native and parsing errors contain caller-supplied material.
        print(f"local simulation failed: {type(error).__name__}", file=sys.stderr)
        return 1


def _prepare(args: argparse.Namespace) -> int:
    from custos.artifacts.errors import ArtifactVerificationError
    from custos.artifacts.local_context import (
        bind_local_strategy_material,
        prepare_local_strategy_material,
    )
    from custos.artifacts.policy import ArchiveLimitsV1
    from custos.core.toolkit_identity import observe_runtime_toolkit_snapshot
    from custos.local.manifest import parse_local_manifest

    try:
        run = parse_local_manifest(_read_input(args.run_manifest))
        strategy_manifest = _read_input(args.strategy_manifest)
        bom = _read_input(args.release_bom)
        config = _read_input(args.effective_config)
        toolkit = observe_runtime_toolkit_snapshot(
            args.toolkit_identity,
            report=lambda event, _fields: print(event, file=sys.stderr),
        )
        with TemporaryDirectory(prefix="custos-local-prepare-") as temporary:
            material = prepare_local_strategy_material(
                wheel_path=args.strategy_wheel,
                manifest_bytes=strategy_manifest,
                artifact_ref=run.artifact,
                release_bom_bytes=bom,
                quarantine_parent=Path(temporary),
                limits=ArchiveLimitsV1(),
            )
            bind_local_strategy_material(
                material=material,
                run=run,
                effective_config_bytes=config,
                toolkit=toolkit,
            )
    except ArtifactVerificationError as error:
        print(f"local prepare refused: {error.code.value}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"local prepare refused: {type(error).__name__}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "status": "materials_prepared",
                "manifest_sha256": run.digest,
                "strategy_wheel_sha256": run.artifact.artifact_sha256,
                "release_bom_sha256": run.release_bom_sha256,
                "toolkit_identity_sha256": run.toolkit_identity_sha256,
                "effective_config_sha256": run.effective_config_digest,
            },
            sort_keys=True,
        )
    )
    return 0


def _production_status(args: argparse.Namespace) -> int:
    from custos.local.manifest import parse_local_manifest
    from custos.local.production_identity import (
        load_production_service_identity,
        open_production_registry,
        read_system_file,
    )

    try:
        profile = load_production_service_identity()
        manifest = parse_local_manifest(read_system_file(args.run_manifest))
        registry = open_production_registry(profile, read_only=True)
        account = manifest.account_identity
        observed = registry.observe(account)
        committed = registry.read_handoff_commit(account)
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"local production status unavailable: {type(error).__name__}", file=sys.stderr)
        return 1
    registration = observed.registration
    status = (
        "occupied"
        if observed.lock_state == "held"
        else (registration.phase if registration else "unregistered")
    )
    handoff_fields = {}
    if committed is not None:
        handoff_fields = {
            "status": "occupied" if observed.lock_state == "held" else "transferred",
            "registered_run_id": str(committed.request.target_run_id),
            "registered_phase": "transferred",
            "control_source": committed.request.target_control,
            "authorization_epoch": committed.target_authorization_epoch,
            "process_generation": None,
            "handoff_transfer_id": str(committed.request.transfer_id),
        }
    print(
        json.dumps(
            {
                "status": status,
                "source": "local_registry",
                "account_lock": observed.lock_state,
                "control_registry_id": str(registry.registry_id),
                "account_scope": account.scope_digest,
                "requested_run_id": str(manifest.run_id),
                "registered_run_id": str(registration.run_id) if registration else None,
                "registered_phase": registration.phase if registration else None,
                "control_source": registration.control_source if registration else None,
                "authorization_epoch": registration.authorization_epoch if registration else None,
                "process_generation": registration.process_generation if registration else None,
                **handoff_fields,
            },
            sort_keys=True,
        )
    )
    return 0


async def _production_handoff_check(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.production_handoff import observe_handoff_venue
    from custos.local.production_identity import load_production_service_identity, read_system_file

    try:
        profile = load_production_service_identity()
        report = await observe_handoff_venue(
            profile,
            read_system_file(args.run_manifest),
            chain_check=args.chain_check,
            source_permit_bytes=read_system_file(args.source_permit)
            if args.source_permit
            else None,
        )
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        print(f"local handoff observation refused: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


def _production_handoff_export(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.production_handoff import export_handoff_source_boundary
    from custos.local.production_identity import load_production_service_identity, read_system_file

    try:
        boundary = export_handoff_source_boundary(
            load_production_service_identity(),
            read_system_file(args.run_manifest),
            read_system_file(args.permit),
        )
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        print(f"local handoff export refused: {type(error).__name__}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(boundary)
    return 0


def _production_handoff_verify_prepared(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.production_handoff import verify_production_prepared_handoff
    from custos.local.prepared_handoff import PRODUCTION_HANDOFF_TRUST
    from custos.local.production_identity import load_production_service_identity, read_system_file

    try:
        report = verify_production_prepared_handoff(
            load_production_service_identity(),
            manifest_bytes=read_system_file(args.run_manifest),
            permit_bytes=read_system_file(args.permit),
            trust_bytes=read_system_file(PRODUCTION_HANDOFF_TRUST),
            receipt_bytes=_read_input(args.prepared_receipt),
        )
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        print(f"local prepared handoff refused: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


async def _production_handoff_commit(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.production_handoff import commit_production_handoff
    from custos.local.prepared_handoff import PRODUCTION_HANDOFF_TRUST
    from custos.local.production_identity import (
        load_production_service_identity,
        read_system_file,
        require_inaccessible_signer,
    )

    try:
        profile = load_production_service_identity()
        require_inaccessible_signer(profile.management_private_key)
        report = await commit_production_handoff(
            profile,
            manifest_bytes=read_system_file(args.run_manifest),
            permit_bytes=read_system_file(args.permit),
            trust_bytes=read_system_file(PRODUCTION_HANDOFF_TRUST),
            receipt_bytes=_read_input(args.prepared_receipt),
        )
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        print(f"local handoff ownership commit refused: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


def _production_handoff_export_commit(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.production_handoff import export_signed_handoff_commit
    from custos.local.prepared_handoff import PRODUCTION_HANDOFF_TRUST
    from custos.local.production_identity import (
        load_production_service_identity,
        read_system_file,
        require_inaccessible_signer,
    )

    try:
        profile = load_production_service_identity()
        require_inaccessible_signer(profile.management_private_key)
        envelope = export_signed_handoff_commit(
            profile,
            manifest_bytes=read_system_file(args.run_manifest),
            permit_bytes=read_system_file(args.permit),
            trust_bytes=read_system_file(PRODUCTION_HANDOFF_TRUST),
        )
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        print(f"local handoff commit export refused: {type(error).__name__}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(envelope)
    return 0


async def _production_handoff_export_opening(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.production_handoff import export_signed_opening_observation
    from custos.local.prepared_handoff import PRODUCTION_HANDOFF_TRUST
    from custos.local.production_identity import (
        load_production_service_identity,
        read_system_file,
        require_inaccessible_signer,
    )

    try:
        profile = load_production_service_identity()
        require_inaccessible_signer(profile.management_private_key)
        envelope = await export_signed_opening_observation(
            profile,
            manifest_bytes=read_system_file(args.run_manifest),
            permit_bytes=read_system_file(args.permit),
            trust_bytes=read_system_file(PRODUCTION_HANDOFF_TRUST),
        )
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        print(f"local handoff opening export refused: {type(error).__name__}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(envelope)
    return 0


async def _production_handoff_export_return_source(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.production_handoff import export_production_platform_return_source
    from custos.local.prepared_handoff import PRODUCTION_HANDOFF_TRUST
    from custos.local.production_identity import (
        load_production_service_identity,
        read_system_file,
        require_inaccessible_signer,
    )

    try:
        profile = load_production_service_identity()
        require_inaccessible_signer(profile.management_private_key)
        envelope = await export_production_platform_return_source(
            profile,
            deployment_instance_id=args.deployment_instance_id,
            manifest_bytes=read_system_file(args.run_manifest),
            trust_bytes=read_system_file(PRODUCTION_HANDOFF_TRUST),
        )
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        print(f"platform return source export refused: {type(error).__name__}", file=sys.stderr)
        return 1
    sys.stdout.buffer.write(envelope)
    return 0


async def _production_handoff_return_commit(args: argparse.Namespace) -> int:
    from custos.engines.nautilus.production_handoff import commit_production_platform_return
    from custos.local.prepared_handoff import PRODUCTION_HANDOFF_TRUST
    from custos.local.production_identity import (
        load_production_service_identity,
        read_system_file,
        require_inaccessible_signer,
    )

    try:
        profile = load_production_service_identity()
        require_inaccessible_signer(profile.management_private_key)
        report = await commit_production_platform_return(
            profile,
            manifest_bytes=read_system_file(args.run_manifest),
            permit_bytes=read_system_file(args.permit),
            trust_bytes=read_system_file(PRODUCTION_HANDOFF_TRUST),
            authorization_bytes=_read_input(args.return_authorization),
        )
    except (OSError, ValueError, RuntimeError, ImportError, KeyError) as error:
        print(f"platform return ownership commit refused: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


async def _production_preflight(args: argparse.Namespace) -> int:
    from custos.artifacts.errors import ArtifactVerificationError
    from custos.local.production_identity import load_production_identity, read_system_file

    try:
        profile = load_production_identity()
        from custos.engines.nautilus.production_preflight import preflight_production

        result = await preflight_production(
            profile=profile,
            manifest_bytes=read_system_file(args.run_manifest),
            permit_bytes=read_system_file(args.permit),
            wheel=args.strategy_wheel,
            artifact_manifest=read_system_file(args.strategy_manifest),
            bom=read_system_file(args.release_bom),
            effective_config=read_system_file(args.effective_config),
        )
    except (OSError, ValueError, RuntimeError, ImportError, ArtifactVerificationError) as error:
        print(f"local production preflight refused: {type(error).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0 if result["account_preconditions_passed"] is True else 1


async def _production_start(args: argparse.Namespace) -> int:
    from custos.artifacts.errors import ArtifactVerificationError
    from custos.local.production_identity import load_production_identity, read_system_file

    try:
        profile = load_production_identity()
        from custos.engines.nautilus.local_host import run_local_papertrade
        from custos.engines.nautilus.production_preflight import prepare_production_material

        manifest = read_system_file(args.run_manifest)
        permit = read_system_file(args.permit)
        config = read_system_file(args.effective_config)
        with (
            _stop_on_signal() as stop,
            TemporaryDirectory(prefix="custos-production-start-") as temporary,
        ):
            material, toolkit = await prepare_production_material(
                profile=profile,
                manifest_bytes=manifest,
                wheel=args.strategy_wheel,
                artifact_manifest=read_system_file(args.strategy_manifest),
                bom=read_system_file(args.release_bom),
                effective_config=config,
                quarantine_parent=Path(temporary),
            )
            if stop.is_set():
                return 1
            clean = await run_local_papertrade(
                venue=profile,
                manifest_bytes=manifest,
                permit_bytes=permit,
                material=material,
                toolkit=toolkit,
                effective_config=config,
                stop_requested=stop,
                emit=lambda status: print(json.dumps({"status": status}), flush=True),
            )
        return 0 if clean else 1
    except (OSError, ValueError, RuntimeError, ImportError, ArtifactVerificationError) as error:
        print(f"local production startup refused: {type(error).__name__}", file=sys.stderr)
        return 1
