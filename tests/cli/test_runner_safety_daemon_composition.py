from __future__ import annotations

import asyncio
import base64
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from custos.artifacts.release_resolver import (
    CrucibleStrategyReleaseArtifactResolverV1,
    StrategyReleaseResolutionUnavailable,
    UnavailableStrategyReleaseArtifactResolverV1,
)
from custos.cli._daemon import (
    _build_runner_safety_boundary_factory,
    _build_strategy_release_runtime,
    _run_signed_safety_supervision,
    _synchronize_runner_safety_policies,
)
from custos.core.engine_protocol import EngineDependencyUnavailable, EngineStatus
from custos.core.fallback_breaker import FallbackBreakerConfig
from custos.core.runner_fact import RunnerPolicyCommitResult, RunnerPolicyIdentityDecision

POLICY_ID = UUID("22222222-2222-4222-8222-222222222222")
DEPLOYMENT_INSTANCE_ID = UUID("11111111-1111-4111-8111-111111111111")


class _Resolver:
    def __init__(self, *, policy_id=POLICY_ID, owner_policy: bool = True) -> None:
        self.policy_id = policy_id
        self.owner_policy = owner_policy
        self.modes: list[str] = []

    async def resolve(self, trading_mode: str):
        self.modes.append(trading_mode)
        return SimpleNamespace(
            policy_id=self.policy_id,
            owner_policy=self.owner_policy,
            breaker=FallbackBreakerConfig(
                max_notional=Decimal("100"),
                max_drawdown_pct=Decimal("10"),
            ),
        )


@pytest.mark.asyncio
async def test_policy_bootstrap_records_each_mode_and_uses_commit_decision() -> None:
    verified = SimpleNamespace(
        policy=SimpleNamespace(policy_id=POLICY_ID, revision=1),
    )

    class Authority:
        async def resolve_current(self, trading_mode: str):
            assert trading_mode == "sandbox"
            return verified

    class Store:
        def __init__(self) -> None:
            self.recorded: list[object] = []

        async def record_verified_runner_safety_policy(self, value: object):
            self.recorded.append(value)
            return RunnerPolicyCommitResult(
                decision=RunnerPolicyIdentityDecision.NEWER,
                committed=True,
                policy_id=POLICY_ID,
                policy_digest="a" * 64,
            )

    store = Store()
    await _synchronize_runner_safety_policies(
        authority=Authority(),
        state_store=store,
        trading_modes=["sandbox"],
    )
    assert store.recorded == [verified]


@pytest.mark.asyncio
async def test_boundary_factory_uses_durable_owner_policy_identity() -> None:
    store = _EmptyBreakerStore()
    resolver = _Resolver()
    boundaries = {}
    factory = _build_runner_safety_boundary_factory(
        state_store=store,
        safety_policy_resolver=resolver,
        boundaries=boundaries,
    )

    boundary = await factory(
        {
            "deployment_instance_id": str(DEPLOYMENT_INSTANCE_ID),
            "deployment_spec_id": "33333333-3333-4333-8333-333333333333",
            "deployment_spec_digest": "a" * 64,
            "generation": 1,
            "trading_mode": "testnet",
        }
    )

    assert resolver.modes == ["testnet"]
    assert boundary.policy_id == POLICY_ID
    assert boundary.fallback_breaker.config.max_notional == Decimal("100")
    assert (await boundary.exposure_snapshot()).policy_id == POLICY_ID
    assert store.exposure_requests == [POLICY_ID]
    assert boundaries[str(DEPLOYMENT_INSTANCE_ID)] is boundary

    boundary.fallback_breaker.fail_closed("fixture_generation_trip")
    replacement = await factory(
        {
            "deployment_instance_id": str(DEPLOYMENT_INSTANCE_ID),
            "deployment_spec_id": "33333333-3333-4333-8333-333333333333",
            "deployment_spec_digest": "a" * 64,
            "generation": 1,
            "trading_mode": "testnet",
        }
    )
    assert replacement is not boundary
    assert replacement.fallback_breaker is boundary.fallback_breaker
    assert replacement.fallback_breaker.frozen is True


