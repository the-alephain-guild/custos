"""Bind signed platform account aliases to concrete native execution configuration."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from custos.core.engine_lifecycle import EngineLifecycleBlocked
from custos.core.engine_protocol import EngineLifecycleAuthority
from custos.core.platform_process_fence import PlatformProcessLease, PlatformProcessRegistry
from custos.core.platform_process_identity import (
    PlatformAccountAliases,
    PlatformFenceError,
    PlatformProcessContext,
    canonical_platform_bytes,
    papertrade_opening_account,
    signed_account_aliases,
    specified_binance_uid,
)
from custos.core.runner_fact import RunnerStateStore
from custos.core.runtime_authority import RuntimeAuthorityError
from custos.engines.nautilus.native_runtime_artifact import (
    NativeRuntimeMeasurementError,
    measure_native_runtime_archive,
)
from custos.engines.nautilus.papertrade_platform_opening import PapertradeClosedOpening
from custos.engines.nautilus.venues import venue_for_connector
from custos.local.production_identity import (
    load_production_service_identity,
    open_production_registry,
)

if TYPE_CHECKING:
    from custos.core.runner_command_intake import VerifiedRunnerCommand


async def verify_production_papertrade_opening(
    state_store: RunnerStateStore, verified: VerifiedRunnerCommand
) -> None:
    """Check the handoff on the managed host before resolving an artifact or credential."""
    await asyncio.to_thread(_verify_papertrade_opening, state_store, verified)


def _verify_papertrade_opening(
    state_store: RunnerStateStore, verified: VerifiedRunnerCommand
) -> None:
    try:
        authority = EngineLifecycleAuthority.from_verified_command(verified)
        context = state_store.platform_process_snapshot(authority).context
        if context.command_fingerprint != verified.command_fingerprint:
            raise RuntimeAuthorityError("platform opening command changed")
        profile = load_production_service_identity()
        registry = open_production_registry(profile)
        with registry.account_guard(
            papertrade_opening_account(context), require_registered=True
        ) as guard:
            current = state_store.platform_process_snapshot(authority).context
            if current != context:
                raise RuntimeAuthorityError("platform opening command changed")
            guard.verify_platform_handoff_opening(current)
    except (OSError, ValueError, PlatformFenceError) as error:
        raise EngineLifecycleBlocked("Papertrade host handoff could not be verified") from error


def resolve_platform_account_identity(
    context: PlatformProcessContext, exec_config
) -> PlatformAccountAliases:
    """Resolve the entire alias set; a credential scope alone is not a physical identity."""
    spec = context.spec
    connector = spec["connector"]
    if connector == "papertrade":
        raise PlatformFenceError("unsupported_account_identity")
    aliases = signed_account_aliases(context)
    if context.authority.trading_mode == "sandbox":
        from nautilus_trader.adapters.sandbox import SandboxExecutionClientConfig

        if not isinstance(exec_config, SandboxExecutionClientConfig) or str(
            exec_config.venue
        ) != venue_for_connector(connector):
            raise PlatformFenceError("platform_adapter_identity_differs")
        binding = {
            "connector": connector,
            "venue": str(exec_config.venue),
            "account_id": str(exec_config.account_id),
            "account_type": str(exec_config.account_type),
        }
    elif connector in {"binance", "binance_perpetual"}:
        from nautilus_trader.adapters.binance import (
            BinanceEnvironment,
            BinanceExecutionClientConfig,
            BinanceProductType,
        )

        testnet = context.authority.trading_mode == "testnet"
        perpetual = connector == "binance_perpetual"
        # The engine's configuration names no account; the start check read it.
        if (
            not isinstance(exec_config, BinanceExecutionClientConfig)
            or exec_config.environment
            != (BinanceEnvironment.DEMO if testnet else BinanceEnvironment.LIVE)
            or exec_config.product_type
            != (BinanceProductType.USD_M if perpetual else BinanceProductType.SPOT)
        ):
            raise PlatformFenceError("platform_adapter_identity_differs")
        binding = {
            "connector": connector,
            "network": "testnet" if testnet else "mainnet",
            "product": "usdm" if perpetual else "spot",
            "account_uid": specified_binance_uid(spec),
        }
    else:
        from nautilus_trader.adapters.sodex import Market, Network, SodexExecClientConfig

        options = spec["nautilus_config"]["venue"]
        network = (
            Network.TESTNET if context.authority.trading_mode == "testnet" else Network.MAINNET
        )
        market = Market.PERPS if connector == "sodex_perpetual" else Market.SPOT
        wallet = next(alias.value for alias in aliases if alias.kind == "venue_wallet_address")
        if not isinstance(exec_config, SodexExecClientConfig):
            raise PlatformFenceError("platform_adapter_identity_differs")
        try:
            actual_wallet = exec_config.wallet_address
            actual_account = exec_config.account_id
        except AttributeError as error:
            raise PlatformFenceError("unsupported_account_identity") from error
        if (
            exec_config.network != network
            or exec_config.market != market
            or not isinstance(actual_wallet, str)
            or actual_wallet.lower() != wallet
            or actual_account != int(options["sodex_account_id"])
        ):
            raise PlatformFenceError("platform_adapter_identity_differs")
        binding = {
            "connector": connector,
            "network": str(network),
            "market": str(market),
            "wallet_address": wallet,
            "account_id": actual_account,
        }
    return PlatformAccountAliases._from_native_resolution(
        context, aliases, canonical_platform_bytes(binding)
    )


class PlatformExecutionProcessFence:
    """Acquire the registered process lease for the host's concrete account."""

    def __init__(self, registry: PlatformProcessRegistry, state_store: RunnerStateStore) -> None:
        self._registry = registry
        self._state_store = state_store

    async def claim_closed(
        self, authority: EngineLifecycleAuthority, exec_config
    ) -> PlatformProcessLease:
        snapshot = await asyncio.to_thread(self._state_store.platform_process_snapshot, authority)
        account = resolve_platform_account_identity(snapshot.context, exec_config)
        return await self._registry.claim_closed_async(self._state_store, account)

    async def open_papertrade_preparation(
        self, authority: EngineLifecycleAuthority
    ) -> PapertradeClosedOpening:
        try:
            profile = await asyncio.to_thread(load_production_service_identity)
            handoff = await asyncio.to_thread(open_production_registry, profile)
            await measure_native_runtime_archive(
                profile.nautilus.path,
                archive_sha256=profile.nautilus.sha256,
                distribution_version=profile.nautilus.version,
            )
        except (OSError, ValueError, NativeRuntimeMeasurementError) as error:
            raise PlatformFenceError("platform_handoff_account_unavailable") from error
        return PapertradeClosedOpening(self._registry, self._state_store, handoff, authority)
