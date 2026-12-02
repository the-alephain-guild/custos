"""Measure and inspect the production candidate without installing a signer or strategy."""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import importlib.metadata
import json
import re
import subprocess
import sys
import time
import zipfile
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from Crypto.Hash import keccak

from custos.artifacts.local_context import (
    LocalStrategyMaterialV1,
    bind_local_strategy_material,
    prepare_local_strategy_material,
)
from custos.artifacts.policy import ArchiveLimitsV1
from custos.core.runtime_authority import RuntimeAccountIdentity
from custos.core.toolkit_identity import RuntimeToolkitSnapshot, observe_runtime_toolkit_snapshot
from custos.engines.nautilus.account_observation import (
    NativeAccountObservation,
    account_observation,
)
from custos.engines.nautilus.local_host import (
    _account_from_factory,
    papertrade_stop_cutoff,
    wait_for_native_stop,
)
from custos.engines.nautilus.native_runtime_artifact import measure_native_runtime_archive
from custos.engines.nautilus.order_evidence import decode_document
from custos.local.manifest import parse_local_manifest
from custos.local.production_identity import (
    InstalledWheel,
    ProductionIdentity,
    open_production_registry,
    system_path,
)
from custos.local.production_vault import read_registered_session_address

_FIXED_ORIGIN = "https://exchange.papertrade.xyz"
_ACCOUNT_ID = "PAPERTRADE-001"
_CLIENT_ID = "PAPERTRADE"
_COLLATERAL_SCALE = 10**18
# AccountSnapshot fields retained by account_material in the fixed Native adapter.
_ACCOUNT_MATERIAL = (
    "address",
    "walletRevision",
    "queueRevision",
    "sessionKeys",
    "balance",
    "queued",
    "locked",
    "consumableDebt",
    "funds",
    "openPositions",
    "operations",
    "lifetime",
    "paper",
    "queueNodeCount",
)


def _sha256(path: Path) -> str:
    with system_path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def measure_installed_python_wheel(spec: InstalledWheel, distribution: str, package: str) -> None:
    """Compare installed payloads to the protected archive, including module origin."""
    archive = system_path(spec.path)
    if archive.stat().st_size > 128 * 1024 * 1024 or _sha256(archive) != spec.sha256:
        raise ValueError("production Python wheel digest or size differs")
    installed = importlib.metadata.distribution(distribution)
    if installed.version != spec.version:
        raise ValueError("production Python package version differs")
    prefix = Path(sys.prefix).resolve(strict=True)
    package_root = Path(installed.locate_file(package))
    if not package_root.is_relative_to(prefix):
        raise ValueError("production Python package is outside the isolated runtime")
    system_path(package_root, directory=True)
    module = importlib.import_module(package)
    if module.__file__ is None or Path(module.__file__) != package_root / "__init__.py":
        raise ValueError("production import resolves to another package")
    if sys.pycache_prefix is not None or any(package_root.rglob("*.pyc")):
        raise ValueError("production Python wheel requires source-only package payloads")
    with zipfile.ZipFile(archive) as wheel:
        seen: set[str] = set()
        for member in wheel.infolist():
            path = PurePosixPath(member.filename)
            if (
                path.is_absolute()
                or ".." in path.parts
                or "\\" in member.filename
                or member.filename in seen
                or member.file_size > 32 * 1024 * 1024
            ):
                raise ValueError("production wheel contains an invalid package member")
            seen.add(member.filename)
            if member.is_dir() or member.filename.endswith(".dist-info/RECORD"):
                continue
            actual = Path(installed.locate_file(member.filename))
            if not actual.is_relative_to(prefix) or actual.stat().st_size != member.file_size:
                raise ValueError("installed production wheel member path or size differs")
            with wheel.open(member) as packed:
                if _sha256(actual) != hashlib.file_digest(packed, "sha256").hexdigest():
                    raise ValueError("installed production wheel member differs")
    if f"{package}/__init__.py" not in seen:
        raise ValueError("production wheel does not contain its imported package")


def _raw_uint(value: object) -> int:
    if not isinstance(value, str) or re.fullmatch(r"0|[1-9][0-9]{0,77}", value) is None:
        raise ValueError("Papertrade public account contains an invalid amount")
    raw = int(value)
    if raw >= 2**256:
        raise ValueError("Papertrade public account amount exceeds uint256")
    return raw