class _EmptyBreakerStore:
    """A store that has never recorded breaker state, and forgets what it is told.

    The factory now reads durable breaker state before handing out a boundary, so
    ``object()`` no longer stands in for "the store is not involved". Tests that
    care about durability use a real store instead
    (``tests/test_a_freeze_must_outlive_the_process.py``).
    """

    def __init__(self) -> None:
        self.recorded: list[tuple] = []
        self.exposure_requests: list[UUID] = []

    async def load_runner_exposure(self, policy_id):
        self.exposure_requests.append(policy_id)
        return SimpleNamespace(
            policy_id=policy_id,
            open_exposure=Decimal("0"),
            reserved_notional=Decimal("0"),
            total_exposure=Decimal("0"),
            max_total_notional=Decimal("100"),
            within_policy=True,
            source_digest=None,
        )

    def load_breaker_state_sync(self, _deployment_instance_id):
        return None

    def record_breaker_state_sync(self, **state) -> None:
        self.recorded.append(tuple(sorted(state.items())))


@pytest.mark.asyncio
async def test_signed_safety_supervision_trips_the_order_boundary_breaker() -> None:
    stop = asyncio.Event()
    boundary = await _build_runner_safety_boundary_factory(
        state_store=_EmptyBreakerStore(),
        safety_policy_resolver=_Resolver(),
    )(
        {
            "deployment_instance_id": str(DEPLOYMENT_INSTANCE_ID),
            "deployment_spec_id": "33333333-3333-4333-8333-333333333333",
            "deployment_spec_digest": "a" * 64,
            "generation": 1,
            "trading_mode": "sandbox",
        }
    )

    class Host:
        def __init__(self) -> None:
            self.flattened: list[str] = []

        def runner_fact_deployments(self):
            return (SimpleNamespace(deployment_instance_id=str(DEPLOYMENT_INSTANCE_ID)),)

        async def get_engine_status(self, deployment_instance_id: str):
            stop.set()
            return EngineStatus(
                phase="running",
                position_count=1,
                order_count=0,
                open_notional=Decimal("50"),
                peak_equity=Decimal("1000"),
                current_equity=Decimal("500"),
                drawdown_pct=Decimal("50"),
                reliable=True,
            )

        async def flatten_positions(self, deployment_instance_id: str, reason: str):
            self.flattened.append(f"{deployment_instance_id}:{reason}")

    host = Host()
    await _run_signed_safety_supervision(
        stop,
        host=host,
        boundaries={str(DEPLOYMENT_INSTANCE_ID): boundary},
        interval_secs=0.001,
    )

    assert boundary.fallback_breaker.frozen is True
    assert host.flattened == [f"{DEPLOYMENT_INSTANCE_ID}:drawdown_breach"]


@pytest.mark.asyncio
async def test_boundary_factory_fails_closed_without_owner_policy() -> None:
    factory = _build_runner_safety_boundary_factory(
        state_store=_EmptyBreakerStore(),
        safety_policy_resolver=_Resolver(policy_id=None, owner_policy=False),
    )

    with pytest.raises(EngineDependencyUnavailable, match="verified owner policy"):
        await factory(
            {
                "deployment_instance_id": str(DEPLOYMENT_INSTANCE_ID),
                "deployment_spec_id": "33333333-3333-4333-8333-333333333333",
                "deployment_spec_digest": "a" * 64,
                "generation": 1,
                "trading_mode": "sandbox",
            }
        )


@pytest.mark.asyncio
async def test_uncomposed_strategy_release_authority_fails_closed() -> None:
    resolver = UnavailableStrategyReleaseArtifactResolverV1()

    with pytest.raises(StrategyReleaseResolutionUnavailable, match="not composed"):
        await resolver.resolve(object())


