"""What a start decides about live, from the seven signed inputs. Every signature is real."""

from __future__ import annotations

import asyncio
import json
import stat
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from custos.core import runtime_admission as subject
from custos.core import runtime_revocation
from custos.core.live_admission import LiveAdmission
from custos.core.runtime_admission import (
    LINE_PREFIX,
    PREFLIGHT_MARGIN,
    AdmissionInputs,
    evaluate,
    preflight,
    reason_class,
)
from custos.core.runtime_identity import RuntimeIdentityError
from custos.core.signed_admission import unique_members
from tests.live_admission_fixture import (
    CAPABILITY,
    ENGINE_VERSION,
    IMAGE,
    REVISION,
    RUN_PROMOTION,
    RUN_REVOCATION,
    Host,
    running_image,
)
from tests.signed_file_fixture import Authority
from tests.workflow_shape import ROOT

VECTORS = json.loads((ROOT / "docs/authority/runtime-admission-vectors-v1.json").read_text())


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


@pytest.fixture
def host(tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch) -> Host:
    running_image(monkeypatch, tmp_path)
    return Host(tmp_path / "host", authority)


def refused(admission: Any, code: str) -> None:
    decision = admission.decision
    assert (decision.outcome, decision.reason_code) == ("refused", code)
    assert decision.reason_class == reason_class(code)


def test_a_complete_admission_is_accepted_with_what_it_rests_on(host: Host) -> None:
    decision = host.evaluate().decision
    assert (decision.outcome, decision.reason_code, decision.reason_class) == (
        "accepted",
        None,
        "none",
    )
    assert decision.subject() == host.subject()
    assert decision.promotion_expires_at == host.now + timedelta(days=28)
    assert decision.revocation_expires_at == host.now + timedelta(hours=72)
    assert decision.revocation_sequence == 10


def test_the_reason_classes_are_the_published_ones() -> None:
    for name, codes in VECTORS["startup_reasons"].items():
        assert {reason_class(code) for code in codes} == {name}
    assert reason_class("promotion_receipt_expiring") == "aged"


# What is given


def test_nothing_given_is_absent_and_not_refused(tmp_path: Path) -> None:
    decision = evaluate(AdmissionInputs(), tmp_path).decision
    assert (decision.outcome, decision.reason_code, decision.reason_class) == (
        "absent",
        "inputs_absent",
        "absent",
    )


@pytest.mark.parametrize("name", list(subject.ENVIRONMENT))
def test_each_missing_input_is_named(host: Host, name: str) -> None:
    values = {row: getattr(host.inputs, row) for row in subject.ENVIRONMENT if row != name}
    host.inputs = AdmissionInputs(**values)
    refused(host.evaluate(), f"input_missing_{name}")


FILES = [name for name in subject.ENVIRONMENT if name not in ("image_digest", "source_revision")]


@pytest.mark.parametrize("name", FILES)
def test_a_given_path_without_a_readable_file_is_refused(host: Host, name: str) -> None:
    getattr(host.inputs, name).unlink()
    code = "trusted_root_unreadable" if name == "sigstore_trusted_root" else f"input_missing_{name}"
    refused(host.evaluate(), code)


@pytest.mark.parametrize("name", ["promotion_receipt", "revocation_list"])
def test_a_link_is_not_followed(host: Host, name: str) -> None:
    path = getattr(host.inputs, name)
    target = path.with_name("target")
    path.rename(target)
    path.symlink_to(target)
    refused(host.evaluate(), f"input_missing_{name}")


def test_all_inputs_without_a_state_root_are_refused(host: Host) -> None:
    refused(evaluate(host.inputs, None), "production_state_root_required")


def test_the_environment_names_every_input_and_an_option_goes_first(host: Host) -> None:
    environment = {name: f"  {value}\n" for name, value in host.environment().items()}
    given = AdmissionInputs.from_environment(environment)
    assert given == host.inputs
    other = AdmissionInputs(image_digest="sha256:" + "1" * 64)
    assert other.over(given).image_digest == other.image_digest
    assert other.over(given).promotion_receipt == given.promotion_receipt
    for name in environment:
        blank = AdmissionInputs.from_environment({**environment, name: " \t"})
        assert len(blank.missing) == 1


