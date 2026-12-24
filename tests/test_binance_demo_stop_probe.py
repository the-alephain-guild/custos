"""The Binance demo stop probe: what it sends, where it refuses to go, how it cleans up.

Nothing here reaches the network. The venue is the probe's own simulation, or an
opener that records the request instead of sending it; a socket guard proves the dry
run stays on the machine.
"""

from __future__ import annotations

import io
import json
import socket
import urllib.error
import urllib.parse
from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.protective_order_ids import (  # noqa: E402
    parse_slot_order_id,
)
from nautilus_trader.adapters.binance import (  # noqa: E402
    decode_binance_futures_client_order_id,
)

from scripts import binance_demo_stop_probe as probe_script  # noqa: E402
from scripts.binance_demo_stop_probe import (  # noqa: E402
    Journal,
    Probe,
    ProbeRefused,
    Reply,
    Settings,
    SignedRest,
    SimulatedVenue,
    SlotIds,
    SymbolRules,
    Transport,
    TransportFailure,
    Venue,
    Verdict,
    base_url_for,
    judge,
    market_request,
    nt_read_client_id,
    nt_wire_client_id,
    require_non_live,
    run,
    sign,
    size_orders,
    stop_below,
    stop_request,
)

ETH = SymbolRules("ETHUSDT", Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("20"))


class _Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def now_ms(self) -> int:
        return int(self.now * 1000)

    def sleep(self, secs: float) -> None:
        self.now += secs

    def monotonic(self) -> float:
        return self.now


def _probe(
    venue: SimulatedVenue,
    path: Path | None = None,
    *,
    transport: Transport | None = None,
    clock: _Clock | None = None,
    journal: Journal | None = None,
    **settings: object,
) -> Probe:
    clock = clock or _Clock()
    return Probe(
        Venue(transport or venue, journal or Journal(path), sleep=clock.sleep),
        Settings(**settings),  # type: ignore[arg-type]
        now_ms=clock.now_ms,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )


class _LosesAnswers:
    """Hands every request to the simulated venue, then drops the answer of those
    ``lose`` picks: the venue did what was asked, the probe never hears of it."""

    def __init__(
        self, venue: SimulatedVenue, lose: Callable[[str, str, Mapping[str, str]], bool]
    ) -> None:
        self.venue = venue
        self.lose = lose

    def send(self, method: str, path: str, params: Mapping[str, str], *, signed: bool) -> Reply:
        reply = self.venue.send(method, path, params, signed=signed)
        if self.lose(method, path, params):
            raise TransportFailure(f"{method} {path}: answer lost")
        return reply


def _first(method: str, path: str) -> Callable[[str, str, Mapping[str, str]], bool]:
    """A predicate true for the first request with this method and path only."""
    seen = [0]

    def pick(m: str, p: str, _params: Mapping[str, str]) -> bool:
        if (m, p) != (method, path):
            return False
        seen[0] += 1
        return seen[0] == 1

    return pick


def _records(journal: Journal, kind: str) -> list[dict[str, object]]:
    return [r for r in journal.records if r["kind"] == kind]


def _open_stops(venue: SimulatedVenue) -> list[str]:
    return [wire for wire, algo in venue.algos.items() if algo["algoStatus"] == "NEW"]


# -- hosts ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://fapi.binance.com/fapi/v1/order",
        "https://api.binance.com/api/v3/order",
        "https://fstream.binance.com/ws",
        "http://demo-fapi.binance.com/fapi/v1/order",
        "https://demo-fapi.binance.com.example.net/fapi/v1/order",
        "https://demo-fapi.binance.com:8443/fapi/v1/order",
    ],
)
def test_a_production_or_lookalike_host_is_refused(url: str) -> None:
    with pytest.raises(ProbeRefused):
        require_non_live(url)


def test_only_the_demo_and_testnet_hosts_are_known() -> None:
    assert base_url_for("demo") == "https://demo-fapi.binance.com"
    assert base_url_for("testnet") == "https://testnet.binancefuture.com"
    with pytest.raises(ProbeRefused):
        base_url_for("live")
    with pytest.raises(ProbeRefused):
        SignedRest("https://fapi.binance.com", api_key="k", api_secret="s", opener=None)  # type: ignore[arg-type]


def test_sending_needs_the_confirmation_before_the_vault_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_vault(_args: object) -> None:
        raise AssertionError("the vault must not be opened")

    monkeypatch.setattr(probe_script, "_real_transport", no_vault)
    result = tmp_path / "result.jsonl"
    base = ["--send", "--venue", "demo", "--key-id", "k", "--tenant-id", "t"]
    assert probe_script.main([*base, "--result-file", str(result)]) == 2
    assert "--i-understand-this-sends-orders" in capsys.readouterr().out
    confirmed = [*base, "--i-understand-this-sends-orders"]
    assert probe_script.main(confirmed) == 2
    assert "--result-file" in capsys.readouterr().out
    result.write_text("")
    assert probe_script.main([*confirmed, "--result-file", str(result)]) == 2
    assert "must be new" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        probe_script.main(["--send", "--i-understand-this-sends-orders", "--venue", "live"])
    cleanup = ["--cleanup-only", "--venue", "demo", "--key-id", "k", "--tenant-id", "t"]
    assert probe_script.main([*cleanup, "--result-file", str(tmp_path / "c.jsonl")]) == 2
    assert "--i-understand-this-sends-orders" in capsys.readouterr().out
    # Reading only, it still needs to be told whose key and where to write.
    assert probe_script.main(["--check-only", "--venue", "demo"]) == 2
    assert "--key-id" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        probe_script.main(["--send", "--check-only"])


