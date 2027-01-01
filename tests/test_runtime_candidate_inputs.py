"""What a workflow learns about a candidate comes from files reviewed on main."""

from __future__ import annotations

from pathlib import Path

import pytest

from custos.contracts.runtime_admission_inputs import InputError
from scripts import runtime_candidate_inputs as inputs
from tests.runtime_candidate_fixture import HEX, PUBLICATION, Checkout, encode
from tests.signed_file_fixture import Authority

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def authority() -> Authority:
    return Authority()


@pytest.fixture
def checkout(tmp_path: Path, authority: Authority, monkeypatch: pytest.MonkeyPatch) -> Checkout:
    monkeypatch.chdir(tmp_path)
    return Checkout(tmp_path, authority)


def refused(code: str, candidate: str = HEX) -> None:
    with pytest.raises(InputError) as error:
        inputs.load(candidate)
    assert error.value.code == code


@pytest.mark.parametrize("tag", ["v0.9.0", None])
def test_both_ways_to_release_are_read(
    tmp_path: Path, authority: Authority, monkeypatch, capsys, tag
) -> None:
    checkout = Checkout(tmp_path / "checkout", authority, tag=tag)
    checkout.commit()
    monkeypatch.chdir(checkout.root)
    target = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(target))
    assert inputs.main(["--candidate", HEX]) == 0
    ref = f"refs/tags/{tag}" if tag else "refs/heads/main"
    folder = "docs/authority/runtime-acceptance"
    assert target.read_text().splitlines() == [
        f"declaration={folder}/candidates/{HEX}.json",
        f"receipts={folder}/receipts/{checkout.b['acceptance_run_id']}",
        f"digest=sha256:{HEX}",
        f"reference=ghcr.io/the-alephain-guild/custos@sha256:{HEX}",
        f"source_revision={checkout.source}",
        f"source_ref={ref}",
        f"build_identity=https://github.com/the-alephain-guild/custos/.github/workflows/release.yml@{ref}",
        f"build_trigger={'push' if tag else 'workflow_dispatch'}",
    ]


def test_the_published_receipt_of_this_repository_is_readable() -> None:
    path = ROOT / "docs/authority/external/custos/runtime-image-publication-receipt-v1.json"
    assert inputs._publication(path.read_bytes())["source"]["revision"].startswith("4afffb96")


@pytest.mark.parametrize("name", ["", "a" * 63, "A" * 64, "../" + "a" * 61, "a" * 64 + "\n"])
def test_the_selector_is_a_bare_digest(checkout: Checkout, name: str) -> None:
    checkout.commit()
    refused("image_digest_malformed", name)


def test_an_undeclared_candidate_is_refused(checkout: Checkout, capsys) -> None:
    checkout.commit()
    refused(
        f"file_unavailable:docs/authority/runtime-acceptance/candidates/{'a' * 64}.json", "a" * 64
    )
    assert inputs.main(["--candidate", "a" * 64]) == 2
    assert capsys.readouterr().out == ""


def test_a_declaration_under_another_name_is_refused(checkout: Checkout) -> None:
    checkout.commit()
    folder = checkout.root / inputs.ACCEPTANCE / "candidates"
    (folder / f"{HEX}.json").rename(folder / f"{'a' * 64}.json")
    refused("candidate_binding_mismatch", "a" * 64)


def test_a_link_is_not_followed(checkout: Checkout, tmp_path: Path) -> None:
    checkout.commit()
    path = checkout.root / PUBLICATION
    path.rename(tmp_path / "elsewhere.json")
    path.symlink_to(tmp_path / "elsewhere.json")
    refused(f"file_unavailable:{PUBLICATION}")


def test_the_publication_is_pinned_by_its_bytes(checkout: Checkout) -> None:
    checkout.commit()
    path = checkout.root / PUBLICATION
    path.write_bytes(path.read_bytes() + b"\n")
    refused("candidate_binding_mismatch")


@pytest.mark.parametrize(
    "member,value",
    [
        (("image", "digest"), "sha256:" + "a" * 64),
        (("source", "revision"), "a" * 40),
    ],
)
def test_the_publication_is_about_this_candidate(checkout: Checkout, member, value) -> None:
    checkout.publication[member[0]][member[1]] = value
    checkout.rebind()
    checkout.commit()
    refused("candidate_binding_mismatch")


@pytest.mark.parametrize(
    "changes",
    [
        {"trigger": "workflow_dispatch"},
        {"source_ref": "refs/heads/main"},
        {"release_id": "v0.9.1"},
        {
            "workflow_identity": "https://github.com/the-alephain-guild/custos/"
            ".github/workflows/release.yml@refs/heads/main"
        },
    ],
)
def test_the_build_identity_is_one_of_two(checkout: Checkout, changes) -> None:
    checkout.publication["workflow"].update(changes)
    checkout.rebind()
    checkout.commit()
    refused("publication_identity_mismatch")


@pytest.mark.parametrize(
    "ref", ["refs/heads/feature", "refs/tags/v0.9.0-rc1", "refs/tags/latest", "v0.9.0"]
)
def test_no_other_source_ref_is_read(checkout: Checkout, ref: str) -> None:
    checkout.publication["workflow"]["source_ref"] = ref
    checkout.rebind()
    checkout.commit()
    refused("document_shape_differs")


def test_unknown_missing_and_repeated_members_are_refused(checkout: Checkout) -> None:
    good = checkout.publication
    for bad in ({**good, "approved": True}, {k: v for k, v in good.items() if k != "evidence"}):
        with pytest.raises(InputError, match="document_shape_differs"):
            inputs._publication(encode(bad))
    twice = encode(good).replace(b'"image_key":', b'"image_key": "custos", "image_key":')
    with pytest.raises(InputError, match="document_duplicate_key"):
        inputs._publication(twice)
