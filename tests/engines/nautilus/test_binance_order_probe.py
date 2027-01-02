"""Run the probe against an in-memory futures venue. Never open a network socket."""

from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from custos.core.account_verification import AccountVerifier
from custos.core.order_probe_execution import ProbeRefused
from custos.core.probe_worker import ProbeWorker
from custos.engines.nautilus import binance_order_probe as adapter
from custos.engines.nautilus.binance_rest import BinanceTimeout, RestAnswer
from tests.engines.nautilus.test_binance_account_reader import RULES, Venue, listed, order, refused
from tests.engines.nautilus.test_binance_key_restrictions import _accepted
from tests.probe_policy import probe_risk
from tests.test_managed_account import job as job
from tests.test_managed_probe import managed as managed
from tests.test_order_probe_evidence import APPROVAL, EXPECTED
from tests.test_order_probe_execution import AT, START, STOP
from tests.test_probe_fence import fence as fence

SYMBOL = "XRPUSDT"
PATH = "/fapi/v1/order"


class Exchange(Venue):
    def __init__(self, env):
        self.env = env
        self.client_id = START["client_order_id"]
        self.sent = []
        self.cancelled = []
        self.fail = ""
        self.rules = RULES | {
            "PRICE_FILTER": {"tickSize": "0.01", "minPrice": "0.01", "maxPrice": "100"},
            "LOT_SIZE": {"stepSize": "3", "minQty": "3", "maxQty": "1000"},
            "MIN_NOTIONAL": {"notional": "6"},
            "PERCENT_PRICE": {"multiplierDown": "0.9", "multiplierUp": "1.1"},
        }
        super().__init__(
            allOrders=[],
            allAlgoOrders=[],
            openOrders=[],
            openAlgoOrders=[],
            symbolConfig=[{"symbol": SYMBOL, "marginType": "ISOLATED", "leverage": 3}],
            order=refused(-2013),
            premiumIndex={"symbol": SYMBOL, "markPrice": "2"},
        )
        self.answers["/api/v3/account"] = {"uid": int(EXPECTED.binance_uid)}
        self.answers["/fapi/v3/account"] = {
            "positions": [],
            "assets": [{"asset": "USDT", "walletBalance": "100", "availableBalance": "98"}],
        }

    def now(self):
        return self.env.now

    def on_post(self):
        self.env.now = AT + timedelta(seconds=1)

    def on_cancel(self):
        self.env.now = max(STOP, self.env.now)

    def reads(self):
        return self

    def get(self, path, parameters, *, signed=True, within_secs=None):
        assert within_secs is None or within_secs > 0
        instant = adapter._ms(self.now())
        self.answers["/fapi/v1/time"] = {"serverTime": instant}
        self.answers["/fapi/v1/exchangeInfo"] = {
            "symbols": [
                listed(self.rules, SYMBOL)
                | {"contractType": "PERPETUAL", "quoteAsset": "USDT", "marginAsset": "USDT"}
            ]
        }
        self.answers["/fapi/v1/ticker/bookTicker"] = {
            "symbol": SYMBOL,
            "bidPrice": "2",
            "askPrice": "2.01",
            "bidQty": "10",
            "askQty": "10",
            "time": instant - (6000 if self.fail == "stale" else 0),
        }
        if self.fail == "missing" and path == PATH and self.sent:
            raise refused(-2013)
        payload = super().get(path, parameters, signed=signed).payload
        return RestAnswer(payload, instant, instant, instant, 1)

    def send(self, method, path, parameters, **options):
        assert path == PATH
        if method == "POST":
            assert not self.sent and options["within_secs"] > 0
            assert parameters == {
                "symbol": SYMBOL,
                "type": "LIMIT",
                "timeInForce": "GTX",
                "side": "BUY",
                "price": "1.9",
                "quantity": "6",
                "newClientOrderId": self.client_id,
            }
            self.sent.append(parameters)
            self.on_post()
            at = adapter._ms(self.now())
            row = order(
                "NEW",
                "0",
                symbol=SYMBOL,
                orderId=int(self.env.current.venue_order_id),
                time=at,
                updateTime=at,
                timeInForce="GTX",
                price="1.900",
                origQty="6.00",
                clientOrderId=self.client_id,
            )
            if self.fail == "other":
                row["side"] = "SELL"
            if self.fail == "partial":
                row.update(status="PARTIALLY_FILLED", executedQty="1")
            self.answers[PATH] = row
            self.answers["/fapi/v1/allOrders"] = [row]
            if self.fail == "lost":
                raise BinanceTimeout("lost", may_have_arrived=True)
            return
        assert method == "DELETE" and self.sent
        assert parameters == {"symbol": SYMBOL, "orderId": int(self.env.current.venue_order_id)}
        self.cancelled.append(parameters)
        if self.fail == "resting":
            raise BinanceTimeout("lost", may_have_arrived=True)
        self.on_cancel()
        self.answers[PATH].update(status="CANCELED", updateTime=adapter._ms(self.now()))
        if self.fail == "cancel_timeout":
            raise BinanceTimeout("lost", may_have_arrived=True)