def _public_wallet(wallet: str) -> dict[str, object]:
    # Both URL and method are fixed, and no authentication or signer is attached.
    if re.fullmatch(r"0x[0-9a-f]{40}", wallet) is None:
        raise ValueError("Papertrade public wallet identity is invalid")
    try:
        result = subprocess.run(
            [
                "/usr/bin/curl",
                "--disable",
                "--proto",
                "=https",
                "--request",
                "GET",
                "--max-time",
                "5",
                "--max-filesize",
                "262144",
                "--silent",
                "--fail",
                "--no-buffer",
                f"{_FIXED_ORIGIN}/state/user/live?wallet={wallet}",
            ],
            capture_output=True,
            timeout=7,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Papertrade public account read failed") from None
    if result.returncode not in (0, 28) or len(result.stdout) > 262144:
        raise ValueError("Papertrade public account read failed")
    # SSE streams usually end only at the client timeout. Ignore an incomplete line.
    for row in result.stdout.split(b"\n")[:-1]:
        if not row.startswith(b"data: {"):
            continue
        event = decode_document(row[6:].strip().decode(), maximum_bytes=262144)
        if "sessionKeys" in event:
            if not isinstance(event.get("address"), str) or str(event["address"]).lower() != wallet:
                raise ValueError("Papertrade public wallet identity differs")
            return event
    raise ValueError("Papertrade did not provide a bounded public account snapshot")


def _sessions(wallet: dict[str, object]) -> dict[str, int]:
    result: dict[str, int] = {}
    rows = wallet.get("sessionKeys")
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("Papertrade registered session list is invalid")
    for item in rows:
        if (
            not isinstance(item, list)
            or len(item) != 2
            or not isinstance(item[0], str)
            or re.fullmatch(r"0x[0-9a-fA-F]{40}", item[0]) is None
            or item[0].lower() in result
        ):
            raise ValueError("Papertrade registered session is ambiguous")
        result[item[0].lower()] = _raw_uint(item[1])
    return result


def session_covers_exit(sessions: dict[str, int], address: str, exit_until: int) -> bool:
    return sessions.get(address, 0) > exit_until


def _public_funds(wallet: dict[str, object]) -> tuple[int, int, int]:
    funds = wallet.get("funds")
    if not isinstance(funds, dict) or set(funds) != {
        "reservedBalance",
        "reservedQueued",
        "availableBalance",
        "availableQueued",
    }:
        raise ValueError("Papertrade public funds have an unexpected shape")
    reserved_balance = _raw_uint(funds["reservedBalance"])
    reserved_queued = _raw_uint(funds["reservedQueued"])
    available = _raw_uint(funds["availableBalance"])
    if available != max(0, _raw_uint(wallet.get("balance")) - reserved_balance) or _raw_uint(
        funds["availableQueued"]
    ) != max(0, _raw_uint(wallet.get("queued")) - reserved_queued):
        raise ValueError("Papertrade public available funds disagree with reservations")
    return available, reserved_balance, reserved_queued


def flat_public_account_digest(wallet: dict[str, object]) -> str | None:
    """Match the Native material digest only for the flat initial-admission case."""
    if wallet.get("openPositions") != [] or wallet.get("operations") != []:
        return None
    if any(name not in wallet for name in _ACCOUNT_MATERIAL):
        raise ValueError("Papertrade public account material is incomplete")
    _public_funds(wallet)
    material = {name: wallet[name] for name in _ACCOUNT_MATERIAL}
    material["address"] = str(wallet["address"]).lower()
    material["sessionKeys"] = [
        [address, str(expiry)] for address, expiry in _sessions(wallet).items()
    ]
    raw = json.dumps(
        material, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    ).encode()
    return "0x" + keccak.new(data=raw, digest_bits=256).hexdigest()


def _public_tip(wallet: dict[str, object], *, maximum_age: int, now: float) -> int:
    timestamp = wallet.get("indexedThroughTimestamp")
    block = wallet.get("indexedThroughBlock")
    if (
        type(block) is not int
        or not 0 < block < 2**64
        or type(timestamp) is not int
        or not 0 <= now - timestamp <= maximum_age
    ):
        raise ValueError("Papertrade public account coverage is stale or invalid")
    return block


def build_readonly_papertrade_node(
    account: RuntimeAccountIdentity, journal: Path, *, build_id: str, quiet_stdout: bool = False
):
    from nautilus_trader.adapters.papertrade import (
        PapertradeExecutionClientConfig,
    )
    from nautilus_trader.model import AccountId

    config = PapertradeExecutionClientConfig(
        AccountId(_ACCOUNT_ID),
        account.wallet_address,
        str(journal),
        build_id,
        read_only=True,
        journal_mode="initialize_new",
    )
    return _build_papertrade_account_node(config, "CUSTOS-READONLY", quiet_stdout=quiet_stdout)


def _build_papertrade_account_node(config, name: str, *, quiet_stdout: bool = False):
    from nautilus_trader.adapters.papertrade import (
        PapertradeDataClientConfig,
        PapertradeDataClientFactory,
        PapertradeExecutionClientFactory,
    )
    from nautilus_trader.common import Environment, LoggerConfig, LogLevel
    from nautilus_trader.live import LiveExecutionEngineConfig, LiveNode
    from nautilus_trader.model import TraderId

    builder = LiveNode.builder(name, TraderId("CUSTOS-001"), Environment.LIVE)
    if quiet_stdout:
        builder = builder.with_logging(LoggerConfig(stdout_level=LogLevel.OFF))
    return (
        builder.with_timeout_connection(13)
        .with_timeout_reconciliation(12)
        .with_timeout_disconnection_secs(4)
        .with_delay_post_stop_secs(0)
        .with_delay_shutdown_secs(0)
        .with_exec_engine_config(LiveExecutionEngineConfig(reconciliation=True))
        .add_data_client(None, PapertradeDataClientFactory(), PapertradeDataClientConfig())
        .add_exec_client(None, PapertradeExecutionClientFactory(), config)
        .build()
    )


async def read_papertrade_observation(
    native,
    running: asyncio.Task,
    account: RuntimeAccountIdentity,
    journal: Path,
    max_age_seconds: int,
    *,
    expected_session: str | None = None,
) -> tuple[NativeAccountObservation, dict[str, object]]:
    owner = f"{account.chain_id}:{account.exchange}:{account.wallet_address}:{_ACCOUNT_ID}"
    async with asyncio.timeout(35):
        while not running.done():
            try:
                raw = native.account_observation_json()
            except RuntimeError:
                await asyncio.sleep(0.2)
                continue
            observation = account_observation(
                raw, owner=owner, path=journal, account_id=_ACCOUNT_ID, client_id=_CLIENT_ID
            )
            if (
                observation.account_source_healthy
                and observation.reconciliation_complete
                and observation.trading_covered_block >= observation.source_block
            ):
                public = await asyncio.to_thread(_public_wallet, account.wallet_address)
                if running.done():
                    break
                age = time.time() - observation.source_timestamp
                if 0 <= age <= max_age_seconds:
                    _public_tip(public, maximum_age=max_age_seconds, now=time.time())
                    if observation.session_key_address != expected_session:
                        raise ValueError("Native account observation selected an unexpected signer")
                    return observation, public
            await asyncio.sleep(0.2)
    raise ValueError("Native node stopped before account reconciliation")


async def observe_readonly_account(
    account: RuntimeAccountIdentity,
    max_age_seconds: int,
    *,
    quiet_stdout: bool = False,
) -> tuple[NativeAccountObservation, dict[str, object]]:
    from nautilus_trader.model import ClientId

    with TemporaryDirectory(prefix="custos-readonly-papertrade-") as temporary:
        journal = Path(temporary).resolve() / "observation.redb"
        node = build_readonly_papertrade_node(
            account, journal, build_id="custos-plan43-readonly", quiet_stdout=quiet_stdout
        )
        try:
            native = node.journal_identity_probe(
                ClientId(_CLIENT_ID), require_sole_execution_client=True
            )
            handle = node.handle()
            running = asyncio.create_task(node.run_async())
            try:
                return await read_papertrade_observation(
                    native, running, account, journal, max_age_seconds
                )
            finally:
                try:
                    handle.stop()
                finally:
                    await wait_for_native_stop(running, lambda status: None)
        finally:
            node.dispose()


async def prepare_production_material(
    *,
    profile: ProductionIdentity,
    manifest_bytes: bytes,
    wheel: Path,
    artifact_manifest: bytes,
    bom: bytes,
    effective_config: bytes,
    quarantine_parent: Path,
) -> tuple[LocalStrategyMaterialV1, RuntimeToolkitSnapshot]:
    """Measure the protected runtime before preparing strategy material."""
    for spec, distribution, package in (
        (profile.runner, "custos-runner", "custos"),
        (profile.toolkit_base, "custos-strategy-toolkit", "custos_toolkit"),
        (profile.toolkit_nautilus, "custos-strategy-toolkit-nautilus", "custos_toolkit_nautilus"),
    ):
        measure_installed_python_wheel(spec, distribution, package)
    engine = profile.nautilus
    await measure_native_runtime_archive(
        system_path(engine.path),
        archive_sha256=engine.sha256,
        distribution_version=engine.version,
    )
    manifest = parse_local_manifest(manifest_bytes)
    toolkit = observe_runtime_toolkit_snapshot(system_path(profile.toolkit_identity))
    if toolkit.identity.nautilus_wheel_sha256 != profile.toolkit_nautilus.sha256:
        raise ValueError("measured toolkit wheel differs from production trust identity")
    material = prepare_local_strategy_material(
        wheel_path=system_path(wheel),
        manifest_bytes=artifact_manifest,
        artifact_ref=manifest.artifact,
        release_bom_bytes=bom,
        quarantine_parent=quarantine_parent,
        limits=ArchiveLimitsV1(),
    )
    bind_local_strategy_material(
        material=material,
        run=manifest,
        effective_config_bytes=effective_config,
        toolkit=toolkit,
    )
    return material, toolkit


async def preflight_production(
    *,
    profile: ProductionIdentity,
    manifest_bytes: bytes,
    permit_bytes: bytes,
    wheel: Path,
    artifact_manifest: bytes,
    bom: bytes,
    effective_config: bytes,
) -> dict[str, object]:
    """Run only local verification and confirmed account reads; no order entry exists here."""
    from nautilus_trader.adapters.papertrade import PapertradeExecutionClientFactory

    registry = open_production_registry(profile)
    authenticator = profile.authenticator()
    manifest = parse_local_manifest(manifest_bytes)
    identity = _account_from_factory(PapertradeExecutionClientFactory(), manifest.account)
    authenticator.inspect_permit(
        manifest_bytes=manifest_bytes,
        signed_permit_bytes=permit_bytes,
        account=identity,
        control_registry_id=registry.registry_id,
        now=datetime.now(UTC),
    )
    with TemporaryDirectory(prefix="custos-production-preflight-") as quarantine:
        await prepare_production_material(
            profile=profile,
            manifest_bytes=manifest_bytes,
            wheel=wheel,
            artifact_manifest=artifact_manifest,
            bom=bom,
            effective_config=effective_config,
            quarantine_parent=Path(quarantine),
        )
    with registry.account_guard(identity) as guard:
        prepared, recovering = authenticator.prepare_run(
            registry=registry,
            guard=guard,
            account=identity,
            run_id=manifest.run_id,
            manifest_bytes=manifest_bytes,
            signed_permit_bytes=permit_bytes,
            now=datetime.now(UTC),
        )
        session = read_registered_session_address(profile, manifest)
        account, public = await observe_readonly_account(
            identity, manifest.data_policy.max_account_age_seconds
        )
        guard.require_current(prepared.checkpoint)
        current = authenticator.verify(
            manifest_bytes=manifest_bytes,
            signed_permit_bytes=permit_bytes,
            account=identity,
            control_registry_id=registry.registry_id,
            checkpoint=prepared.checkpoint,
            now=datetime.now(UTC),
        )
    window = current.execution_window
    cutoff = papertrade_stop_cutoff(
        window.risk_increase_until,
        window.exit_until,
        manifest.stop_policy.confirmation_timeout_seconds,
    )
    sessions = _sessions(public)
    available_raw, reserved_balance, reserved_queued = _public_funds(public)
    now = time.time()
    public_block = _public_tip(
        public, maximum_age=manifest.data_policy.max_account_age_seconds, now=now
    )
    material_matches = (
        flat_public_account_digest(public) == account.account_material_keccak256
        and 0 <= now - account.source_timestamp <= manifest.data_policy.max_account_age_seconds
    )
    available = Fraction(available_raw, _COLLATERAL_SCALE)
    funded = available >= Fraction(Decimal(manifest.limits.max_order_margin_usd))
    clean = not (
        account.positions
        or account.pending_client_order_ids
        or account.venue_operation_intent_ids
        or account.locked_raw
        or account.queued_raw
        or account.consumable_debt_raw
        or reserved_balance
        or reserved_queued
    )
    protected_session = session_covers_exit(sessions, session, window.exit_until)
    permits_exit = cutoff > now
    return {
        "status": "production_readonly_checked",
        "manifest_sha256": manifest.digest,
        "native_source_block": account.source_block,
        "public_source_block": public_block,
        "flat_account_material_matches": material_matches,
        "available_balance_raw": available_raw,
        "flat_and_resolved": clean and material_matches,
        "funded_for_one_order": funded,
        "session_covers_exit": protected_session,
        "permit_has_exit_reserve": permits_exit,
        "registered_recovery_required": recovering,
        "account_preconditions_passed": (
            not recovering
            and material_matches
            and clean
            and funded
            and protected_session
            and permits_exit
        ),
        "execution_enabled": False,
    }
