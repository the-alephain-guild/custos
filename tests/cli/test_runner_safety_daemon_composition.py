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
        policy=SimpleNamespace(policy_id=POLICY_ID, revision=1, trading_mode="sandbox"),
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


@pytest.mark.asyncio
async def test_only_the_same_instance_inherits_an_unrecorded_emergency_hold() -> None:
    factory = _build_runner_safety_boundary_factory(
        state_store=_EmptyBreakerStore(), safety_policy_resolver=_Resolver(), boundaries={}
    )
    spec = {
        "deployment_instance_id": str(DEPLOYMENT_INSTANCE_ID),
        "deployment_spec_id": "33333333-3333-4333-8333-333333333333",
        "deployment_spec_digest": "a" * 64,
        "generation": 1,
        "trading_mode": "live",
    }
    first = await factory(spec)
    hold = UUID("44444444-4444-4444-8444-444444444444")
    first.enter_reduce_only(hold)
    other = await factory(
        {**spec, "deployment_instance_id": "55555555-5555-4555-8555-555555555555"}
    )
    assert other.reduce_only is None
    replacement = await factory(spec)
    assert replacement is not first
    assert replacement.reduce_only == hold
    replacement.leave_reduce_only(hold)
    assert (await factory(spec)).reduce_only is None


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

    assert _venue_credential_restrictions("sandbox-sim", None) is None


def test_the_nautilus_engine_reads_credentials_through_the_given_proxy(monkeypatch) -> None:
    import custos.engines.nautilus.binance_key_restrictions as restrictions
    from custos.cli._daemon import _venue_credential_restrictions
    from custos.core.venue_proxy import VenueProxy

    seen: list[object] = []

    def factory(*, proxy):
        seen.append(proxy)
        return "check"

    monkeypatch.setattr(restrictions, "binance_credential_restrictions_check", factory)
    proxy = VenueProxy.parse("http://user:pass@proxy.example:3128")

    assert _venue_credential_restrictions("nautilus", proxy) == "check"
    assert _venue_credential_restrictions("nautilus", None) == "check"
    assert seen == [proxy, None]


def test_the_daemon_reads_the_venue_proxy_from_the_mapping_it_is_given(monkeypatch) -> None:
    from custos.cli._daemon import _daemon_venue_proxy

    monkeypatch.setenv("CUSTOS_VENUE_PROXY_URL", "http://other.example:3128")

    proxy = _daemon_venue_proxy(
        {"CUSTOS_VENUE_PROXY_URL": "http://proxy.example:3128"},
        engine="nautilus",
        live_enabled=True,
    )

    assert proxy is not None and proxy.redacted == "http://proxy.example:3128"
    assert _daemon_venue_proxy({}, engine="sandbox-sim", live_enabled=True) is None


@pytest.mark.parametrize("value", ["socks5://proxy.example:1080", "https://proxy.example:8443"])
def test_an_unusable_venue_proxy_stops_the_daemon(value: str) -> None:
    from custos.cli._daemon import _daemon_venue_proxy

    with pytest.raises(SystemExit, match="CUSTOS_VENUE_PROXY_URL"):
        _daemon_venue_proxy(
            {"CUSTOS_VENUE_PROXY_URL": value}, engine="nautilus", live_enabled=False
        )


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "http_proxy", "ALL_PROXY", "NO_PROXY"])
def test_a_live_daemon_refuses_a_process_wide_proxy_variable(name: str) -> None:
    from custos.cli._daemon import _daemon_venue_proxy

    environ = {name: "http://alice:proxy-secret@elsewhere.example:3128"}

    with pytest.raises(SystemExit) as raised:
        _daemon_venue_proxy(environ, engine="nautilus", live_enabled=True)

    assert name.lower() in str(raised.value)
    assert "proxy-secret" not in str(raised.value)


def test_a_daemon_without_live_keeps_a_process_wide_proxy_variable() -> None:
    from custos.cli._daemon import _daemon_venue_proxy

    environ = {"HTTPS_PROXY": "http://elsewhere.example:3128", "NO_PROXY": "*"}

    assert _daemon_venue_proxy(environ, engine="nautilus", live_enabled=False) is None