def test_the_declared_image_does_not_fill_in_the_admitted_one() -> None:
    given = AdmissionInputs.from_environment({"CUSTOS_RUNTIME_IMAGE_DIGEST": IMAGE})
    assert not given.given


# The trusted root and the running image


@pytest.mark.parametrize(
    "raw,code",
    [
        (b"not json", "trusted_root_malformed"),
        (b"{}", "trusted_root_malformed"),
        (b'{"tlogs":[],"tlogs":[]}', "trusted_root_duplicate_key"),
    ],
)
def test_a_bad_trusted_root_is_refused(host: Host, raw: bytes, code: str) -> None:
    host.inputs.sigstore_trusted_root.write_bytes(raw)
    refused(host.evaluate(), code)


@pytest.mark.parametrize(
    "change,code",
    [
        ({"image_digest": "a" * 64}, "image_digest_malformed"),
        ({"image_digest": "sha256:" + "A" * 64}, "image_digest_malformed"),
        ({"source_revision": "b" * 39}, "source_revision_malformed"),
        ({"source_revision": "c" * 40}, "running_revision_mismatch"),
        ({"image_digest": "sha256:" + "c" * 64}, "candidate_binding_mismatch"),
    ],
)
def test_the_deployment_has_to_name_this_image(host: Host, change: dict, code: str) -> None:
    host.inputs = AdmissionInputs(**change).over(host.inputs)
    refused(host.evaluate(), code)


def test_the_running_image_cannot_claim_another_revision(host: Host, monkeypatch) -> None:
    file = host.root / "revision"
    monkeypatch.setattr(subject, "RUNTIME_SOURCE_REVISION_FILE", file)
    refused(host.evaluate(), "running_revision_unavailable")
    file.write_text("e" * 40)
    refused(host.evaluate(), "running_revision_mismatch")


def test_another_engine_or_platform_was_not_accepted(host: Host, monkeypatch) -> None:
    monkeypatch.setattr(subject, "_platform", lambda: "linux/arm64")
    refused(host.evaluate(), "platform_not_admitted")
    monkeypatch.setattr(subject, "installed_engine_version", lambda: ENGINE_VERSION + "1")
    refused(host.evaluate(), "engine_version_mismatch")

    def missing() -> str:
        raise RuntimeIdentityError("runtime_engine_unavailable", "none")

    monkeypatch.setattr(subject, "installed_engine_version", missing)
    refused(host.evaluate(), "engine_version_mismatch")


# The promotion and the two acceptances inside it


def test_changed_bytes_of_the_promotion_are_refused(host: Host) -> None:
    raw = host.inputs.promotion_receipt.read_bytes()
    host.inputs.promotion_receipt.write_bytes(raw + b" ")
    refused(host.evaluate(), "promotion_signature_invalid")


SIGNERS = {
    "another repository": {"repository": "https://github.com/example/other"},
    "another branch": {"source_ref": "refs/heads/feature"},
    "a push": {"trigger": "push"},
    "another issuer": {"issuer": "https://issuer.example.invalid"},
    "a machine of its own": {"runner_environment": "self-hosted"},
    "another workflow": {
        "identity": RUN_PROMOTION["identity"].replace("promote-runtime-candidate", "release")
    },
}


@pytest.mark.parametrize("change", SIGNERS.values(), ids=SIGNERS)
@pytest.mark.parametrize("name", ["promotion", "a", "b"])
def test_every_signature_must_come_from_its_own_workflow(
    host: Host, name: str, change: dict
) -> None:
    run = getattr(host, f"run_{name}")
    run.update(change)
    host.promote()
    kind = "promotion" if name == "promotion" else f"receipt_{name}"
    refused(host.evaluate(), f"{kind}_identity_mismatch")


@pytest.mark.parametrize("slot", ["crucible_acceptance", "custos_runtime_acceptance"])
def test_a_good_outer_signature_does_not_cover_for_an_inner_one(host: Host, slot: str) -> None:
    rows = host.promotion["inputs"]
    other = next(name for name in rows if name not in ("publication", slot))
    rows[slot]["sigstore_bundle_base64"] = rows[other]["sigstore_bundle_base64"]
    host.write_promotion(json.dumps(host.promotion).encode())
    kind = "receipt_a" if slot == "crucible_acceptance" else "receipt_b"
    refused(host.evaluate(), f"{kind}_signature_invalid")


