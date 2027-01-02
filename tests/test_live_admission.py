"""The admission while the runner runs: starts, restarts after a crash, and the regular check.

The rule for the two lists, the mounted one and the last one this process verified: the one
with the highest number decides, and a match in it counts before every other reason.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custos.core import runtime_revocation as revocation
from custos.core.engine_lifecycle import _CLOSED_CODE, LiveAdmissionRefused
from custos.core.live_admission import LiveAdmission, not_admitted
from custos.core.runtime_admission import AdmissionInputs, evaluate
from custos.core.runtime_revocation import AdmissionAlarms, RestartRisk
from scripts import generate_runtime_admission_vectors as cases
from tests.live_admission_fixture import RUN_REVOCATION, Host, running_image, text
from tests.signed_file_fixture import Authority
from tests.workflow_shape import ROOT

VECTORS = json.loads((ROOT / "docs/authority/runtime-admission-vectors-v1.json").read_text())
VERIFIED = SimpleNamespace(command=SimpleNamespace(deployment_instance_id="one", generation=1))
ENTRIES = ("delivery", "startup_recovery")


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


class Running:
    """A runner that was admitted at list 10, with everything it signs."""

    def __init__(self, host: Host) -> None:
        self.host, self.now = host, host.now
        self.monotonic = 0.0
        self.signed: list[tuple[str, dict[str, Any], Any]] = []
        self.live = True
        self.during: Callable[[], None] | None = None
        self.waits = 0
        self.start()

    def start(self) -> None:
        admission = self.host.admit()
        self.alarms = AdmissionAlarms(self._sign, clock=lambda: self.monotonic)
        self.live_admission = LiveAdmission(
            admission,
            state_root=self.host.state_root,
            alarms=self.alarms,
            clock=lambda: self.now,
            pause=self._pause,
        )
        self.ledger = self.live_admission.ledger

    def _pause(self, _seconds: float) -> None:
        self.waits += 1
        if self.during is not None:
            self.during()

    def _sign(self, _level: str, event: str, fields: Any, verified: Any) -> bool:
        if verified is None and not self.live:
            return False
        self.signed.append((event, dict(fields), verified))
        return True

    def gate(self, entry: str = "delivery") -> str | None:
        return asyncio.run(self.live_admission.refusal(entry=entry, verified=VERIFIED))

    def crash(self) -> str | None:
        return asyncio.run(self.live_admission.withdrawn(verified=VERIFIED))

    def check(self) -> None:
        asyncio.run(self.live_admission.check())

    def events(self) -> list[str]:
        return [event for event, _, _ in self.signed]

    def said(self, event: str) -> dict[str, Any]:
        (found,) = [fields for name, fields, _ in self.signed if name == event]
        return found

    def seen(self) -> tuple[int, int]:
        """The kept list and the number on disk."""
        return self.ledger.current.sequence, self.host.written()


@pytest.fixture
def runner(tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch) -> Running:
    running_image(monkeypatch, tmp_path)
    return Running(Host(tmp_path / "host", authority))


def damage(runner: Running, how: str) -> str:
    """Make the mounted list unusable, and say what a start calls that."""
    inputs = runner.host.inputs
    if how == "no list":
        inputs.revocation_list.unlink()
        return "input_missing_revocation_list"
    if how == "no bundle":
        inputs.revocation_bundle.unlink()
        return "input_missing_revocation_bundle"
    if how == "no pair":
        inputs.revocation_list.write_bytes(inputs.revocation_list.read_bytes() + b" ")
        return "revocation_signature_invalid"
    if how == "other signer":
        runner.host.publish(99, "candidate_digest", run={**RUN_REVOCATION, "trigger": "push"})
        return "revocation_identity_mismatch"
    if how == "too long":
        runner.host.publish(99, "candidate_digest", valid=timedelta(hours=73))
        return "revocation_window_invalid"
    assert how == "verifier"
    return "revocation_verifier_error"


DAMAGES = ["no list", "no bundle", "no pair", "other signer", "too long", "verifier"]


@pytest.fixture
def broken_verifier(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    def apply(how: str) -> None:
        if how == "verifier":

            def fail(*_: object) -> None:
                raise RuntimeError("unexpected")

            monkeypatch.setattr(revocation, "read_revocation_list", fail)

    return apply


# Starts


@pytest.mark.parametrize("entry", ENTRIES)
def test_an_admitted_runtime_may_start(runner: Running, entry: str) -> None:
    assert runner.gate(entry) is None
    assert runner.signed == []


@pytest.mark.parametrize("entry", ENTRIES)
def test_without_an_accepted_start_nothing_is_read(runner: Running, entry: str) -> None:
    runner.host.inputs = AdmissionInputs(image_digest="x").over(runner.host.inputs)
    runner.start()
    runner.ledger._look = lambda: pytest.fail("the list was read")
    assert runner.gate(entry) == "admission_not_accepted"
    assert asyncio.run(not_admitted().refusal(entry=entry, verified=VERIFIED)) == (
        "admission_not_accepted"
    )


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_receipt_that_ran_out_stops_new_starts(runner: Running, entry: str) -> None:
    ends = runner.host.now + timedelta(days=28)
    runner.host.publish(11, issued=ends - timedelta(hours=1))
    runner.now = ends - timedelta(seconds=1)
    assert runner.gate(entry) is None
    runner.now = ends
    assert runner.gate(entry) == "promotion_receipt_expired"
    event, fields, verified = runner.signed[-1]
    assert event == "live_admission_gate_refused"
    assert fields == {"entry": entry, "reason_code": "promotion_receipt_expired"}
    assert verified is VERIFIED


@pytest.mark.parametrize("entry", ENTRIES)
def test_the_date_of_the_mounted_list_counts_not_that_of_the_start(
    runner: Running, entry: str
) -> None:
    runner.now = runner.host.now + timedelta(hours=72)
    assert runner.gate(entry) == "revocation_list_expired"
    runner.host.publish(11, issued=runner.now)
    assert runner.gate(entry) is None


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", VECTORS["revocation_order"])
def test_a_new_revocation_stops_new_starts(runner: Running, entry: str, kind: str) -> None:
    runner.host.publish(11, kind)
    assert runner.gate(entry) == f"revoked_{kind}"
    # Also once that list is old.
    runner.now += timedelta(days=4)
    assert runner.gate(entry) == f"revoked_{kind}"


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("how", DAMAGES)
def test_an_unusable_list_refuses_a_start_and_a_known_match_goes_first(
    runner: Running, entry: str, how: str, broken_verifier
) -> None:
    code = damage(runner, how)
    if how == "verifier":
        broken_verifier(how)
    assert runner.gate(entry) == code
    assert runner.waits == (1 if how in ("no list", "no bundle", "no pair") else 0)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("how", DAMAGES)
@pytest.mark.parametrize("age", [timedelta(), timedelta(days=5)], ids=["fresh", "old"])
def test_a_match_that_is_known_goes_before_any_fault_of_the_mounted_list(
    runner: Running, entry: str, how: str, age: timedelta, broken_verifier
) -> None:
    runner.host.publish(31, "candidate_digest")
    runner.check()
    damage(runner, how)
    broken_verifier(how)
    runner.now += age
    assert runner.gate(entry) == "revoked_candidate_digest"


@pytest.mark.parametrize("entry", ENTRIES)
def test_an_older_list_is_a_rollback_whatever_it_says(runner: Running, entry: str) -> None:
    runner.host.publish(40)
    assert runner.gate(entry) is None
    runner.host.publish(35, "candidate_digest")
    assert runner.gate(entry) == "revocation_sequence_rollback"
    assert runner.said("runtime_revocation_stale_hit") == {
        "reason_code": "revoked_candidate_digest",
        "stale_sequence": 35,
        "revocation_sequence": 40,
    }
    assert runner.seen() == (40, 40)


@pytest.mark.parametrize("entry", ENTRIES)
def test_an_older_list_does_not_lift_a_revocation(runner: Running, entry: str) -> None:
    runner.host.publish(40, "candidate_digest")
    runner.check()
    runner.host.publish(35)
    assert runner.gate(entry) == "revoked_candidate_digest"


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_newer_list_lifts_a_revocation(runner: Running, entry: str) -> None:
    runner.host.publish(31, "candidate_digest")
    runner.check()
    runner.host.publish(40)
    assert runner.gate(entry) is None
    assert runner.seen() == (40, 40)


@pytest.mark.parametrize("entry", ENTRIES)
def test_the_kept_list_counts_when_the_number_could_not_be_written(
    runner: Running, entry: str, monkeypatch
) -> None:
    """The one case that tells a judgement by the file from one by all that was seen.

    The write keeps failing up to and including this start, or the start itself would
    repair the number first.
    """
    runner.host.publish(30)
    runner.check()
    monkeypatch.setattr(revocation, "write_high_water", failing)
    runner.host.publish(40)
    runner.check()
    assert runner.seen() == (40, 30)
    runner.host.publish(35, "candidate_digest")
    assert runner.gate(entry) == "revocation_sequence_rollback"
    assert runner.events().count("revocation_state_write_failed") == 1


def failing(*_: object) -> None:
    raise OSError("no space")


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_damaged_number_on_disk_refuses_no_start(runner: Running, entry: str) -> None:
    runner.host.state_file.write_bytes(b"damaged")
    assert runner.gate(entry) is None
    assert runner.signed == []
    runner.check()
    assert runner.host.written() == 10
    assert runner.events() == ["revocation_state_rewritten"]


def test_a_signed_list_that_is_no_list_refuses_a_start(runner: Running) -> None:
    raw = b'{"schema_version": 1}'
    runner.host.inputs.revocation_list.write_bytes(raw)
    runner.host.inputs.revocation_bundle.write_bytes(
        runner.host.authority.sign(raw, RUN_REVOCATION)
    )
    assert runner.gate() == "revocation_verifier_error"


def test_a_list_from_the_future_refuses_a_start(runner: Running) -> None:
    runner.host.publish(11, issued=runner.now + timedelta(minutes=6))
    assert runner.gate() == "revocation_window_invalid"


@pytest.mark.parametrize("code", VECTORS["live_gate_codes"])
def test_every_published_code_makes_a_final_refusal(code: str) -> None:
    refusal = LiveAdmissionRefused(code)
    assert refusal.reason_code == f"live_admission_refused:{code}"
    assert all(_CLOSED_CODE.fullmatch(part) for part in refusal.reason_code.split(":"))


@pytest.mark.parametrize("how", DAMAGES)
def test_a_start_uses_only_published_codes(runner: Running, how: str, broken_verifier) -> None:
    damage(runner, how)
    broken_verifier(how)
    assert runner.gate() in VECTORS["live_gate_codes"]


# A restart after a crash. Only a revocation keeps a deployment down.


@pytest.mark.parametrize("days", [0, 5])
def test_a_revocation_keeps_a_crashed_deployment_down(runner: Running, days: int) -> None:
    runner.host.publish(11, "receipt_a")
    runner.now += timedelta(days=days)
    assert runner.crash() == "revoked_receipt_a"
    assert runner.said("live_admission_gate_refused") == {
        "entry": "supervised_restart",
        "reason_code": "revoked_receipt_a",
    }


def test_age_does_not_keep_a_crashed_deployment_down(runner: Running) -> None:
    runner.now += timedelta(days=60)
    assert runner.crash() is None
    assert "runtime_revocation_list_expiring" in runner.events()
    assert "runtime_revocation_check_unavailable" not in runner.events()


@pytest.mark.parametrize("how", DAMAGES)
def test_an_unusable_list_does_not_either_but_it_is_said(
    runner: Running, how: str, broken_verifier
) -> None:
    code = damage(runner, how)
    broken_verifier(how)
    runner.now += timedelta(days=4)
    assert runner.crash() is None
    assert runner.said("runtime_revocation_check_unavailable") == {
        "reason_code": code,
        "revocation_sequence": 10,
        "expired_for_seconds": 24 * 3600,
    }


@pytest.mark.parametrize("how", DAMAGES)
@pytest.mark.parametrize("days", [0, 5])
def test_a_known_revocation_keeps_it_down_whatever_is_mounted(
    runner: Running, how: str, days: int, broken_verifier
) -> None:
    runner.host.publish(31, "source_revision")
    runner.check()
    damage(runner, how)
    broken_verifier(how)
    runner.now += timedelta(days=days)
    assert runner.crash() == "revoked_source_revision"


def test_an_older_list_neither_keeps_down_nor_lets_up(runner: Running) -> None:
    runner.host.publish(40)
    runner.check()
    runner.host.publish(35, "candidate_digest")
    assert runner.crash() is None
    assert "runtime_revocation_stale_hit" in runner.events()
    assert runner.seen() == (40, 40)
    runner.host.publish(41, "candidate_digest")
    runner.check()
    runner.host.publish(35)
    assert runner.crash() == "revoked_candidate_digest"


def test_a_lifted_revocation_lets_it_up(runner: Running) -> None:
    runner.host.publish(31, "candidate_digest")
    runner.check()
    runner.host.publish(40)
    assert runner.crash() is None
    assert runner.seen() == (40, 40)


def test_the_second_look_is_a_full_one(runner: Running) -> None:
    missing = runner.host.inputs.revocation_list
    for sequence, revoked in ((41, ()), (42, ("candidate_digest",))):
        runner.host.publish(sequence, *revoked)
        raw = missing.read_bytes()
        missing.unlink()
        runner.during = lambda raw=raw: missing.write_bytes(raw)
        assert runner.crash() == ("revoked_candidate_digest" if revoked else None)
        assert runner.seen() == (sequence, sequence)


def test_an_error_nobody_expected_does_not_escape(runner: Running, monkeypatch) -> None:
    async def broken() -> None:
        raise RuntimeError("x")

    monkeypatch.setattr(runner.ledger, "look", broken)
    assert runner.crash() is None
    assert runner.gate() == "revocation_verifier_error"
    runner.ledger.current = None
    assert runner.crash() is None


# What is kept


def test_a_restart_of_the_runner_does_not_accept_an_older_list(runner: Running) -> None:
    for look in (runner.check, runner.gate, runner.crash):
        above = runner.host.written() + 10
        runner.host.publish(above)
        look()
        runner.host.publish(above - 1)
        runner.start()
        decision = runner.live_admission.decision
        assert decision.reason_code == "revocation_sequence_rollback"
        assert runner.gate("startup_recovery") == "admission_not_accepted"
        runner.host.publish(above)
        runner.start()


def test_the_file_is_written_before_the_list_is_kept(runner: Running, monkeypatch) -> None:
    class Killed(BaseException):
        pass

    ledger = type(runner.ledger)
    plain = ledger.__setattr__

    def kill(self: Any, name: str, value: Any) -> None:
        if name == "current":
            raise Killed
        plain(self, name, value)

    monkeypatch.setattr(ledger, "__setattr__", kill, raising=False)
    runner.host.publish(31, "candidate_digest")
    with pytest.raises(Killed):
        runner.gate()
    monkeypatch.undo()
    assert runner.host.written() == 31


def test_the_same_list_is_not_written_again(runner: Running, monkeypatch) -> None:
    runner.check()
    monkeypatch.setattr(revocation, "write_high_water", lambda *_: pytest.fail("written again"))
    runner.check()
    runner.gate()


def test_a_failed_write_is_tried_again_whatever_is_mounted_then(
    runner: Running, monkeypatch
) -> None:
    runner.host.publish(31)
    with monkeypatch.context() as patch:
        patch.setattr(revocation, "write_high_water", failing)
        runner.check()
        runner.check()
    assert runner.events().count("revocation_state_write_failed") == 1
    assert runner.seen() == (31, 10)
    runner.host.publish(30)
    runner.check()
    assert runner.seen() == (31, 31)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("swapped", [True, False])
def test_two_readers_that_finish_in_the_other_order(
    runner: Running, entry: str, swapped: bool
) -> None:
    """The start reads 35 first and finishes last, after 40 was accepted.

    Finishing last with the smaller number is what tells this from a ledger that just keeps
    the last answer, or that writes from the thread. With 40 mounted by then the start looks
    again and goes by 40. With 35 still mounted it is a real rollback.
    """
    ledger, plain = runner.ledger, runner.ledger._look
    reading, accepted = threading.Event(), threading.Event()
    looks = 0

    def slow() -> Any:
        nonlocal looks
        looks += 1
        result = plain()
        if looks == 1:
            reading.set()
            assert accepted.wait(10)
        return result

    async def both() -> str | None:
        ledger._look = slow
        runner.host.publish(35)
        start = asyncio.create_task(
            runner.live_admission.refusal(entry=entry, verified=VERIFIED)  # type: ignore[arg-type]
        )
        await asyncio.to_thread(reading.wait, 10)
        runner.host.publish(40)
        await runner.live_admission.check()
        if not swapped:
            runner.host.publish(35)
        accepted.set()
        return await start

    assert asyncio.run(both()) == (None if swapped else "revocation_sequence_rollback")
    assert runner.seen() == (40, 40)


# The regular check


def test_a_running_deployment_is_not_touched_but_a_person_is_told(runner: Running) -> None:
    runner.host.publish(31, "candidate_digest")
    runner.check()
    fields = runner.said("runtime_admission_revoked")
    assert fields["reason_code"] == "revoked_candidate_digest"
    assert fields["revocation_sequence"] == 31
    assert "stop them" in fields["action"]
    health = runner.live_admission.health()
    assert health["live_admission"] == "accepted"
    assert health["runtime_admission"]["revoked"] == {
        "reason_code": "revoked_candidate_digest",
        "revocation_sequence": 31,
    }
    # And it stays said when an older file comes back.
    runner.host.publish(30)
    runner.check()
    assert runner.live_admission.health()["runtime_admission"]["revoked"] is not None


def test_a_bad_mounted_file_is_said_before_a_restart_meets_it(runner: Running) -> None:
    runner.host.run_promotion["trigger"] = "push"
    runner.host.promote()
    runner.check()
    refused = runner.said("runtime_admission_mounted_refused")
    assert refused["reason_code"] == "promotion_identity_mismatch"
    health = runner.live_admission.health()
    assert health["live_admission"] == "accepted"
    assert health["runtime_admission"]["mounted"] == "refused(promotion_identity_mismatch)"


def test_an_older_mounted_list_is_said_too(runner: Running, monkeypatch) -> None:
    monkeypatch.setattr(revocation, "write_high_water", failing)
    runner.host.publish(31)
    runner.check()
    runner.host.publish(30)
    runner.check()
    # On disk the number is still 10, so only this process knows that 30 is old.
    refused = runner.said("runtime_admission_mounted_refused")
    assert refused["reason_code"] == "revocation_sequence_rollback"


def test_what_is_about_to_run_out_is_said_once(runner: Running) -> None:
    runner.now = runner.host.now + timedelta(hours=48)
    runner.check()
    assert runner.events() == []
    runner.now += timedelta(seconds=1)
    runner.check()
    runner.now += timedelta(hours=1)
    runner.check()
    assert runner.events() == ["runtime_revocation_list_expiring"]
    runner.host.publish(11, issued=runner.now)
    runner.check()
    runner.now = runner.host.now + timedelta(days=25, seconds=1)
    runner.host.publish(12, issued=runner.now)
    runner.check()
    runner.check()
    assert runner.events() == [
        "runtime_revocation_list_expiring",
        "runtime_promotion_receipt_expiring",
    ]


def test_a_start_says_what_is_about_to_run_out(runner: Running) -> None:
    runner.now = runner.host.now + timedelta(hours=49)
    assert runner.gate() is None
    assert runner.events() == ["runtime_revocation_list_expiring"]


def test_a_renewed_receipt_shows_without_a_restart(runner: Running) -> None:
    host, old = runner.host, runner.live_admission.health()["promotion_expires_at"]
    runner.now = host.now = host.now + timedelta(days=27)
    host.a, host.b = host.dated(cases.deployed("{}")), host.dated(cases.tested())
    for name in ("promoted_at", "expires_at"):
        moved = datetime.fromisoformat(host.promotion[name]) + timedelta(days=27)
        host.promotion[name] = text(moved)
    runner.host.promote()
    runner.host.publish(20)
    runner.check()
    health = runner.live_admission.health()
    assert health["promotion_expires_at"] == old
    assert health["runtime_admission"]["mounted"] == "accepted"
    mounted = datetime.fromisoformat(health["runtime_admission"]["mounted_promotion_expires_at"])
    assert mounted - datetime.fromisoformat(old) == timedelta(days=27)
    assert runner.events() == []


def test_a_lasting_state_is_repeated_locally_but_signed_once(runner: Running, capsys) -> None:
    runner.host.publish(31, "candidate_digest")
    runner.check()
    signed = list(runner.events())
    capsys.readouterr()
    runner.monotonic += 3599
    runner.check()
    assert "runtime_admission_revoked" not in capsys.readouterr().out
    runner.monotonic += 1
    runner.check()
    assert "runtime_admission_revoked" in capsys.readouterr().out
    assert runner.events() == signed
    runner.host.publish(32, "source_revision")
    runner.check()
    assert runner.events().count("runtime_admission_revoked") == 2


def test_a_state_is_signed_as_soon_as_a_deployment_can_carry_it(runner: Running) -> None:
    runner.live = False
    runner.host.publish(31, "candidate_digest")
    runner.check()
    assert runner.signed == []
    runner.live = True
    runner.check()
    runner.check()
    assert runner.events().count("runtime_admission_revoked") == 1


def test_a_log_that_cannot_be_signed_changes_no_answer(runner: Running, capsys) -> None:
    def broken(*_: object) -> bool:
        raise RuntimeError("x")

    runner.alarms.sign = broken
    runner.host.publish(11, "candidate_digest")
    assert runner.gate() == "revoked_candidate_digest"
    assert "runtime_admission_fact_failed" in capsys.readouterr().out


def test_the_watch_goes_on_after_a_failed_check(runner: Running, monkeypatch) -> None:
    checks = 0

    async def run() -> None:
        stop = asyncio.Event()

        async def check() -> None:
            nonlocal checks
            checks += 1
            if checks == 3:
                stop.set()
            raise RuntimeError("x")

        monkeypatch.setattr(runner.live_admission, "check", check)
        await runner.live_admission.watch(stop, interval=0.001)

    asyncio.run(asyncio.wait_for(run(), 5))
    assert checks == 3


# The number on disk, while the runner runs


@pytest.mark.parametrize("raw", [b"damaged", b'{"schema_version":1,"sequence":5}', None])
def test_a_damaged_or_lowered_number_is_put_back(runner: Running, raw: bytes | None) -> None:
    runner.host.publish(31)
    runner.check()
    if raw is None:
        runner.host.state_file.unlink()
    else:
        runner.host.state_file.write_bytes(raw)
    # Not from what is mounted: that is an older list here.
    runner.host.publish(20)
    runner.check()
    assert runner.host.written() == 31
    assert runner.said("revocation_state_rewritten")["revocation_sequence"] == 31


def test_a_raised_number_is_believed_and_said(runner: Running) -> None:
    runner.host.state_file.write_bytes(b'{"schema_version":1,"sequence":50}')
    runner.check()
    assert runner.said("revocation_state_raised_externally") == {
        "stored_sequence": 50,
        "known_sequence": 10,
    }
    assert runner.gate() == "revocation_sequence_rollback"
    assert runner.host.written() == 50


def test_a_start_that_could_not_read_the_number_leaves_it_to_a_person(runner: Running) -> None:
    runner.host.state_file.write_bytes(b"damaged")
    runner.start()
    assert runner.live_admission.decision.reason_code == "revocation_state_unreadable"
    runner.host.publish(99)
    runner.check()
    assert runner.ledger.current is None
    assert runner.host.state_file.read_bytes() == b"damaged"
    assert runner.said("runtime_admission_mounted_refused")["reason_code"] == (
        "revocation_state_unreadable"
    )
    runner.start()
    assert runner.live_admission.decision.reason_code == "revocation_state_unreadable"


# Whether a restart right now would lose something


@pytest.mark.parametrize("behind", [False, "never written", "rewrite failed"])
@pytest.mark.parametrize("older", [False, True])
@pytest.mark.parametrize("unusable", [False, True])
def test_what_a_restart_now_would_cost(
    runner: Running, monkeypatch, behind: Any, older: bool, unusable: bool
) -> None:
    runner.host.publish(30)
    runner.check()
    if behind == "never written":
        monkeypatch.setattr(revocation, "write_high_water", failing)
    runner.host.publish(40)
    runner.check()
    if behind == "rewrite failed":
        monkeypatch.setattr(revocation, "write_high_water", failing)
        runner.host.state_file.write_bytes(b"damaged")
        runner.check()
        assert runner.ledger.high_water == runner.ledger.current.sequence
    if older:
        runner.host.publish(35)
        runner.check()
    if unusable:
        runner.host.inputs.revocation_list.unlink()
        runner.check()
    assert runner.ledger.restart_risk() == RestartRisk(
        loses_revocations=bool(behind) and older, would_be_refused=unusable
    )
    health = runner.live_admission.health()["runtime_admission"]
    assert health["restart_loses_revocations"] is (bool(behind) and older)
    assert health["restart_would_be_refused"] is unusable


def test_nothing_given_is_nothing_to_watch(tmp_path: Path) -> None:
    live = LiveAdmission(evaluate(AdmissionInputs(), tmp_path))
    asyncio.run(live.check())
    assert live.health()["live_admission"] == "absent"


def test_order_probe_checks_the_latest_verified_revocation_and_never_grants_on_absence(
    runner: Running,
) -> None:
    assert asyncio.run(not_admitted().probe_refusal()) == "admission_not_accepted"
    assert asyncio.run(runner.live_admission.probe_refusal()) is None
    kind = VECTORS["revocation_order"][0]
    runner.host.publish(11, kind)
    assert asyncio.run(runner.live_admission.probe_refusal()) == f"revoked_{kind}"