class _LifecycleStoreForDaemon:
    async def load_released_generation(self, _instance) -> None:
        return None

    def __init__(self) -> None:
        from custos.core.engine_lifecycle import EngineLifecycleDurableState

        self.events: list[str] = []
        self.state = EngineLifecycleDurableState(
            desired_status="pending",
            applied_generation=None,
            applied_command_fingerprint=None,
            engine_handle=None,
            observed_status=None,
            restart_count=0,
            quarantine_reason=None,
        )

    async def load_engine_lifecycle_state(self, verified):
        self.events.append("load_state")
        return self.state


class _LiveCapableHost:
    def __init__(self) -> None:
        self.events: list[str] = []

    def supports_trading_mode(self, mode: str) -> bool:
        return True

    def supports_venue(self, venue: str, mode: str) -> bool:
        return True

    async def deploy(self, spec, credential, artifact) -> str:
        self.events.append("deploy")
        return "handle"

    async def stop(self, deployment_instance_id: str) -> None:
        self.events.append("stop")


def _live_verified():
    command = SimpleNamespace(
        deployment_instance_id=DEPLOYMENT_INSTANCE_ID,
        deployment_spec_id=POLICY_ID,
        deployment_spec_digest="d" * 64,
        generation=1,
        trading_mode="live",
        lifecycle_state="running",
    )
    return SimpleNamespace(command=command, command_fingerprint="f" * 64)


@pytest.mark.parametrize(
    ("engine", "connector", "credential", "reason_code"),
    [
        (
            "nautilus",
            "binance",
            {"permission_scope": "trade_no_withdraw", "api_key": "k", "api_secret": "s"},
            "venue_credential_rejected:binance_spot_key_restrictions_unjudged",
        ),
        (
            "nautilus",
            "binance_perpetual",
            {"permission_scope": "trade_no_withdraw"},
            "venue_credential_rejected:binance_credential_incomplete",
        ),
        (
            "sandbox-sim",
            "binance_perpetual",
            {"permission_scope": "trade_no_withdraw", "api_key": "k", "api_secret": "s"},
            "venue_credential_rejected:venue_credential_check_not_composed",
        ),
    ],
)
def test_the_daemon_lifecycle_refuses_a_live_start_without_a_passing_reading(
    engine: str, connector: str, credential: dict, reason_code: str
) -> None:
    from custos.cli._daemon import _build_engine_lifecycle
    from custos.core.engine_lifecycle import EngineLifecycleRefused
    from tests.live_admission_fixture import Admitting

    store = _LifecycleStoreForDaemon()
    host = _LiveCapableHost()
    lifecycle = _build_engine_lifecycle(
        engine=engine,
        host=host,
        state_store=store,
        live_admission=Admitting(),
        venue_proxy=None,
    )

    with pytest.raises(EngineLifecycleRefused) as caught:
        asyncio.run(
            lifecycle.apply(
                delivery_id="daemon-live",
                verified=_live_verified(),
                runtime_spec={
                    "trading_mode": "live",
                    "connector": connector,
                    "promotion_id": "promotion-1",
                    "promotion_evidence_digest": "c" * 64,
                },
                credential=credential,
                artifact=SimpleNamespace(activation_id="activation-1", strategy=object()),
            )
        )

    assert caught.value.reason_code == reason_code
    assert host.events == []
    assert store.events == ["load_state"]


def test_the_daemon_composes_one_proxy_and_one_lifecycle_through_the_helpers() -> None:
    import ast
    import inspect

    import custos.cli._daemon as daemon

    tree = ast.parse(inspect.getsource(daemon))

    def calls(name: str) -> list[ast.Call]:
        return [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == name
        ]

    supervisors = calls("EngineLifecycleSupervisor")
    assert len(supervisors) == 1, "the daemon builds its lifecycle in one place"
    (keyword,) = [k for k in supervisors[0].keywords if k.arg == "venue_credential_restrictions"]
    assert isinstance(keyword.value, ast.Call)
    assert keyword.value.func.id == "_venue_credential_restrictions"
    # run_daemon composes the host and the lifecycle through the one helper the
    # behaviour tests below drive, handing it the process environment and the
    # live admission it decided on, not a value of its own.
    (composed,) = calls("_compose_host_and_lifecycle")
    arguments = {k.arg: k.value for k in composed.keywords}
    assert ast.unparse(arguments["environ"]) == "os.environ"
    assert ast.unparse(arguments["live_admission"]) == "live_admission"
    assert len(calls("_build_engine_lifecycle")) == 1
    assert len(calls("_daemon_venue_proxy")) == 1