def test_one_acceptance_cannot_take_both_places(host: Host) -> None:
    rows = host.promotion["inputs"]
    rows["crucible_acceptance"] = rows["custos_runtime_acceptance"]
    host.write_promotion(json.dumps(host.promotion).encode())
    refused(host.evaluate(), "acceptance_identities_not_distinct")


def test_a_signed_document_is_still_read_strictly(host: Host) -> None:
    good = json.dumps(host.promotion)
    host.write_promotion(good.replace("{", '{"status":"PROMOTED_UNCHANGED",', 1).encode())
    refused(host.evaluate(), "document_duplicate_key")
    host.write_promotion(json.dumps({**host.promotion, "extra": 1}).encode())
    refused(host.evaluate(), "document_shape_differs")


# Time


def test_an_admission_ends_at_the_second_it_states(host: Host) -> None:
    ends = host.now + timedelta(days=28)
    host.publish(11, issued=ends - timedelta(hours=1))
    assert host.evaluate(now=ends - timedelta(seconds=1)).decision.accepted
    late = host.evaluate(now=ends)
    refused(late, "promotion_receipt_expired")
    assert late.decision.reason_class == "aged"


def test_a_list_ends_at_the_second_it_states(host: Host) -> None:
    ends = host.now + timedelta(hours=72)
    assert host.evaluate(now=ends - timedelta(seconds=1)).decision.accepted
    refused(host.evaluate(now=ends), "revocation_list_expired")


def test_files_from_the_future_are_refused(host: Host) -> None:
    host.publish(11, issued=host.now + timedelta(minutes=5))
    assert host.evaluate().decision.accepted
    host.publish(11, issued=host.now + timedelta(minutes=5, seconds=1))
    refused(host.evaluate(), "timestamp_in_future")


def test_a_list_from_the_future_is_named_before_an_old_promotion(host: Host) -> None:
    late = host.now + timedelta(days=40)
    host.publish(11, issued=late + timedelta(hours=1))
    refused(host.evaluate(now=late), "timestamp_in_future")


def test_the_number_is_replaced_in_one_step(host: Host) -> None:
    host.admit()
    with host.state_file.open() as before:
        host.publish(11)
        host.admit()
        assert json.load(before)["sequence"] == 10
    assert host.written() == 11
    assert [row.name for row in host.state_file.parent.iterdir()] == [host.state_file.name]


def test_a_wrong_signature_is_named_before_an_old_document(host: Host) -> None:
    late = host.now + timedelta(days=40)
    host.run_a["trigger"] = "push"
    host.promote()
    decision = host.evaluate(now=late).decision
    assert (decision.reason_code, decision.reason_class) == (
        "receipt_a_identity_mismatch",
        "invalid",
    )


# The revocation list


@pytest.mark.parametrize("kind", VECTORS["revocation_order"])
def test_a_list_that_names_this_runtime_refuses_it(host: Host, kind: str) -> None:
    host.publish(11, kind)
    refused(host.evaluate(), f"revoked_{kind}")
    # Also once the list itself is old.
    refused(host.evaluate(now=host.now + timedelta(days=5)), f"revoked_{kind}")


def test_several_matches_give_one_reason_in_a_fixed_order(host: Host) -> None:
    host.publish(11, *reversed(VECTORS["revocation_order"]))
    refused(host.evaluate(), "revoked_candidate_digest")
    host.publish(12, "promotion_receipt", "receipt_a", "receipt_b")
    refused(host.evaluate(), "revoked_receipt_b")


def test_only_the_revocation_workflow_may_sign_a_list(host: Host) -> None:
    host.publish(11, run={**RUN_REVOCATION, "trigger": "schedule"})
    assert host.evaluate().decision.accepted
    for change in ({"trigger": "push"}, dict(RUN_PROMOTION), *list(SIGNERS.values())[3:]):
        host.publish(11, run={**RUN_REVOCATION, **change})
        refused(host.evaluate(), "revocation_identity_mismatch")