def test_the_check_reads_and_sends_nothing() -> None:
    venue = SimulatedVenue()
    lines: list[str] = []
    assert probe_script.check_only(_probe(venue), None, echo=lines.append) == 0
    assert all(method == "GET" for method, _path, _params in venue.sent)
    assert json.loads(lines[-1])["position_quantity"] == "0.016"
    venue.position = Decimal("0.5")
    assert probe_script.check_only(_probe(venue), None, echo=lines.append) == 2
    assert all(method == "GET" for method, _path, _params in venue.sent)


def test_the_recovery_clears_the_symbol_whoever_left_it() -> None:
    venue = SimulatedVenue()
    earlier = _probe(venue)
    earlier.preflight(None)
    earlier.open_long("entry")
    earlier.place_stop("stop", "position", Decimal("0.016"), Decimal("2800"))
    # A new process knows nothing of the earlier one's orders.
    lines: list[str] = []
    assert probe_script.cleanup_only(_probe(venue), None, echo=lines.append) == 0
    assert venue.position == 0 and not _open_stops(venue)
    assert json.loads(lines[-1])["ok"] is True


# -- ids -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("slot", "wire_length", "prefixed"),
    [
        ("a", 34, True),
        ("ad", 35, True),
        ("add", 36, True),
        ("addx", 25, False),
        ("position", 29, False),
        ("abcdefgh", 29, False),
    ],
)
def test_a_slot_id_goes_out_as_the_client_sends_it_and_reads_back(
    slot: str, wire_length: int, prefixed: bool
) -> None:
    ids = SlotIds("DemoStopProbe-000", lambda: 1_766_000_000_000)
    ids.new_cycle()
    custos_id = ids.next(slot)
    wire = nt_wire_client_id(custos_id)
    assert len(wire) == wire_length
    assert wire.startswith("x-aHRE4BCj-R") is prefixed
    # The installed client's own decoder makes the toolkit's id of it again.
    assert decode_binance_futures_client_order_id(wire) == custos_id
    assert nt_read_client_id(wire) == custos_id
    parsed = parse_slot_order_id(custos_id)
    assert parsed is not None and parsed.slot == slot


def test_only_slot_ids_are_encoded() -> None:
    with pytest.raises(ValueError):
        nt_wire_client_id("O-20261222-000000-001-001-1")


def test_sequences_grow_within_a_cycle_and_cycles_grow() -> None:
    now = [1_766_000_000_000]
    ids = SlotIds("DemoStopProbe-000", lambda: now[0])
    ids.new_cycle()
    first = parse_slot_order_id(ids.next("position"))
    second = parse_slot_order_id(ids.next("position"))
    ids.new_cycle()
    third = parse_slot_order_id(ids.next("position"))
    assert first and second and third
    assert second.sequence == first.sequence + 1
    assert third.cycle > first.cycle


# -- request shapes ------------------------------------------------------------


def test_a_stop_is_a_reduce_only_contract_price_stop_market_on_the_algo_endpoint() -> None:
    assert stop_request(ETH, Decimal("0.016"), Decimal("2850.5"), "PSabc") == {
        "symbol": "ETHUSDT",
        "side": "SELL",
        "type": "STOP_MARKET",
        "algoType": "CONDITIONAL",
        "quantity": "0.016",
        "triggerPrice": "2850.50",
        "workingType": "CONTRACT_PRICE",
        "reduceOnly": "true",
        "clientAlgoId": "PSabc",
    }


def test_a_close_is_reduce_only_and_an_entry_is_not() -> None:
    close = market_request(ETH, "SELL", Decimal("0.016"), "c1", reduce_only=True)
    entry = market_request(ETH, "BUY", Decimal("0.016"), "e1", reduce_only=False)
    assert close == {
        "symbol": "ETHUSDT",
        "side": "SELL",
        "type": "MARKET",
        "quantity": "0.016",
        "newClientOrderId": "c1",
        "reduceOnly": "true",
    }
    assert "reduceOnly" not in entry and entry["side"] == "BUY"


def test_the_smallest_sizes_clear_the_minimums_with_headroom() -> None:
    sizing = size_orders(ETH, Decimal("3000"))
    assert sizing.part == Decimal("0.008") and sizing.position == Decimal("0.016")
    assert sizing.part * Decimal("3000") * Decimal("0.95") >= ETH.min_notional
    coarse = SymbolRules("XUSDT", Decimal("0.1"), Decimal("1"), Decimal("5"), Decimal("5"))
    assert size_orders(coarse, Decimal("100")).part == Decimal(5)


def test_a_sell_stop_is_rounded_down_onto_the_tick_grid() -> None:
    assert stop_below(Decimal("3000"), Decimal("0.0005"), Decimal("0.01")) == Decimal("2998.50")
    assert stop_below(Decimal("3000.07"), Decimal("0.05"), Decimal("0.01")) == Decimal("2850.06")


def test_the_signature_matches_the_venue_documented_example() -> None:
    query = (
        "symbol=LTCBTC&side=BUY&type=LIMIT&timeInForce=GTC&quantity=1&price=0.1"
        "&recvWindow=5000&timestamp=1499827319559"
    )
    secret = "NhqPtmdSJYdKjVHjA7PZj4Mge3R5YNiP1e3UZjInClVN65XAbvqqM6A7H5fATj0j"
    assert (
        sign(query, secret, "HMAC")
        == "c8db56825ae71d6d79447849e617115f4a920fa2acdcab2b053c4b2838bd6b71"
    )


class _RecordingOpener:
    def __init__(self) -> None:
        self.requests: list[object] = []

    def open(self, request: object, timeout: float) -> _Response:
        del timeout
        self.requests.append(request)
        return _Response()


