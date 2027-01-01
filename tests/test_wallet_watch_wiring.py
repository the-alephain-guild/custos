"""The runner's host and daemon hand a followed wallet to the state store and the reports."""

from __future__ import annotations

import ast
import inspect
import textwrap
from datetime import timedelta
from decimal import Decimal
from functools import partial
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from custos.cli import _daemon
from custos.core.ledger_progress import BalanceTrail, WalletReading, WalletTrail
from custos.engines.nautilus import host as nautilus_host
from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerSource
from tests.test_nt_trading_node_host import (
    FakeLiveNodeType,
    _credential,
    _fact_host,
    _fact_spec,
)
from tests.test_okx_ledger_normal import END, START, owned_normal_fixture

KEPT = WalletTrail("42", BalanceTrail(1, {"USDT": WalletReading(Decimal("5"), 9, 10)}))


@pytest.mark.parametrize("uid", ["42", None])
async def test_a_binance_deployment_is_followed_from_its_own_kept_balance(monkeypatch, uid) -> None:
    monkeypatch.setattr(nautilus_host, "LiveNode", FakeLiveNodeType)
    host, _receipt = _fact_host()
    spec = _fact_spec("facts-wallet", "binance_perpetual") | {"trading_mode": "testnet"}
    if uid is not None:
        spec["nautilus_config"] = {
            **(spec.get("nautilus_config") or {}),
            "venue": {"binance_uid": uid},
        }
    asked = []

    def load(instance, account):
        asked.append((instance, account))
        return KEPT

    host._state_store = SimpleNamespace(load_wallet_trail_sync=load)
    authority = nautilus_host.EngineLifecycleAuthority.from_spec(spec)
    identity = nautilus_host._deployment_identity(spec, authority)
    context = host._build_runner_fact_context(spec, _credential(), identity)
    instance = spec["deployment_instance_id"]
    host._runner_fact_contexts[instance] = context

    def observe(_source, kept):
        return kept

    monkeypatch.setattr("custos.engines.nautilus.binance_ledger.observe_wallet", observe)
    assert isinstance(context[1], BinanceVenueLedgerSource)
    assert context[0].wallet_account_missing is (uid is None)
    seen = await host.runner_fact_wallet(instance)
    if uid is None:
        assert (seen, asked) == (None, [])
    else:
        assert (seen, asked) == (KEPT.trail, [(UUID(instance), "42")])


async def test_other_deployments_have_no_wallet_to_watch() -> None:
    host, _receipt = _fact_host()
    assert await host.runner_fact_wallet("nobody") is None
    host._runner_fact_contexts["sandbox"] = (object(), None)
    assert await host.runner_fact_wallet("sandbox") is None
    host._runner_fact_contexts["okx"] = (object(), SimpleNamespace())
    assert await host.runner_fact_wallet("okx") is None


def test_a_wallet_report_goes_to_the_signed_log_of_its_deployment(monkeypatch) -> None:
    host, _receipt = _fact_host()
    said = []
    authority = SimpleNamespace(deployment_instance_id=uuid4())
    host._runner_fact_contexts["one"] = (SimpleNamespace(authority=authority), None)
    logs = SimpleNamespace(emit_sync=lambda signer, **report: said.append((signer, report)))
    monkeypatch.setattr(host, "_runtime_log", lambda: logs)
    host.sign_runner_report("one", level="ERROR", message="m")
    host.sign_runner_report("other", level="ERROR", message="m")
    assert said == [
        (
            authority,
            {"correlation_id": authority.deployment_instance_id, "level": "ERROR", "message": "m"},
        )
    ]


async def test_an_owned_venue_period_is_kept_with_its_facts_too(tmp_path) -> None:
    fixture = await owned_normal_fixture(tmp_path / "runner.sqlite3")
    instance, generation = (
        fixture.authority.deployment_instance_id,
        fixture.authority.generation,
    )
    load = partial(fixture.store.load_reported_through, instance)
    fixture.loop._progress = fixture.store
    assert await load(generation) is None
    assert await fixture.loop._close_reconciliation_period(fixture.deployment, START, END)
    assert await fixture.outbox.pending()
    assert await load(generation) == END
    assert await load(generation + 1) is None


def test_an_older_generation_does_not_take_the_period_back(tmp_path) -> None:
    from custos.core.ledger_progress import load_reported_through, record_reported_through
    from custos.core.runner_fact import RunnerFactOutbox

    instance = uuid4()
    outbox = RunnerFactOutbox(tmp_path / "state.sqlite3")
    with outbox.scoped_connection(write=True) as connection:
        record_reported_through(connection, instance, 2, END)
        record_reported_through(connection, instance, 1, END + timedelta(days=1))
        assert load_reported_through(connection, instance, 2) == END
        assert load_reported_through(connection, instance, 1) is None


def test_the_daemon_keeps_the_progress_and_runs_the_watch() -> None:
    """Each session must publish the running wallet task's own observations."""
    wrapper = ast.parse(textwrap.dedent(inspect.getsource(_daemon.run_daemon)))
    assert any(
        isinstance(node, ast.Call) and ast.unparse(node.func) == "_run_session"
        for node in ast.walk(wrapper)
    )
    tree = ast.parse(textwrap.dedent(inspect.getsource(_daemon._run_session)))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    (loop,) = [call for call in calls if ast.unparse(call.func) == "RunnerFactProductionLoop"]
    assert {word.arg: ast.unparse(word.value) for word in loop.keywords}["progress"] == (
        "state_store"
    )
    started = [
        ast.unparse(call.args[0])
        for call in calls
        if ast.unparse(call.func).endswith("create_task")
    ]
    assert "fact_production.run_wallet_watch(stop)" in started
    (health,) = [call for call in calls if ast.unparse(call.func) == "_publish_runtime_readiness"]
    assert {word.arg: ast.unparse(word.value) for word in health.keywords}["fact_production"] == (
        "fact_production"
    )


@pytest.mark.parametrize(
    ("status", "code", "reason"),
    [
        (401, -2015, "credential_refused"),
        (400, -2014, "credential_refused"),
        (400, -1022, "credential_refused"),
        (451, None, "venue_refused"),
        (418, None, "venue_refused"),
        (429, -2015, None),
        (500, None, None),
        (503, -2015, None),
        (408, -1022, None),
    ],
)
async def test_wallet_http_classification_keeps_the_response_private(status, code, reason):
    import json
    from io import BytesIO
    from urllib.error import HTTPError

    from custos.core.wallet_watch import WalletReadRefused
    from custos.engines.nautilus.binance_ledger import BinanceVenueLedgerError

    def refused(request, **kwargs):
        body = json.dumps({"code": code, "msg": "secret details"}).encode()
        raise HTTPError(request.full_url, status, "refused", {}, BytesIO(body))

    source = BinanceVenueLedgerSource(
        spec={
            "trading_mode": "live",
            "connector": "binance_perpetual",
            "pairs": ["BTC-USDT"],
            "nautilus_config": {"venue": {"binance_uid": "12345"}},
        },
        credential={"api_key": "fake", "api_secret": "fake"},
    )
    source._opener = SimpleNamespace(open=refused)
    assert source.follow_wallet(lambda _account: None)
    if reason is None:
        with pytest.raises(BinanceVenueLedgerError):
            await source.observe_wallet()
    else:
        with pytest.raises(WalletReadRefused) as error:
            await source.observe_wallet()
        assert str(error.value) == reason