def test_a_list_valid_for_too_long_is_refused(host: Host) -> None:
    host.publish(11, "candidate_digest", valid=timedelta(hours=72, seconds=1))
    refused(host.evaluate(), "revocation_window_invalid")


def test_a_start_remembers_the_highest_number(host: Host) -> None:
    host.publish(31)
    assert host.admit().high_water == host.written() == 31
    assert stat.S_IMODE(host.state_file.stat().st_mode) == 0o600
    host.publish(31)
    assert host.admit().decision.accepted
    host.publish(30)
    refused(host.admit(), "revocation_sequence_rollback")
    assert host.written() == 31


def test_a_refused_start_remembers_the_list_as_well(host: Host) -> None:
    host.publish(31, "candidate_digest")
    refused(host.admit(), "revoked_candidate_digest")
    host.publish(30)
    refused(host.admit(), "revocation_sequence_rollback")
    # Also when the receipts are the reason.
    host.publish(32)
    host.run_a["trigger"] = "push"
    host.promote()
    refused(host.admit(), "receipt_a_identity_mismatch")
    assert host.written() == 32


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{}",
        b'{"schema_version":1,"sequence":"31"}',
        b'{"schema_version":1,"sequence":31,"sequence":1}',
        b'{"schema_version":1,"sequence":0}',
    ],
)
def test_a_damaged_number_is_never_taken_for_zero(host: Host, raw: bytes) -> None:
    host.state_file.parent.mkdir()
    host.state_file.write_bytes(raw)
    refused(host.admit(), "revocation_state_unreadable")
    assert host.state_file.read_bytes() == raw


def test_a_number_that_cannot_be_written_does_not_change_the_answer(
    host: Host, monkeypatch
) -> None:
    def full(*_: object) -> None:
        raise OSError("no space")

    monkeypatch.setattr(subject, "write_high_water", full)
    admission = host.admit()
    assert admission.decision.accepted
    assert (admission.high_water, admission.listing.sequence) == (0, 10)


def test_a_pair_that_is_just_being_replaced_is_read_once_more(host: Host) -> None:
    old = host.inputs.revocation_list.read_bytes()
    host.publish(11)
    new = host.inputs.revocation_list.read_bytes()
    host.inputs.revocation_list.write_bytes(old)
    waited: list[float] = []

    def swap(seconds: float) -> None:
        waited.append(seconds)
        host.inputs.revocation_list.write_bytes(new)

    assert host.evaluate(pause=swap).decision.revocation_sequence == 11
    assert waited == [1.0]
    host.inputs.revocation_list.write_bytes(old)
    refused(host.evaluate(), "revocation_signature_invalid")


# The answer never becomes an exception


def test_an_unexpected_error_closes_live_and_says_only_its_type(
    host: Host, monkeypatch, capsys
) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("detail that stays inside")

    monkeypatch.setattr(subject, "read_promotion", broken)
    refused(host.evaluate(), "admission_internal_error")
    said = capsys.readouterr().out
    assert "RuntimeError" in said and "detail" not in said
    monkeypatch.undo()


def test_an_unexpected_error_of_the_verifier_closes_live(host: Host, monkeypatch) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("x")

    monkeypatch.setattr(runtime_revocation, "read_revocation_list", broken)
    refused(host.evaluate(), "admission_internal_error")


# The line


def test_the_line_has_a_closed_form_and_no_path(host: Host) -> None:
    for admission in (host.evaluate(), evaluate(AdmissionInputs(), None)):
        line = admission.decision.line("receipts")
        assert line.startswith(LINE_PREFIX) and "\n" not in line
        value = json.loads(line.removeprefix(LINE_PREFIX), object_pairs_hook=unique_members)
        assert set(value) == {
            "stage",
            "outcome",
            "reason_code",
            "reason_class",
            "promotion_receipt_sha256",
            "candidate_digest",
            "source_revision",
            "expires_at",
            "revocation_expires_at",
            "revocation_sequence",
            "checked_at",
        }
        assert str(host.root) not in line
    accepted = json.loads(host.evaluate().decision.line("receipts").removeprefix(LINE_PREFIX))
    assert accepted["candidate_digest"] == IMAGE
    assert accepted["source_revision"] == REVISION
    assert accepted["expires_at"].endswith("Z")
    refusal = host.evaluate().decision.refuse("runtime_identity_not_admitted")
    assert json.loads(refusal.line("binding").removeprefix(LINE_PREFIX))["stage"] == "binding"