class _Response(io.BytesIO):
    status = 200

    def __init__(self) -> None:
        super().__init__(b'{"algoId": 1, "clientAlgoId": "PSx"}')


def test_a_signed_request_goes_to_the_demo_host_and_the_journal_holds_no_secret(
    tmp_path: Path,
) -> None:
    opener = _RecordingOpener()
    rest = SignedRest(
        "https://demo-fapi.binance.com",
        api_key="the-api-key",
        api_secret="the-api-secret",
        opener=opener,  # type: ignore[arg-type]
        now_ms=lambda: 1_766_000_000_000,
    )
    path = tmp_path / "result.jsonl"
    journal = Journal(path)
    reply = Venue(rest, journal).call(
        "stop", "POST", "/fapi/v1/algoOrder", stop_request(ETH, Decimal("0.016"), Decimal(1), "x")
    )
    journal.close()
    assert reply.ok
    (request,) = opener.requests
    url = urllib.parse.urlsplit(request.full_url)  # type: ignore[attr-defined]
    assert url.netloc == "demo-fapi.binance.com" and url.path == "/fapi/v1/algoOrder"
    query = urllib.parse.parse_qs(url.query)
    assert query["reduceOnly"] == ["true"] and "signature" in query
    assert request.get_method() == "POST"  # type: ignore[attr-defined]
    assert request.get_header("X-mbx-apikey") == "the-api-key"  # type: ignore[attr-defined]
    text = path.read_text()
    assert "the-api-key" not in text and "the-api-secret" not in text
    assert query["signature"][0] not in text
    assert [json.loads(line)["kind"] for line in text.splitlines()] == ["request", "reply"]


def test_the_result_file_is_never_overwritten(tmp_path: Path) -> None:
    path = tmp_path / "result.jsonl"
    path.write_text("earlier\n")
    with pytest.raises(FileExistsError):
        Journal(path)
    assert path.read_text() == "earlier\n"


# -- whole runs against the simulation -----------------------------------------


def test_a_run_that_goes_as_expected_ends_flat_with_nothing_resting(tmp_path: Path) -> None:
    venue = SimulatedVenue()
    probe = _probe(venue, tmp_path / "result.jsonl")
    outcome = run(probe)
    assert {name: v["verdict"] for name, v in outcome.verdicts.items()} == {
        "second_stop_accepted": Verdict.PASS,
        "replacement_place_then_cancel": Verdict.PASS,
        "reduce_only_close_accepted": Verdict.PASS,
        "client_ids_round_trip": Verdict.PASS,
        "triggered_stops_close_to_zero": Verdict.PASS,
    }
    basis = outcome.verdicts["triggered_stops_close_to_zero"]["basis"]
    assert basis["oversize_stop_closed_to_position"] and basis["stop_triggered_on_flat"]
    assert outcome.recommendation == {
        "place_then_cancel": True,
        "oversize_stop_closes_to_position": True,
        "reduce_only_close_with_stops_resting": True,
    }
    assert outcome.cleanup["ok"] and venue.position == 0 and not _open_stops(venue)
    kinds = [
        json.loads(line)["kind"] for line in (tmp_path / "result.jsonl").read_text().splitlines()
    ]
    # The verdicts are written before the cleanup starts, the cleanup report last.
    assert kinds.count("verdicts") == 1 and kinds[-1] == "cleanup"
    assert kinds.index("verdicts") < kinds.index("cleanup")
    triggered = outcome.verdicts["client_ids_round_trip"]["triggered_order_ids"]
    assert triggered and all(entry["same"] for entry in triggered.values())


def test_stops_left_behind_by_the_market_are_moved_up_new_first() -> None:
    venue = SimulatedVenue(rises=2)
    outcome = run(_probe(venue))
    assert outcome.verdicts["triggered_stops_close_to_zero"]["basis"]["rearms"] == 2
    assert outcome.verdicts["triggered_stops_close_to_zero"]["verdict"] is Verdict.PASS
    cancelled = [a for a in venue.algos.values() if a["algoStatus"] == "CANCELED"]
    # Stage 1 cancels the replaced main stop and the two left after the close; each
    # move cancels the three it replaced.
    assert len(cancelled) == 3 + 2 * 3
    assert outcome.cleanup["ok"] and venue.position == 0


def test_a_refused_reduce_only_close_is_reported_with_its_code() -> None:
    venue = SimulatedVenue(refuse_reduce_only_close=True)
    outcome = run(_probe(venue))
    close = outcome.verdicts["reduce_only_close_accepted"]
    assert close["verdict"] is Verdict.FAIL and close["basis"]["first"]["code"] == -2022
    assert close["basis"]["after_cancelling_stops"]["accepted"]
    assert not outcome.recommendation["reduce_only_close_with_stops_resting"]
    assert outcome.cleanup["ok"] and venue.position == 0


def test_a_part_id_refused_at_its_full_length_is_retried_bare() -> None:
    venue = SimulatedVenue(refuse_id_length=36)
    probe = _probe(venue)
    outcome = run(probe)
    assert probe.findings.second_stop["part_id_at_maximum_refused"]
    assert outcome.verdicts["second_stop_accepted"]["verdict"] is Verdict.PASS
    assert outcome.verdicts["triggered_stops_close_to_zero"]["verdict"] is Verdict.PASS
    assert outcome.cleanup["ok"]


