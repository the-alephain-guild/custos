"""A promotion is written only for one candidate that both signed acceptances describe."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from custos.contracts.runtime_admission_inputs import InputError
from custos.contracts.runtime_candidate_receipts import parse_promotion
from scripts import runtime_candidate_promote as promote
from scripts.generate_runtime_admission_vectors import approval
from scripts.runtime_candidate_promote import Observation, RuntimeCandidatePromotionError
from tests.runtime_candidate_fixture import (
    HEX,
    INDEX,
    NOW,
    RUN_A,
    RUN_B,
    Checkout,
    encode,
    git,
    index_of,
    observation,
)
from tests.signed_file_fixture import Authority, workflow_run

CUSTOS = "the-alephain-guild/custos"
OTHER = "sha256:" + "c" * 64


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


@pytest.fixture
def checkout(tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_RUN_ID", "51460886503")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    return Checkout(tmp_path, authority)


def run(checkout: Checkout, **changes) -> bytes:
    arguments = {
        "candidate": HEX,
        "approved": encode(approval("environment_review")),
        "before": observation(),
        "after": observation(),
        "revision": git(checkout.root, "rev-parse", "HEAD"),
        "trusted_root": checkout.authority.trusted_root,
        "now": NOW,
    }
    return promote.promote_runtime_candidate(**{**arguments, **changes})


def refused(checkout: Checkout, code: str, **changes) -> None:
    with pytest.raises((RuntimeCandidatePromotionError, InputError)) as error:
        run(checkout, **changes)
    assert error.value.code == code


@pytest.mark.parametrize("tag", ["v0.9.0", None])
def test_a_promotion_carries_both_acceptances(tmp_path, authority, monkeypatch, tag) -> None:
    monkeypatch.setenv("GITHUB_RUN_ID", "51460886503")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    checkout = Checkout(tmp_path / "checkout", authority, tag=tag)
    revision = checkout.commit()
    monkeypatch.chdir(checkout.root)
    raw = run(checkout)
    promotion = parse_promotion(raw)
    receipts = checkout.receipts
    assert promotion.deployed_raw == (receipts / "crucible-acceptance.json").read_bytes()
    assert (
        promotion.deployed_bundle == (receipts / "crucible-acceptance.sigstore.json").read_bytes()
    )
    assert promotion.tested_raw == (receipts / "custos-acceptance.json").read_bytes()
    assert promotion.tested_bundle == (receipts / "custos-acceptance.sigstore.json").read_bytes()
    value = promotion.value
    assert value["promoted_at"] == "2026-10-01T00:00:00Z"
    assert value["expires_at"] == checkout.b["expires_at"] < checkout.a["expires_at"]
    assert value["issuer"]["revision"] == revision
    assert (value["issuer"]["run_id"], value["issuer"]["run_attempt"]) == ("51460886503", 2)
    assert value["approval"] == approval("environment_review")
    assert value["candidate"]["digest"] == f"sha256:{HEX}"
    assert value["system_production_ready"] is False


# Files, signatures and signers.


@pytest.mark.parametrize("slot", ["crucible-acceptance", "custos-acceptance"])
@pytest.mark.parametrize("suffix", ["json", "sigstore.json"])
def test_every_file_has_to_be_there(checkout: Checkout, slot: str, suffix: str) -> None:
    checkout.commit()
    path = checkout.receipts / f"{slot}.{suffix}"
    path.unlink()
    refused(checkout, f"file_unavailable:{path.relative_to(checkout.root)}")


@pytest.mark.parametrize(
    "slot,kind", [("crucible-acceptance", "receipt_a"), ("custos-acceptance", "receipt_b")]
)
def test_a_changed_byte_breaks_the_signature(checkout: Checkout, slot: str, kind: str) -> None:
    checkout.commit()
    path = checkout.receipts / f"{slot}.json"
    path.write_bytes(path.read_bytes() + b"\n")
    refused(checkout, f"{kind}_signature_invalid")


@pytest.mark.parametrize("slot", ["a", "b"])
@pytest.mark.parametrize(
    "claims",
    [
        {"issuer": "https://issuer.example.invalid"},
        {"repository": "https://github.com/example/fork"},
        {"revision": "0" * 40},
        {"source_ref": "refs/heads/feature"},
        {"source_ref": "refs/tags/v0.9.0"},
        {"trigger": "push"},
        {"trigger": "schedule"},
        {"runner_environment": "self-hosted"},
        workflow_run(CUSTOS, "release.yml"),
        workflow_run(CUSTOS, "promote-runtime-candidate.yml"),
        workflow_run(CUSTOS, "revoke-runtime-admission.yml"),
    ],
)
def test_only_the_named_workflow_may_accept(checkout: Checkout, slot: str, claims) -> None:
    getattr(checkout, f"run_{slot}").update(claims)
    checkout.commit()
    refused(checkout, f"receipt_{slot}_identity_mismatch")


def test_each_acceptance_needs_its_own_signer(checkout: Checkout) -> None:
    checkout.run_b = dict(RUN_A)
    checkout.commit()
    refused(checkout, "receipt_b_identity_mismatch")
    receipts = checkout.receipts
    for suffix in ("json", "sigstore.json"):
        source = receipts / f"crucible-acceptance.{suffix}"
        (receipts / f"custos-acceptance.{suffix}").write_bytes(source.read_bytes())
    refused(checkout, "acceptance_identities_not_distinct")


def test_a_team_machine_may_derive_only_the_deployed_acceptance(checkout: Checkout) -> None:
    checkout.a["issuer"]["runner_environment"] = "team_self_hosted"
    checkout.run_a["runner_environment"] = "self-hosted"
    checkout.commit()
    run(checkout)
    checkout.b["issuer"]["runner_environment"] = "team_self_hosted"
    checkout.run_b["runner_environment"] = "self-hosted"
    checkout.commit()
    refused(checkout, "document_shape_differs")


def test_a_team_key_is_not_trusted(checkout: Checkout) -> None:
    from scripts.generate_runtime_admission_vectors import team_issuer

    checkout.a["issuer"] = team_issuer("crucible_acceptance")
    checkout.commit()
    refused(checkout, "issuer_profile_not_trusted")


# One candidate, one run, one runtime.


def test_the_pair_and_the_declaration_agree(checkout: Checkout) -> None:
    runtime = "target_runtime"
    good = checkout.declaration
    for code, change in (
        ("target_runtime_mismatch", {runtime: {**good[runtime], "environment_id": "other"}}),
        ("target_runtime_mismatch", {runtime: {**good[runtime], "engine_version": "1.0"}}),
        ("fixture_set_mismatch", {"fixture_set": {"reference": f"a.b/c@{OTHER}", "digest": OTHER}}),
    ):
        checkout.commit({**good, **change})
        refused(checkout, code)
    # The receipts are looked up by the declared run, so the other run's files are missing.
    other = "10000000-0000-4000-8000-000000000002"
    checkout.commit({**good, "acceptance_run_id": other})
    refused(
        checkout,
        "file_unavailable:docs/authority/runtime-acceptance/receipts/"
        f"{other}/crucible-acceptance.json",
    )
    checkout.receipts.rename(checkout.receipts.parent / other)
    refused(checkout, "acceptance_run_mismatch")


@pytest.mark.parametrize(
    "code,change",
    [
        ("acceptance_run_mismatch", {"acceptance_run_id": "10000000-0000-4000-8000-00000000000a"}),
        ("fixture_set_mismatch", {"fixture_set_digest": OTHER}),
    ],
)
def test_the_two_acceptances_are_of_one_run(checkout: Checkout, code: str, change) -> None:
    checkout.a.update(change)
    checkout.commit()
    refused(checkout, code)


@pytest.mark.parametrize("name", ["digest", "source_revision", "publication_receipt_sha256"])
def test_the_two_acceptances_are_of_one_candidate(checkout: Checkout, name: str) -> None:
    value = {"digest": OTHER, "source_revision": "c" * 40}.get(name, "c" * 64)
    checkout.a["candidate"][name] = value
    seen = checkout.a["observed"]
    if name == "digest":
        seen["index_digest"] = value
    if name == "source_revision":
        seen["platforms"][0].update(revision_label=value, source_revision_file=value)
    checkout.commit()
    refused(checkout, "candidate_binding_mismatch")


def test_both_acceptances_of_another_candidate_are_refused(checkout: Checkout) -> None:
    good = checkout.declaration
    for document in (checkout.a, checkout.b):
        document["candidate"]["digest"] = document["observed"]["index_digest"] = OTHER
    checkout.commit(good)
    refused(checkout, "candidate_binding_mismatch")


@pytest.mark.parametrize(
    "change",
    [
        {"trading_modes": ["live"]},
        {"engine_version": "2.0.0"},
        {"capability_contract_digest": "3" * 64},
        {"environment_id": "other"},
    ],
)
def test_the_two_acceptances_are_of_one_runtime(checkout: Checkout, change) -> None:
    checkout.a["target_runtime"].update(change)
    checkout.commit()
    refused(checkout, "target_runtime_mismatch")


def test_the_deployed_acceptance_names_this_self_acceptance(checkout: Checkout) -> None:
    checkout.refer = False
    checkout.commit()
    refused(checkout, "acceptance_run_mismatch")


# Clocks. Receipt B expires on the 29th, one day before receipt A.


def test_expiry_counts_from_its_own_second(checkout: Checkout) -> None:
    checkout.commit()
    last = datetime(2026, 10, 28, 23, 59, 59, tzinfo=UTC)
    run(checkout, now=last)
    refused(checkout, "receipt_b_expired", now=last + timedelta(seconds=1))
    checkout.b.update(accepted_at="2026-10-05T00:00:00Z", expires_at="2026-11-04T00:00:00Z")
    checkout.commit()
    refused(checkout, "receipt_a_expired", now=datetime(2026, 10, 30, tzinfo=UTC))


@pytest.mark.parametrize("second,code", [("00", None), ("01", "pairing_window_exceeded")])
def test_seven_days_lie_between_the_two_at_most(checkout: Checkout, second: str, code) -> None:
    checkout.a.update(
        accepted_at=f"2026-10-06T00:00:{second}Z", expires_at=f"2026-11-05T00:00:{second}Z"
    )
    checkout.commit()
    now = datetime(2026, 10, 7, tzinfo=UTC)
    if code:
        refused(checkout, code, now=now)
    else:
        run(checkout, now=now)


def test_an_acceptance_from_the_future_is_refused(checkout: Checkout) -> None:
    checkout.commit()
    refused(checkout, "timestamp_in_future", now=datetime(2026, 9, 29, 23, 54, tzinfo=UTC))
    # Within the allowed skew it is still not promoted before it was accepted.
    refused(
        checkout, "receipt_validity_window_invalid", now=datetime(2026, 9, 29, 23, 59, tzinfo=UTC)
    )


def test_a_validity_other_than_thirty_days_is_refused(checkout: Checkout) -> None:
    checkout.b["expires_at"] = "2026-10-29T00:00:01Z"
    checkout.commit()
    refused(checkout, "receipt_validity_window_invalid")


# What the registry answers, and where the source stands now.


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize(
    "seen,code",
    [
        (observation(INDEX + b"\n"), "candidate_binding_mismatch"),
        (observation(index_of("linux/amd64")), "candidate_binding_mismatch"),
        (observation(digest="c" * 64), "candidate_binding_mismatch"),
        (Observation(INDEX, b"[]"), "candidate_binding_mismatch"),
        (Observation(INDEX, b""), "candidate_observation_unreadable"),
        (Observation(INDEX, b'[{"critical":{}}]'), "candidate_observation_unreadable"),
        (Observation(b"", observation().signature), "candidate_observation_unreadable"),
        (Observation(b"[]", observation().signature), "candidate_observation_unreadable"),
        (
            Observation(INDEX.replace(b"index.v1", b"manifest.v1"), observation().signature),
            "candidate_observation_unreadable",
        ),
        (
            observation(index_of("linux/amd64", "linux/amd64")),
            "candidate_observation_unreadable",
        ),
    ],
)
def test_the_digest_is_observed_twice(checkout: Checkout, when: str, seen, code: str) -> None:
    checkout.commit()
    refused(checkout, code, **{when: seen})


def test_two_signatures_have_to_name_the_same_digest(checkout: Checkout) -> None:
    checkout.commit()
    rows = [
        {"critical": {"image": {"docker-manifest-digest": d}}} for d in (f"sha256:{HEX}", OTHER)
    ]
    run(checkout, before=Observation(INDEX, encode(rows[:1] * 2)))
    refused(checkout, "candidate_binding_mismatch", before=Observation(INDEX, encode(rows)))


@pytest.mark.parametrize("slot", ["a", "b"])
def test_an_acceptance_of_another_platform_manifest_is_refused(checkout: Checkout, slot) -> None:
    getattr(checkout, slot)["observed"]["platforms"][0]["manifest_digest"] = OTHER
    checkout.commit()
    refused(checkout, "candidate_binding_mismatch")


def test_a_source_that_left_main_is_refused(checkout: Checkout) -> None:
    revision = checkout.commit()
    git(checkout.root, "checkout", "-q", "--orphan", "other")
    git(checkout.root, "commit", "-qm", "unrelated")
    git(checkout.root, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(checkout.root, "checkout", "-q", "main")
    refused(checkout, "candidate_source_not_on_main", revision=revision)


def test_a_moved_tag_is_refused(checkout: Checkout) -> None:
    checkout.commit()
    git(checkout.root, "tag", "-f", "v0.9.0", "HEAD")
    refused(checkout, "candidate_source_not_on_main")
    git(checkout.root, "tag", "-d", "v0.9.0")
    refused(checkout, "candidate_source_unknown")


def test_history_that_is_not_there_is_no_answer(checkout: Checkout) -> None:
    checkout.commit()
    git(checkout.root, "update-ref", "-d", "refs/remotes/origin/main")
    refused(checkout, "candidate_source_unknown")


def test_a_shallow_checkout_is_refused(tmp_path, authority, monkeypatch) -> None:
    whole = Checkout(tmp_path / "whole", authority)
    whole.commit()
    git(tmp_path, "clone", "-q", "--depth=1", f"file://{whole.root}", "shallow")
    git(tmp_path / "shallow", "fetch", "-q", "--depth=1", "origin", "tag", "v0.9.0")
    monkeypatch.chdir(tmp_path / "shallow")
    monkeypatch.setenv("GITHUB_RUN_ID", "1")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    refused(whole, "candidate_source_not_on_main")


def test_the_checkout_is_the_commit_that_runs(checkout: Checkout) -> None:
    checkout.commit()
    refused(checkout, "workflow_revision_mismatch", revision=checkout.source)
    refused(checkout, "workflow_revision_mismatch", revision="")


@pytest.mark.parametrize("name", ["GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"])
@pytest.mark.parametrize("value", ["", "0", "1x"])
def test_the_run_has_to_be_known(checkout: Checkout, monkeypatch, name: str, value: str) -> None:
    checkout.commit()
    monkeypatch.setenv(name, value)
    refused(checkout, "workflow_run_unknown")


@pytest.mark.parametrize(
    "change,code",
    [
        ({"approvers": []}, "approval_invalid"),
        ({"same_person": False}, "approval_invalid"),
        ({"mode": "separate"}, "approval_invalid"),
        ({"mechanism": "pull_request_review"}, "document_shape_differs"),
        ({"comment": "fine"}, "document_shape_differs"),
        ({"approved_at": "2026-10-01T00:05:01Z"}, "timestamp_in_future"),
    ],
)
def test_the_approval_has_to_hold(checkout: Checkout, change, code: str) -> None:
    checkout.commit()
    refused(checkout, code, approved=encode({**approval("environment_review"), **change}))


# The signed promotion, read the way a runner has to.


@pytest.fixture
def written(checkout: Checkout) -> bytes:
    checkout.run_promotion = workflow_run(
        CUSTOS, "promote-runtime-candidate.yml", revision=checkout.commit()
    )
    return run(checkout)


def check(checkout: Checkout, raw: bytes, bundle: bytes, now: datetime = NOW):
    return promote.check_signed_promotion(raw, bundle, checkout.authority.trusted_root, now)


def check_refused(checkout: Checkout, code: str, *args, **named) -> None:
    with pytest.raises((RuntimeCandidatePromotionError, InputError)) as error:
        check(checkout, *args, **named)
    assert error.value.code == code


def test_a_signed_promotion_is_read_back(checkout: Checkout, written: bytes) -> None:
    bundle = checkout.authority.sign(written, checkout.run_promotion)
    check(checkout, written, bundle)
    check_refused(checkout, "promotion_signature_invalid", written + b" ", bundle)
    late = datetime(2026, 10, 29, tzinfo=UTC)
    check_refused(checkout, "promotion_receipt_expired", written, bundle, now=late)


@pytest.mark.parametrize(
    "change", [{"revision": "0" * 40}, {"runner_environment": "self-hosted"}, dict(RUN_B)]
)
def test_the_promotion_states_its_own_signer(checkout: Checkout, written: bytes, change) -> None:
    bundle = checkout.authority.sign(written, {**checkout.run_promotion, **change})
    check_refused(checkout, "promotion_identity_mismatch", written, bundle)


@pytest.mark.parametrize(
    "name,kind", [("crucible_acceptance", "receipt_a"), ("custos_runtime_acceptance", "receipt_b")]
)
def test_an_outer_signature_does_not_cover_for_an_inner_one(
    checkout: Checkout, written: bytes, name: str, kind: str
) -> None:
    value = json.loads(written)
    row = value["inputs"][name]
    forged = checkout.authority.sign(
        base64.b64decode(row["receipt_base64"]), RUN_A | {"trigger": "push"}
    )
    row["sigstore_bundle_base64"] = base64.b64encode(forged).decode()
    raw = encode(value)
    bundle = checkout.authority.sign(raw, checkout.run_promotion)
    check_refused(checkout, f"{kind}_identity_mismatch", raw, bundle)
    row["sigstore_bundle_base64"] = base64.b64encode(bundle).decode()
    raw = encode(value)
    bundle = checkout.authority.sign(raw, checkout.run_promotion)
    check_refused(checkout, f"{kind}_signature_invalid", raw, bundle)


def test_a_promotion_too_large_for_the_runner_is_refused(checkout: Checkout, written) -> None:
    raw = written + b" " * (promote.MAX_PROMOTION_BYTES - len(written))
    check(checkout, raw, checkout.authority.sign(raw, checkout.run_promotion))
    raw += b" "
    bundle = checkout.authority.sign(raw, checkout.run_promotion)
    check_refused(checkout, "document_shape_differs", raw, bundle)


# The command.


def test_the_command_writes_once_and_only_on_success(
    checkout: Checkout, monkeypatch, capsys, tmp_path_factory
) -> None:
    folder = tmp_path_factory.mktemp("run")
    now = checkout.authority.now
    for document in (checkout.a, checkout.b):
        document["accepted_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        document["expires_at"] = (now + timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    monkeypatch.setenv("GITHUB_SHA", checkout.commit())
    monkeypatch.setattr(promote, "production_trusted_root", lambda: checkout.authority.trusted_root)
    seen = observation()
    (folder / "approval").write_bytes(encode(approval("environment_review")))
    (folder / "index").write_bytes(seen.index)
    (folder / "signature").write_bytes(seen.signature)
    output = folder / "promotion.json"

    def write(candidate: str) -> int:
        observed = [
            part
            for when in ("before", "after")
            for name in ("index", "signature")
            for part in (f"--{name}-{when}", str(folder / name))
        ]
        return promote.main(
            ["write", "--candidate", candidate, "--approval", str(folder / "approval"), *observed]
            + ["--output", str(output)]
        )

    assert write("a" * 64) == 2
    assert not output.exists()
    assert write(HEX) == 0
    raw = output.read_bytes()
    assert write(HEX) == 2
    assert output.read_bytes() == raw
    bundle = folder / "bundle"
    run_promotion = workflow_run(
        CUSTOS, "promote-runtime-candidate.yml", revision=git(checkout.root, "rev-parse", "HEAD")
    )
    bundle.write_bytes(checkout.authority.sign(raw, run_promotion))
    assert promote.main(["check", "--promotion", str(output), "--bundle", str(bundle)]) == 0
    bundle.write_bytes(checkout.authority.sign(raw, dict(RUN_B)))
    assert promote.main(["check", "--promotion", str(output), "--bundle", str(bundle)]) == 2
    assert "promotion_identity_mismatch" in capsys.readouterr().err