def _artifact_args(tmp_path: Path, **overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "artifact_release_policy_envelope": None,
        "artifact_release_policy_key_id": "",
        "artifact_release_policy_public_key": None,
        "artifact_sigstore_trusted_root": None,
        "artifact_registry": "ghcr.io",
        "artifact_registry_username": "",
        "artifact_registry_token": "",
        "artifact_cache_dir": tmp_path / "cache",
        "artifact_quarantine_dir": tmp_path / "quarantine",
        "artifact_activation_dir": tmp_path / "activations",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_strategy_release_runtime_remains_uncomposed_without_any_trust_input(
    tmp_path: Path,
) -> None:
    resolver, runtime = _build_strategy_release_runtime(
        args=_artifact_args(tmp_path),
        state_store=object(),
        material_authority=object(),
    )

    assert isinstance(resolver, UnavailableStrategyReleaseArtifactResolverV1)
    assert runtime is None


def test_strategy_release_runtime_rejects_partial_trust_configuration(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match="configuration is incomplete"):
        _build_strategy_release_runtime(
            args=_artifact_args(
                tmp_path,
                artifact_release_policy_key_id="release-policy-key",
            ),
            state_store=object(),
            material_authority=object(),
        )


def test_strategy_release_runtime_composes_only_with_complete_local_trust(
    tmp_path: Path,
) -> None:
    envelope = tmp_path / "release-policy.json"
    public_key = tmp_path / "release-policy.pub"
    trusted_root = tmp_path / "sigstore-trusted-root.json"
    envelope.write_bytes(b"{}")
    public_key.write_text(base64.b64encode(bytes(range(32))).decode("ascii"), encoding="ascii")
    trusted_root.write_bytes(b"{}")

    resolver, runtime = _build_strategy_release_runtime(
        args=_artifact_args(
            tmp_path,
            artifact_release_policy_envelope=envelope,
            artifact_release_policy_key_id="release-policy-key",
            artifact_release_policy_public_key=public_key,
            artifact_sigstore_trusted_root=trusted_root,
        ),
        state_store=object(),
        material_authority=object(),
    )

    assert isinstance(resolver, CrucibleStrategyReleaseArtifactResolverV1)
    assert runtime is not None
    assert runtime.capability_ready is True


def test_the_nautilus_engine_composes_only_with_a_host_that_names_its_node_holder() -> None:
    from custos.cli._daemon import _engine_node_capacity
    from custos.engines.nautilus.host import NtTradingNodeHost

    host = NtTradingNodeHost()

    assert _engine_node_capacity("nautilus", host) is host
    with pytest.raises(RuntimeError, match="does not report which instance holds its node"):
        _engine_node_capacity("nautilus", object())


def test_the_sandbox_simulator_has_no_one_node_limit() -> None:
    from custos.cli._daemon import _engine_node_capacity
    from custos.engines.nautilus.host import SandboxSimulationHost

    assert _engine_node_capacity("sandbox-sim", SandboxSimulationHost()) is None


def test_the_sandbox_simulator_composes_no_venue_credential_reading() -> None:
    from custos.cli._daemon import _venue_credential_restrictions

    assert _venue_credential_restrictions("sandbox-sim") is None


def test_the_nautilus_engine_reads_credentials_through_the_operator_proxy(monkeypatch) -> None:
    import custos.engines.nautilus.binance_key_restrictions as restrictions
    from custos.cli._daemon import _venue_credential_restrictions

    seen: list[object] = []

    def factory(*, proxy):
        seen.append(proxy)
        return "check"

    monkeypatch.setattr(restrictions, "binance_credential_restrictions_check", factory)
    monkeypatch.setenv("CUSTOS_VENUE_PROXY_URL", "http://user:pass@proxy.example:3128")

    assert _venue_credential_restrictions("nautilus") == "check"
    (proxy,) = seen
    assert proxy.url == "http://user:pass@proxy.example:3128"

    monkeypatch.delenv("CUSTOS_VENUE_PROXY_URL")
    _venue_credential_restrictions("nautilus")
    assert seen[-1] is None


def test_an_unusable_venue_proxy_stops_the_credential_reading_composition(monkeypatch) -> None:
    from custos.cli._daemon import _venue_credential_restrictions

    monkeypatch.setenv("CUSTOS_VENUE_PROXY_URL", "socks5://proxy.example:1080")

    with pytest.raises(SystemExit, match="CUSTOS_VENUE_PROXY_URL"):
        _venue_credential_restrictions("nautilus")


def test_the_daemon_lifecycle_is_composed_with_the_venue_credential_reading() -> None:
    import ast
    import inspect

    import custos.cli._daemon as daemon

    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(daemon)))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "EngineLifecycleSupervisor"
    ]

    assert calls, "the daemon no longer builds an engine lifecycle supervisor"
    for call in calls:
        (keyword,) = [k for k in call.keywords if k.arg == "venue_credential_restrictions"]
        assert isinstance(keyword.value, ast.Call)
        assert keyword.value.func.id == "_venue_credential_restrictions"