def test_an_unanswered_request_mid_run_still_leaves_the_account_flat() -> None:
    posts = [0]

    def third_stop_unanswered(method: str, path: str, _params: object) -> bool:
        if method == "POST" and path == "/fapi/v1/algoOrder":
            posts[0] += 1
            return posts[0] == 3
        return False

    venue = SimulatedVenue(fail=third_stop_unanswered)
    outcome = run(_probe(venue))
    assert outcome.aborted and "TransportFailure" in outcome.aborted
    assert outcome.cleanup["ok"] and venue.position == 0 and not _open_stops(venue)
    assert outcome.verdicts["replacement_place_then_cancel"]["verdict"] is Verdict.INCONCLUSIVE


def test_an_interrupt_mid_run_still_leaves_the_account_flat() -> None:
    calls = [0]

    def interrupt_once(method: str, path: str, _params: object) -> bool:
        if method == "POST" and path == "/fapi/v1/algoOrder":
            calls[0] += 1
            if calls[0] == 2:
                raise KeyboardInterrupt
        return False

    venue = SimulatedVenue(fail=interrupt_once)
    outcome = run(_probe(venue))
    assert outcome.aborted == "interrupted"
    assert outcome.cleanup["ok"] and venue.position == 0 and not _open_stops(venue)


def test_a_cleanup_that_cannot_cancel_says_so() -> None:
    stage = {"cleanup": False}

    def cancels_fail_in_cleanup(method: str, path: str, _params: object) -> bool:
        return stage["cleanup"] and method == "DELETE"

    venue = SimulatedVenue(fail=cancels_fail_in_cleanup)
    probe = _probe(venue)
    probe.preflight(None)
    probe.open_long("entry")
    probe.place_stop("stop", "position", probe.sizing.position, Decimal("2800"))  # type: ignore[union-attr]
    stage["cleanup"] = True
    report = probe.clean_up()
    assert report["ok"] is False and report["failures"]
    assert _open_stops(venue)


def _sales(venue: SimulatedVenue) -> list[dict[str, str]]:
    return [
        params
        for method, path, params in venue.sent
        if (method, path) == ("POST", "/fapi/v1/order") and params["side"] == "SELL"
    ]


def test_a_cleanup_sends_no_plain_close_on_a_position_read_the_fills_do_not_bear_out() -> None:
    """A stop closed the position; the position read still shows the long. The reduce-only
    close is refused for there being nothing to reduce, nothing rests, and a plain sale
    would open a short. The fills say the probe is flat, so none is sent."""
    venue = SimulatedVenue()
    probe = _probe(venue)
    probe.preflight(None)
    probe.open_long("entry")
    held = venue.position
    _a_stop_of_the_probe_triggers(venue, probe)
    assert venue.position == 0
    venue._position_shown, venue._position_lag_left = held, 1_000
    report = probe.clean_up()
    assert venue.position == 0, "no short opened"
    assert all(sale.get("reduceOnly") == "true" for sale in _sales(venue))
    assert report["ok"] is False and "plain_close_skipped" in report


def _a_stop_of_the_probe_triggers(venue: SimulatedVenue, probe: Probe) -> None:
    """The probe places a stop for the whole position, and the venue triggers it."""
    probe.place_stop("stop", "position", probe.sizing.position, venue.price - 10)  # type: ignore[union-attr]
    venue.price -= 20
    venue._trigger()


def test_a_fill_from_before_the_run_does_not_bear_out_a_stale_position_read() -> None:
    """Thirty seconds before the run a short of the same size was bought back. The probe
    opens its long, its stop closes it, and the position read still shows the long. Summed
    with that earlier buy, the fills since a minute before the run add up to the read;
    the probe's own orders add up to nothing, so no plain sale goes out to open a short."""
    venue = SimulatedVenue()
    probe = _probe(venue)
    probe.preflight(None)
    size = probe.sizing.position  # type: ignore[union-attr]
    venue.trades.append(
        {
            "id": 1,
            "orderId": 1,
            "side": "BUY",
            "qty": str(size),
            "price": str(venue.price),
            "time": probe.started_ms - 30_000,
        }
    )
    probe.open_long("entry")
    _a_stop_of_the_probe_triggers(venue, probe)
    venue._position_shown, venue._position_lag_left = size, 1_000

    report = probe.clean_up()

    assert venue.position == 0, "no short opened"
    assert all(sale.get("reduceOnly") == "true" for sale in _sales(venue))
    assert "differs from the fills" in report["plain_close_skipped"]


def test_a_cleanup_only_run_never_closes_plainly() -> None:
    """A position someone else opened a moment before, which the venue will not reduce:
    the fills bear the position out, but this probe sent none of them."""
    venue = _ClosesOnlyPlainlyAndNeverFills()
    probe = _probe(venue)
    probe.prepare(None)
    venue._fill("BUY", Decimal("0.5"))
    report = probe.clean_up(everything=True)
    assert [sale for sale in _sales(venue) if sale.get("reduceOnly") != "true"] == []
    assert "whole symbol" in report["plain_close_skipped"]
    assert report["ok"] is False


def test_a_fill_without_its_quantity_refuses_the_plain_close_and_the_cleanup_goes_on() -> None:
    venue = _ClosesOnlyPlainlyAndNeverFills()
    probe = _probe(venue)
    probe.preflight(None)
    probe.open_long("entry")
    for trade in venue.trades:
        del trade["qty"]
    report = probe.clean_up()
    sales = _sales(venue)
    assert [sale for sale in sales if sale.get("reduceOnly") != "true"] == []
    assert len([sale for sale in sales if sale.get("reduceOnly") == "true"]) == 3, (
        "every attempt of the cleanup ran"
    )
    assert report["plain_close_skipped"] == "the fills could not be read"
    assert report["failures"] == [] and report["ok"] is False