class _RecordingHost(_LiveCapableHost):
    pass


def _compose(monkeypatch, environ: dict, *, live: bool, **host_options):
    import custos.cli._daemon as daemon
    import custos.engines.nautilus.binance_key_restrictions as restrictions

    seen: dict[str, object] = {}
    real_check = restrictions.binance_credential_restrictions_check

    def build_host(args, **options):
        seen["host_proxy"] = options["venue_proxy"]
        seen["host_options"] = options
        return _RecordingHost()

    def check_factory(*, proxy):
        seen["reading_proxy"] = proxy
        return real_check(proxy=proxy)

    monkeypatch.setattr(daemon, "_build_host", build_host)
    monkeypatch.setattr(restrictions, "binance_credential_restrictions_check", check_factory)
    host, lifecycle = daemon._compose_host_and_lifecycle(
        SimpleNamespace(engine="nautilus"),
        environ=environ,
        live_admission=SimpleNamespace(decision=SimpleNamespace(accepted=live)),
        state_store=_LifecycleStoreForDaemon(),
        fact_emitter="emitter",
        **host_options,
    )
    return host, lifecycle, seen


def test_a_released_deployment_is_settled_through_the_same_proxy(monkeypatch) -> None:
    from custos.engines.nautilus import binance_position_takeover, binance_rest

    built: list[dict[str, object]] = []
    client = binance_rest.BinanceRestClient

    def rest_client(**options: object) -> object:
        built.append(options)
        return client(**options)

    monkeypatch.setattr(binance_rest, "BinanceRestClient", rest_client)
    host, lifecycle, seen = _compose(
        monkeypatch,
        {"CUSTOS_VENUE_PROXY_URL": "http://proxy.example:3128"},
        live=True,
        capability_receipt=SimpleNamespace(binding_status="validated", capability_manifest={}),
    )
    takeover = lifecycle._position_takeover
    assert type(takeover) is binance_position_takeover.BinancePositionTakeover
    assert takeover._store is lifecycle._store
    assert takeover._emitter == "emitter"
    assert takeover._host is host
    assert takeover._continue_release.keywords == {
        "host": host,
        "state_store": lifecycle._store,
        "manifest": {},
    }
    credential = {"api_key": "key", "api_secret": "secret"}
    takeover._reader_for("live", credential)
    assert built[0]["proxy"] is seen["host_proxy"]
    assert (built[0]["trading_mode"], built[0]["credential"]) == ("live", credential)


def test_without_an_identity_to_sign_as_no_released_deployment_goes_on(monkeypatch) -> None:
    _, lifecycle, _ = _compose(monkeypatch, {}, live=True)
    assert lifecycle._position_takeover is None


def test_the_host_and_the_reading_take_the_one_proxy_the_daemon_read(monkeypatch) -> None:
    host, lifecycle, seen = _compose(
        monkeypatch,
        {"CUSTOS_VENUE_PROXY_URL": "http://proxy.example:3128"},
        live=True,
    )

    assert seen["host_proxy"] is not None
    assert seen["host_proxy"] is seen["reading_proxy"]
    assert seen["host_proxy"].redacted == "http://proxy.example:3128"
    assert seen["host_options"]["fact_emitter"] == "emitter"
    assert lifecycle._engine is host


def test_a_composition_without_a_venue_proxy_connects_both_direct(monkeypatch) -> None:
    _, _, seen = _compose(monkeypatch, {}, live=True)

    assert seen["host_proxy"] is None
    assert seen["reading_proxy"] is None


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "no_proxy"])
def test_a_live_composition_refuses_a_process_wide_proxy_variable(monkeypatch, name) -> None:
    with pytest.raises(SystemExit, match=name.lower()):
        _compose(monkeypatch, {name: "http://elsewhere.example:3128"}, live=True)


def test_a_composition_without_live_keeps_process_wide_proxy_variables(monkeypatch) -> None:
    _, lifecycle, _ = _compose(
        monkeypatch, {"HTTPS_PROXY": "http://elsewhere.example:3128"}, live=False
    )

    assert lifecycle._live_admission.decision.accepted is False


def test_a_live_composition_hands_its_admission_to_the_lifecycle(monkeypatch) -> None:
    _, lifecycle, _ = _compose(monkeypatch, {}, live=True)

    assert lifecycle._live_admission.decision.accepted is True