@pytest.fixture
def local(managed, fence, monkeypatch):
    task, env = managed
    venue = Exchange(env)

    def create(*, trading_mode, credential, limits, proxy):
        assert trading_mode == "live" and limits.receive_window_ms <= 5000
        return venue

    monkeypatch.setattr(adapter, "BinanceRestClient", create)
    monkeypatch.setattr(
        adapter,
        "BinanceKeyRestrictionsReader",
        lambda credential, proxy: SimpleNamespace(read=_accepted),
    )
    monkeypatch.setattr(adapter, "venue_proxy_from_environment", lambda _: None)
    monkeypatch.setattr(
        AccountVerifier,
        "probe_candidate",
        lambda self, now: (EXPECTED.binance_uid, EXPECTED.credential_scope_digest),
    )
    client = task.execution.authority.client
    previous = client.post.side_effect

    def post(path, body, *, correlation_id):
        if path.endswith("/investigations"):
            return {"schema_version": 1, "investigation": None}
        if path.endswith("/check-in"):
            return {
                "target_id": EXPECTED.approval_id,
                "schema_version": 1,
                "assignment": {
                    "approval_id": EXPECTED.approval_id,
                    "approval_digest": EXPECTED.approval_digest,
                    "execution_id": EXPECTED.execution_id,
                    "signed_approval": APPROVAL,
                },
            }
        return previous(path, body, correlation_id=correlation_id)

    client.post.side_effect = post
    risk = probe_risk(task.execution.authority)
    host = adapter.BinanceProbeHost(fence, EXPECTED.credential_scope_id, lambda: True, risk)
    return ProbeWorker(task.execution.authority, host, lambda: env.now), venue


@pytest.mark.parametrize("failure", ["", "cancel_timeout", "lost"])
def test_exact_post_only_order_and_independent_cancellation(local, failure):
    worker, venue = local
    venue.fail = failure
    if failure == "lost":
        with pytest.raises(BinanceTimeout):
            worker.advance()
        assert worker.host.fence.pending(EXPECTED.approval_id)
    assert worker.advance() == "handed_off"
    assert len(venue.sent) == len(venue.cancelled) == 1
    assert not worker.host.fence.pending(EXPECTED.approval_id)
    assert sum(path == PATH for path, _ in venue.asked) >= 4
    assert len(venue.env.closes) == 1


@pytest.mark.parametrize(
    "failure", ["uid", "prior", "limits", "stale", "price_band", "funds", "position"]
)
def test_refusal_does_not_post_or_release_a_different_order(local, failure):
    worker, venue = local
    if failure == "uid":
        venue.answers["/api/v3/account"]["uid"] = 1234
    if failure == "prior":
        venue.answers["/fapi/v1/allOrders"] = [
            order(symbol=SYMBOL, time=adapter._ms(AT), updateTime=adapter._ms(AT))
        ]
    if failure == "limits":
        venue.rules["MIN_NOTIONAL"]["notional"] = "10.01"
    if failure == "price_band":
        venue.rules["PERCENT_PRICE"]["multiplierDown"] = "0.995"
    if failure == "funds":
        venue.answers["/fapi/v3/account"]["assets"][0]["availableBalance"] = "0"
    if failure == "position":
        venue.answers["/fapi/v3/account"]["positions"] = [
            {"symbol": SYMBOL, "positionSide": "BOTH", "positionAmt": "1"}
        ]
    venue.fail = failure
    assert worker.advance() == "review_required"
    assert not venue.sent and not venue.cancelled and not venue.env.closes


@pytest.mark.parametrize("failure", ["partial", "other", "resting", "missing"])
def test_no_second_submission_or_automatic_pass_after_uncertainty(local, failure):
    worker, venue = local
    venue.fail = failure
    assert worker.advance() == "review_required"
    assert len(venue.sent) == 1
    assert len(venue.cancelled) == int(failure in ("partial", "resting"))
    assert worker.host.fence.pending(EXPECTED.approval_id)
    if failure == "other":
        assert not venue.cancelled
    else:
        venue.fail = ""
        assert worker.advance() == "review_required"
        assert len(venue.sent) == 1
    assert not venue.env.closes