class _ClosesOnlyPlainlyAndNeverFills(SimulatedVenue):
    """Refuses every reduce-only close; takes a plain one and never fills it."""

    def _post_fapi_v1_order(self, params: dict[str, str]) -> Reply:
        if params.get("reduceOnly") == "true":
            return self._reply({"code": -2022, "msg": "ReduceOnly Order is rejected."}, 400)
        if params["side"] == "BUY":
            return super()._post_fapi_v1_order(params)
        return self._reply({"orderId": self._next_id(), "status": "NEW", "executedQty": "0"})


def test_a_cleanup_sends_its_plain_close_once_however_many_times_it_tries() -> None:
    venue = _ClosesOnlyPlainlyAndNeverFills()
    probe = _probe(venue)
    probe.preflight(None)
    probe.open_long("entry")
    probe.clean_up()
    probe.clean_up()
    sales = _sales(venue)
    assert len([sale for sale in sales if sale.get("reduceOnly") == "true"]) >= 2
    assert len([sale for sale in sales if sale.get("reduceOnly") != "true"]) == 1


def test_a_refused_preflight_sends_nothing_and_touches_nothing() -> None:
    venue = SimulatedVenue()
    venue.position = Decimal("0.5")
    with pytest.raises(ProbeRefused):
        run(_probe(venue))
    assert all(method == "GET" for method, _path, _params in venue.sent)
    assert venue.position == Decimal("0.5")


def test_a_position_too_large_for_the_cap_is_refused() -> None:
    venue = SimulatedVenue(price=Decimal("90000.00"))
    with pytest.raises(ProbeRefused, match="max-position-notional"):
        run(_probe(venue, symbol="ETHUSDT"))
    assert all(method == "GET" for method, _path, _params in venue.sent)


# -- requests that get no answer -------------------------------------------------


def test_an_unanswered_read_is_sent_again_until_it_is_answered() -> None:
    unanswered = [2]

    def first_two_reads_fail(_method: str, path: str, _params: object) -> bool:
        if path == "/fapi/v2/positionRisk" and unanswered[0] > 0:
            unanswered[0] -= 1
            return True
        return False

    venue = SimulatedVenue(fail=first_two_reads_fail)
    venue.position = Decimal("0.016")
    clock, journal = _Clock(), Journal(None)
    probe = _probe(venue, clock=clock, journal=journal)
    probe.rules = venue.rules
    started = clock.now
    assert probe.position() == Decimal("0.016")
    assert clock.now - started == 1.0 + 2.0
    lines = [(r["kind"], r["attempt"], "transport_error" in r) for r in journal.records]
    assert lines == [
        ("request", 1, False),
        ("reply", 1, True),
        ("request", 2, False),
        ("reply", 2, True),
        ("request", 3, False),
        ("reply", 3, False),
    ]


def test_a_read_that_is_never_answered_fails_after_four_resends() -> None:
    venue = SimulatedVenue(fail=lambda _m, path, _q: path == "/fapi/v2/positionRisk")
    clock, journal = _Clock(), Journal(None)
    probe = _probe(venue, clock=clock, journal=journal)
    probe.rules = venue.rules
    started = clock.now
    with pytest.raises(TransportFailure):
        probe.position()
    assert [path for _m, path, _q in venue.sent].count("/fapi/v2/positionRisk") == 5
    assert clock.now - started == 1.0 + 2.0 + 4.0 + 8.0
    assert [r["attempt"] for r in _records(journal, "reply")] == [1, 2, 3, 4, 5]


class _DropsFirstConnection(_RecordingOpener):
    def open(self, request: object, timeout: float) -> _Response:
        del timeout
        self.requests.append(request)
        if len(self.requests) == 1:
            raise urllib.error.URLError("connection reset")
        return _Response()


def test_a_resent_read_is_stamped_and_signed_again() -> None:
    opener = _DropsFirstConnection()
    clock = iter(range(1_766_000_000_000, 1_766_000_100_000, 1_000))
    rest = SignedRest(
        "https://demo-fapi.binance.com",
        api_key="the-api-key",
        api_secret="the-api-secret",
        opener=opener,  # type: ignore[arg-type]
        now_ms=lambda: next(clock),
    )
    venue = Venue(rest, Journal(None), sleep=lambda _secs: None)
    reply = venue.call("open algo orders", "GET", "/fapi/v1/openAlgoOrders", {"symbol": "ETHUSDT"})
    assert reply.ok and reply.attempts == 2
    queries = [urllib.parse.urlsplit(r.full_url).query for r in opener.requests]  # type: ignore[attr-defined]
    first, second = (urllib.parse.parse_qs(query) for query in queries)
    assert first["timestamp"] != second["timestamp"]
    assert first["signature"] != second["signature"]
    unsigned, _, signature = queries[1].rpartition("&signature=")
    assert urllib.parse.unquote(signature) == sign(unsigned, "the-api-secret", "HMAC")


def _probe_with_a_stop(
    venue: SimulatedVenue, transport: Transport, journal: Journal
) -> tuple[Probe, probe_script.Stop]:
    probe = _probe(venue, transport=transport, journal=journal)
    probe.preflight(None)
    probe.open_long("entry")
    stop, _reply = probe.place_stop("stop", "position", Decimal("0.016"), Decimal("2800"))
    assert stop.accepted
    return probe, stop