# Before a planned restart


@pytest.fixture
def capability(host: Host, monkeypatch) -> Path:
    """A published capability that declares the admitted image."""
    observed = {
        "distribution": "oci_image",
        "image_digest": IMAGE,
        "source_revision": REVISION,
        "engine": "nautilus",
        "engine_version": ENGINE_VERSION,
    }
    golden = ROOT / "docs/authority/runner-fact-capability-receipt-golden-v1.json"
    path = host.root / "capability.json"
    path.write_bytes(golden.read_bytes())
    monkeypatch.setattr(subject, "observe_runtime_identity", lambda _environ: observed)
    declared: dict[str, Any] = dict(observed)

    class Loaded:
        capability_manifest = {**CAPABILITY, "runtime": declared}

    from custos.core.runner_fact import RunnerCapabilityReceipt

    monkeypatch.setattr(RunnerCapabilityReceipt, "load", staticmethod(lambda _path: Loaded))
    host.declared = declared  # type: ignore[attr-defined]
    return path


def ask(host: Host, capability: Path, **changes: Any) -> Any:
    options = {"now": host.now, "pause": lambda _seconds: None, **changes}
    return preflight(host.inputs, host.state_root, capability, **options)


def test_the_preflight_accepts_what_a_start_would_and_writes_nothing(
    host: Host, capability: Path
) -> None:
    assert ask(host, capability).accepted
    assert not host.state_file.exists()


def test_the_preflight_refuses_what_a_start_would(host: Host, capability: Path) -> None:
    host.publish(31)
    host.admit()
    host.publish(30)
    assert ask(host, capability).reason_code == "revocation_sequence_rollback"
    assert host.written() == 31
    host.publish(32)
    host.run_promotion["trigger"] = "push"
    host.promote()
    assert ask(host, capability).reason_code == "promotion_identity_mismatch"
    assert host.written() == 31


def test_the_preflight_wants_time_to_spare(host: Host, capability: Path) -> None:
    assert PREFLIGHT_MARGIN == timedelta(hours=24)
    last = host.now + timedelta(hours=48)
    assert ask(host, capability, now=last - timedelta(seconds=1)).accepted
    short = ask(host, capability, now=last)
    assert (short.outcome, short.reason_code) == ("refused", "revocation_list_expiring")
    host.publish(11, issued=host.now + timedelta(days=27))
    short = ask(host, capability, now=host.now + timedelta(days=27))
    assert short.reason_code == "promotion_receipt_expiring"


def test_a_running_runner_is_asked_about_what_is_mounted_now(host: Host, capability: Path) -> None:
    now = [host.now]
    options = {"state_root": host.state_root, "clock": lambda: now[0], "pause": lambda _s: None}
    running = LiveAdmission(host.admit(), capability=capability, **options)
    assert asyncio.run(running.restart_refusal()) is None
    now[0] = host.now + timedelta(hours=48)
    assert asyncio.run(running.restart_refusal()) == "revocation_list_expiring"
    now[0] = host.now
    host.publish(11, "candidate_digest")
    assert asyncio.run(running.restart_refusal()) == "revoked_candidate_digest"
    assert host.written() == 10
    # Nothing to hold the mounted files against: not known is not admitted.
    assert asyncio.run(LiveAdmission(host.admit(), **options).restart_refusal()) is not None


def test_the_preflight_covers_the_declared_image(host: Host, capability: Path) -> None:
    host.declared["image_digest"] = "sha256:" + "c" * 64  # type: ignore[attr-defined]
    assert ask(host, capability).reason_code == "runtime_identity_not_admitted"


def test_the_preflight_covers_what_the_capability_promises(host: Host, capability: Path) -> None:
    for receipt in (host.a, host.b):
        receipt["target_runtime"]["capability_contract_digest"] = "3" * 64
    host.promote()
    assert ask(host, capability).reason_code == "target_runtime_mismatch"


def test_a_preflight_outside_the_container_finds_nothing(host: Host, capability: Path) -> None:
    given = AdmissionInputs.from_environment({})
    assert preflight(given, host.state_root, capability).outcome == "absent"