def test_ticks_both_sides_and_narrow_protection(local):
    _, venue = local
    reader = adapter.BinanceAccountReader(venue)
    book = reader.best_prices(SYMBOL).value
    rules = reader.symbol_rules(SYMBOL).value
    assert adapter._terms(rules, book, D("2"), "buy")[:2] == (D("1.90"), D("6"))
    assert adapter._terms(rules, book, D("2"), "sell")[:2] == (D("2.11"), D("3"))
    with pytest.raises(ProbeRefused):
        adapter._terms(rules, book, D("2.21"), "buy")


def test_signed_cap_reserves_until_handoff_then_releases_exact_amount(local):
    from tests.test_runner_policy_runtime import POLICY_IDS

    worker, venue = local
    risk = worker.host.risk
    venue.fail = "lost"
    with pytest.raises(BinanceTimeout):
        worker.advance()
    snapshot = risk.store._load_runner_exposure(POLICY_IDS[1])
    assert snapshot.reserved_notional == snapshot.total_exposure == D("11.4")
    venue.fail = ""
    assert worker.advance(allow_new=False) == "handed_off"
    assert risk.store._load_runner_exposure(POLICY_IDS[1]).reserved_notional == D("0")


def test_other_probe_reservation_uses_same_live_total_not_a_second_budget(local):
    from dataclasses import replace
    from uuid import uuid4

    from custos.core.runner_fact import RunnerStateAuthorityError
    from tests.test_runner_policy_runtime import POLICY_IDS

    worker, venue = local
    risk = worker.host.risk
    venue.fail = "lost"
    with pytest.raises(BinanceTimeout):
        worker.advance()
    e = replace(
        EXPECTED,
        approval_id=str(uuid4()),
        execution_id=str(uuid4()),
        credential_scope_id=str(uuid4()),
        binance_uid="222",
    )
    with worker.host.fence.claim(e) as lease:
        with pytest.raises(RunnerStateAuthorityError, match="exceeds"):
            risk.reserve(lease, "1", "19")
    assert risk.store._load_runner_exposure(POLICY_IDS[1]).reserved_notional == D("11.4")


def test_later_policy_cannot_forget_a_probe_or_prevent_its_cancellation(local):
    from datetime import UTC, datetime

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from tests.test_runner_policy_runtime import _prior, _verified_policy

    worker, venue = local
    risk = worker.host.risk
    venue.fail = "lost"
    with pytest.raises(BinanceTimeout):
        worker.advance()
    previous = risk.store._load_recorded_runner_safety_policy("live").policy
    now = datetime.now(UTC)
    replacement = _verified_policy(
        Ed25519PrivateKey.generate(),
        revision=2,
        previous=_prior(SimpleNamespace(policy=previous)),
        trading_mode="live",
        tenant_id=previous.tenant_id,
        runner_id=previous.runner_id,
        max_order="10",
        max_total="10",
        effective_at=(now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        expires_at=(now + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    risk.store._record_verified_runner_safety_policy(replacement)
    assert not risk.ready()
    assert risk.store._load_runner_exposure(replacement.policy.policy_id).total_exposure == D(
        "11.4"
    )
    assert worker.advance(allow_new=False) == "handed_off"
    assert len(venue.cancelled) == 1
    assert risk.ready()


def test_cancellation_retries_while_open_then_stops_without_duplicate_notifications(local):
    worker, venue = local
    venue.fail = "resting"
    assert worker.advance() == "review_required"
    assert worker.advance(allow_new=False) == "review_required"
    assert len(venue.cancelled) == 2 and len(venue.env.stops) == 1
    venue.fail = ""
    assert worker.advance(allow_new=False) == "review_required"
    assert len(venue.cancelled) == 3
    reads = len(venue.asked)
    assert worker.advance(allow_new=False) == "review_required"
    assert len(venue.asked) == reads
    assert len(venue.sent) == len(venue.env.stops) == 1
    assert not venue.env.closes and worker.host.pending(EXPECTED.approval_id)


def test_late_fill_after_unanswered_cancel_sends_distinct_evidence_and_keeps_the_hold(local):
    import json

    worker, venue = local
    venue.fail = "resting"
    assert worker.advance() == "review_required"
    venue.answers[PATH].update(status="FILLED", executedQty="6")
    venue.fail = ""
    assert worker.advance(allow_new=False) == "review_required"
    assert [json.loads(s)["result"] for s in venue.env.stops] == ["cancel_failed", "filled"]
    assert worker.advance(allow_new=False) == "review_required"
    assert len(venue.env.stops) == 2 and not venue.env.closes
    assert worker.host.pending(EXPECTED.approval_id)