def test_a_resent_cancel_the_venue_no_longer_knows_is_settled_by_the_stop_state() -> None:
    venue = SimulatedVenue()
    journal = Journal(None)
    flaky = _LosesAnswers(venue, _first("DELETE", "/fapi/v1/algoOrder"))
    probe, stop = _probe_with_a_stop(venue, flaky, journal)
    reply = probe.cancel_stop("cancel", stop)
    # The first attempt cancelled the stop; the second is told the order is unknown.
    first, second = (r for r in _records(journal, "reply") if r["label"] == "cancel")
    assert "transport_error" in first and "-2011" in str(second["body"])
    assert reply.ok and reply.confirmed_by_query
    assert probe_script._reply_fact(reply)["confirmed_by_query"] is True
    (note,) = _records(journal, "cancel answer lost")
    assert note["algo_status"] == "CANCELED"


def test_a_resent_cancel_of_a_stop_that_triggered_meanwhile_is_not_a_cancel() -> None:
    venue = SimulatedVenue()
    journal = Journal(None)
    probe, stop = _probe_with_a_stop(venue, venue, journal)
    dropped: list[bool] = []

    def triggers_then_drops(method: str, path: str, params: Mapping[str, str]) -> bool:
        if method == "DELETE" and path == "/fapi/v1/algoOrder" and not dropped:
            dropped.append(True)
            venue.algos[params["clientAlgoId"]]["algoStatus"] = "FINISHED"
            return True
        return False

    venue.fail = triggers_then_drops
    reply = probe.cancel_stop("cancel", stop)
    assert not reply.ok and reply.code == -2011 and not reply.confirmed_by_query
    (note,) = _records(journal, "cancel answer lost")
    assert note["algo_status"] == "FINISHED"


def test_a_cleanup_cancel_whose_answer_was_lost_is_not_a_failure() -> None:
    venue = SimulatedVenue()
    flaky = _LosesAnswers(venue, _first("DELETE", "/fapi/v1/algoOrder"))
    probe, _stop = _probe_with_a_stop(venue, flaky, Journal(None))
    report = probe.clean_up()
    assert report["ok"] and not report["failures"]
    assert venue.position == 0 and not _open_stops(venue)


def test_an_order_whose_answer_was_lost_goes_on_once_its_client_id_is_found() -> None:
    venue = SimulatedVenue()
    journal = Journal(None)
    lose_order = _first("POST", "/fapi/v1/order")
    lose_stop = _first("POST", "/fapi/v1/algoOrder")
    flaky = _LosesAnswers(venue, lambda m, p, q: lose_order(m, p, q) or lose_stop(m, p, q))
    probe = _probe(venue, transport=flaky, journal=journal)
    probe.preflight(None)
    probe.open_long("entry")
    assert probe.sizing is not None and venue.position == probe.sizing.position
    stop, reply = probe.place_stop("stop", "position", probe.sizing.position, Decimal("2800"))
    assert stop.accepted and reply.confirmed_by_query
    # Each order went out once, under the id it was made with, and was looked up by it.
    posts = [params for method, _path, params in venue.sent if method == "POST"]
    assert len(posts) == 2
    lookups = [
        params
        for method, path, params in venue.sent
        if method == "GET" and path in ("/fapi/v1/order", "/fapi/v1/algoOrder")
    ]
    assert lookups == [
        {"symbol": "ETHUSDT", "origClientOrderId": posts[0]["newClientOrderId"]},
        {"clientAlgoId": stop.wire_id},
    ]
    notes = _records(journal, "order answer lost")
    assert [n["outcome"] for n in notes] == ["accepted, confirmed by query"] * 2


def test_an_order_whose_answer_was_lost_and_that_the_venue_does_not_have_fails() -> None:
    venue = SimulatedVenue(fail=_first("POST", "/fapi/v1/order"))
    journal = Journal(None)
    probe = _probe(venue, journal=journal)
    probe.preflight(None)
    with pytest.raises(TransportFailure, match="simulated"):
        probe.open_long("entry")
    assert venue.position == 0
    assert [method for method, _path, _params in venue.sent].count("POST") == 1
    assert venue.sent[-1][:2] == ("GET", "/fapi/v1/order")
    (note,) = _records(journal, "order answer lost")
    assert note["outcome"] == "not found by query" and note["lookup_code"] == -2013


def test_a_poll_that_goes_unanswered_in_stage_three_no_longer_ends_the_run() -> None:
    stops_placed, dropped = [0], [False]

    def one_poll_lost_while_waiting(method: str, path: str, _params: object) -> bool:
        if method == "POST" and path == "/fapi/v1/algoOrder":
            stops_placed[0] += 1
        # Stage 1 places three stops and stage 3 three more; the next read of the
        # position is the first poll of the wait for them to trigger.
        if stops_placed[0] >= 6 and path == "/fapi/v2/positionRisk" and not dropped[0]:
            dropped[0] = True
            return True
        return False

    venue = SimulatedVenue(fail=one_poll_lost_while_waiting)
    outcome = run(_probe(venue))
    assert dropped[0] and outcome.aborted is None
    assert all(v["verdict"] is Verdict.PASS for v in outcome.verdicts.values())
    assert outcome.cleanup["ok"] and venue.position == 0


# -- verdicts ------------------------------------------------------------------


def _trigger_findings(path: list[str], lowest: str, final: str, executed: list[str]) -> object:
    findings = probe_script.Findings()
    findings.triggers = {
        "final_position_reading": Decimal(final),
        "lowest_position_reading": Decimal(lowest),
        "running_position": {"lowest": Decimal(lowest), "final": Decimal(final), "path": path},
        "settlement": {"settled": True},
        "outcomes": {
            f"stop {n}": {
                "status": "FINISHED",
                "actual_order_id": str(100 + n),
                "quantity": Decimal("0.016"),
                "triggered_order": {"executed_qty": qty},
            }
            for n, qty in enumerate(executed)
        },
        "stops": {},
        "history_has_every_id": True,
    }
    return findings


def test_a_reversed_position_fails_whatever_else_happened() -> None:
    findings = _trigger_findings(["0.016", "0", "-0.008"], "-0.008", "0", ["0.016", "0.008"])
    verdict = judge(findings, size_orders(ETH, Decimal(3000)))  # type: ignore[arg-type]
    assert verdict["triggered_stops_close_to_zero"]["verdict"] is Verdict.FAIL


def test_one_triggered_stop_cannot_decide() -> None:
    findings = _trigger_findings(["0.016", "0"], "0", "0", ["0.016"])
    verdict = judge(findings, size_orders(ETH, Decimal(3000)))  # type: ignore[arg-type]
    assert verdict["triggered_stops_close_to_zero"]["verdict"] is Verdict.INCONCLUSIVE


def test_stops_that_leave_a_position_fail() -> None:
    findings = _trigger_findings(["0.016", "0.008"], "0", "0.008", ["0.008", "0"])
    verdict = judge(findings, size_orders(ETH, Decimal(3000)))  # type: ignore[arg-type]
    assert verdict["triggered_stops_close_to_zero"]["verdict"] is Verdict.FAIL


def test_the_position_path_starts_at_the_entry_and_ignores_earlier_fills() -> None:
    trades = [
        {"id": 1, "orderId": 7, "side": "SELL", "qty": "0.016", "time": 100},
        {"id": 2, "orderId": 9, "side": "BUY", "qty": "0.016", "time": 200},
        {"id": 3, "orderId": 11, "side": "SELL", "qty": "0.008", "time": 300},
        {"id": 4, "orderId": 12, "side": "SELL", "qty": "0.008", "time": 300},
    ]
    path = probe_script.running_position(trades, "9")
    assert path["path"] == ["0.016", "0.008", "0.000"] and path["lowest"] == 0
    assert probe_script.running_position(trades, "99")["lowest"] is None


def test_fills_that_cannot_be_read_leave_the_trigger_question_open() -> None:
    findings = _trigger_findings([], "0", "0", ["0.008", "0.008"])
    findings.triggers["running_position"] = {"lowest": None}  # type: ignore[attr-defined]
    verdict = judge(findings, size_orders(ETH, Decimal(3000)))  # type: ignore[arg-type]
    assert verdict["triggered_stops_close_to_zero"]["verdict"] is Verdict.INCONCLUSIVE


def test_a_changed_id_fails_the_round_trip() -> None:
    findings = probe_script.Findings()
    findings.ids = [{"unchanged": False, "client_reads_back": False, "wire_id": "x"}]
    verdict = judge(findings, None)
    assert verdict["client_ids_round_trip"]["verdict"] is Verdict.FAIL


# -- waiting for the venue to settle -------------------------------------------

# The third stage of a demo venue run, trimmed to the fields the verdict reads: a part
# stop (0.016), a replacing main stop (0.032) and the main stop (0.032) on a 0.032
# long, all three triggered in the same millisecond. The part stop and the replacing
# one filled 0.016 each; the main stop was refused. The verdict the run wrote was
# taken while the main stop was still TRIGGERING and the position read still showed
# 0.032; the answers recorded after it are in the file.
DEMO_RUN = Path(__file__).parent / "fixtures" / "binance_demo_stop_probe_run.jsonl"
MAIN_STOP = "stage 3 round 0 main stop"


def _demo_run() -> list[dict[str, object]]:
    return probe_script.read_result_file(DEMO_RUN)


def _replace_body(records: list[dict[str, object]], label: str, n: int, body: object) -> None:
    (record,) = [r for r in records if r.get("label") == label and r["n"] == n]
    record["body"] = json.dumps(body)


def test_the_demo_run_judged_again_closed_to_zero_and_refused_the_stop_on_flat() -> None:
    judged = probe_script.rejudge(_demo_run())
    assert judged["recorded_verdicts"]["triggered_stops_close_to_zero"] == "fail"
    trig = judged["verdicts"]["triggered_stops_close_to_zero"]
    assert trig["verdict"] is Verdict.PASS, trig["reason"]
    basis = trig["basis"]
    assert basis["running_position"]["path"] == ["0.032", "0.016", "0.000"]
    assert basis["final_position"] == 0 and basis["lowest_position"] == 0
    assert basis["final_position_reading"] == 0
    assert basis["settlement"]["settled"] and not basis["settlement"]["stops_not_final"]
    assert basis["oversize_stop_closed_to_position"] is True
    assert basis["stop_triggered_on_flat"] is True
    (on_flat,) = basis["stops_triggered_on_flat"]
    assert on_flat == {
        "stop": MAIN_STOP,
        "status": "REJECTED",
        "reject_reason": "Reduce only reject",
        "executed_qty": Decimal(0),
    }
    assert all(v["verdict"] is Verdict.PASS for v in judged["verdicts"].values())
    assert all(judged["recommendation"].values())


def test_a_position_read_that_never_catches_up_with_the_fills_is_inconclusive() -> None:
    records = _demo_run()
    judged_at = next(r["n"] for r in records if r["kind"] == "verdicts")
    # Only what the run had seen when it judged: every read still shows 0.032.
    trig = probe_script.rejudge([r for r in records if r["n"] <= judged_at])["verdicts"][
        "triggered_stops_close_to_zero"
    ]
    assert trig["verdict"] is Verdict.INCONCLUSIVE
    assert "position read 0.032, fills add up to 0.000" in trig["reason"]
    assert trig["basis"]["final_position"] == 0
    assert trig["basis"]["final_position_reading"] == Decimal("0.032")


def test_a_stop_still_triggering_is_inconclusive() -> None:
    records = _demo_run()
    # Every later answer about the main stop shows it as the verdict's own query did.
    for record in records:
        if record["kind"] != "reply" or "body" not in record:
            continue
        data = json.loads(str(record["body"]))
        rows = data if isinstance(data, list) else [data]
        for row in rows:
            if isinstance(row, dict) and row.get("algoStatus") == "REJECTED":
                row["algoStatus"] = "TRIGGERING"
                row.pop("rejectReason", None)
        record["body"] = json.dumps(data)
    trig = probe_script.rejudge(records)["verdicts"]["triggered_stops_close_to_zero"]
    assert trig["verdict"] is Verdict.INCONCLUSIVE
    assert f"{MAIN_STOP}: TRIGGERING" in trig["reason"]


def test_a_stop_that_reverses_the_position_fails() -> None:
    records = _demo_run()
    (fills,) = [r for r in records if r.get("label") == "stage 3 fills" and r["kind"] == "reply"]
    rows = json.loads(str(fills["body"]))
    # The main stop filling in full after the other two had closed the position.
    later = rows[-1]["time"] + 1
    rows.append(
        {"id": 367224409, "orderId": 16905121139, "side": "SELL", "qty": "0.032", "time": later}
    )
    fills["body"] = json.dumps(rows)
    trig = probe_script.rejudge(records)["verdicts"]["triggered_stops_close_to_zero"]
    assert trig["verdict"] is Verdict.FAIL
    assert trig["reason"] == "the fills took the position below zero"
    assert trig["basis"]["lowest_position"] == Decimal("-0.032")


def test_a_position_read_below_zero_fails_even_when_the_fills_are_not() -> None:
    records = _demo_run()
    _replace_body(records, "position", 143, [{"symbol": "ETHUSDT", "positionAmt": "-0.016"}])
    trig = probe_script.rejudge(records)["verdicts"]["triggered_stops_close_to_zero"]
    assert trig["verdict"] is Verdict.FAIL
    assert trig["reason"] == "the position was read below zero"


def test_a_run_waits_for_triggered_stops_and_the_position_read_to_settle() -> None:
    venue = SimulatedVenue(position_lag_reads=4, trigger_lag_reads=2)
    outcome = run(_probe(venue))
    trig = outcome.verdicts["triggered_stops_close_to_zero"]
    assert trig["verdict"] is Verdict.PASS, trig["reason"]
    settlement = trig["basis"]["settlement"]
    assert settlement["settled"] and settlement["waited_secs"] > 0
    (on_flat,) = trig["basis"]["stops_triggered_on_flat"]
    assert on_flat["status"] == "REJECTED" and on_flat["reject_reason"] == "Reduce only reject"
    assert outcome.cleanup["ok"] and venue.position == 0


def test_stops_that_do_not_settle_within_the_limit_leave_the_question_open() -> None:
    venue = SimulatedVenue(trigger_lag_reads=10**6)
    outcome = run(_probe(venue, settle_secs=60.0))
    trig = outcome.verdicts["triggered_stops_close_to_zero"]
    assert trig["verdict"] is Verdict.INCONCLUSIVE
    assert trig["reason"].startswith("not settled within 60.0 seconds: stops not final")
    assert trig["basis"]["settlement"]["waited_secs"] >= 60.0
    assert outcome.cleanup["ok"] and venue.position == 0


def test_a_run_judged_again_from_its_result_file_gets_the_same_verdicts(tmp_path: Path) -> None:
    path = tmp_path / "result.jsonl"
    outcome = run(_probe(SimulatedVenue(position_lag_reads=3), path))
    again = probe_script.rejudge(probe_script.read_result_file(path))
    assert {name: v["verdict"] for name, v in again["verdicts"].items()} == {
        name: v["verdict"] for name, v in outcome.verdicts.items()
    }
    assert again["recommendation"] == outcome.recommendation


def test_rejudging_a_result_file_only_reads_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("rejudging opened a connection")

    def no_vault(_args: object) -> None:
        raise AssertionError("the vault must not be opened")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    monkeypatch.setattr(probe_script, "_real_transport", no_vault)
    copy = tmp_path / "result.jsonl"
    copy.write_bytes(DEMO_RUN.read_bytes())
    assert probe_script.main(["--rejudge", str(copy)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["verdicts"]["triggered_stops_close_to_zero"]["verdict"] == "pass"
    assert copy.read_bytes() == DEMO_RUN.read_bytes()
    assert probe_script.main(["--rejudge", str(tmp_path / "missing.jsonl")]) == 2


def test_reply_codes_are_read_from_the_body() -> None:
    refused = Reply(400, '{"code": -2022}', {"code": -2022})
    cancelled = Reply(200, "", {"code": "200", "msg": "success"})
    assert not refused.ok and refused.code == -2022
    assert cancelled.ok and cancelled.code is None


# -- dry run -------------------------------------------------------------------


def test_the_dry_run_prints_the_requests_and_opens_no_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the dry run opened a connection")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    lines: list[str] = []
    assert probe_script.dry_run(Settings(), reference_price=Decimal(3000), echo=lines.append) == 0
    records = [json.loads(line) for line in lines]
    sent = [r for r in records if "would_send" in r]
    assert sent and all(r["path"].startswith("/fapi/") for r in sent)
    stops = [
        r["params"] for r in sent if r["path"] == "/fapi/v1/algoOrder" and r["would_send"] == "POST"
    ]
    assert stops and all(s["reduceOnly"] == "true" and s["type"] == "STOP_MARKET" for s in stops)
    assert "simulated_verdicts" in records[-1] and "verdicts" not in records[-1]
