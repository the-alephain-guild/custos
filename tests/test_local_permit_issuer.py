"""Verify the offline signer with only fixture key material."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from custos.local.authorization import SignedLocalRunPermitV1
from custos.local.manifest import parse_canonical_document
from tests.test_local_permit import materials, utc


@pytest.fixture
def issuance(monkeypatch, tmp_path):
    from custos.local import permit_issuer

    manifest, _, key, verifier, args = materials(tmp_path)
    key_path = tmp_path.resolve() / "operator.pem"
    key_path.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    key_path.chmod(0o600)
    run_path = tmp_path.resolve() / "run.json"
    run_path.write_bytes(args["manifest_bytes"])
    profile = SimpleNamespace(
        service_uid=os.getuid() + 1,
        operator_uid=os.getuid(),
        operator_id="competition-operator",
        operator_public_key=key.public_key().public_bytes_raw().hex(),
        management_private_key=key_path,
        control_registry_id=args["control_registry_id"],
    )
    monkeypatch.setattr(permit_issuer, "_read_policy", lambda: profile)
    monkeypatch.setattr(permit_issuer, "read_system_file", lambda path: path.read_bytes())
    monkeypatch.setattr(permit_issuer, "system_path", lambda path, **_: path)
    monkeypatch.setattr(permit_issuer, "_require_isolated_interpreter", lambda: None)
    return SimpleNamespace(
        module=permit_issuer,
        profile=profile,
        manifest=manifest,
        key_path=key_path,
        run_path=run_path,
        verifier=verifier,
        verify_args=args,
    )


def issue(issuance, *, expires=None):
    now = datetime.now(UTC)
    return issuance.module.issue_operator_permit(
        run_manifest=issuance.run_path,
        authorization_epoch=1,
        not_before_utc=None,
        expires_at_utc=expires or utc(now + timedelta(hours=2)),
        exit_until_utc=utc(now + timedelta(hours=4)),
    )


def test_operator_issues_the_canonical_envelope_consumed_by_host(issuance):
    signed = issue(issuance)
    permit = parse_canonical_document(signed, SignedLocalRunPermitV1).permit
    manifest, inspected = issuance.verifier.inspect_permit(
        manifest_bytes=issuance.run_path.read_bytes(),
        signed_permit_bytes=signed,
        account=issuance.manifest.account_identity,
        control_registry_id=issuance.profile.control_registry_id,
        now=datetime.now(UTC),
    )
    assert manifest.digest == permit.manifest_digest
    assert inspected == permit
    assert permit.authorization_epoch == 1
    assert not signed.endswith(b"\n")


def test_service_uid_cannot_reach_the_signer(monkeypatch, issuance):
    issuance.profile.service_uid, issuance.profile.operator_uid = (os.getuid(), os.getuid() + 1)
    monkeypatch.setattr(
        issuance.module, "_read_operator_key", lambda *_: pytest.fail("attempted to read key")
    )
    with pytest.raises(ValueError, match="operator UID"):
        issue(issuance)


@pytest.mark.parametrize("fault", ["mode", "symlink", "other_key"])
def test_operator_refuses_unsafe_or_unbound_private_key(issuance, fault):
    if fault == "mode":
        issuance.key_path.chmod(0o644)
    elif fault == "symlink":
        alternate = issuance.key_path.with_name("other.pem")
        issuance.key_path.rename(alternate)
        issuance.key_path.symlink_to(alternate)
    else:
        key = Ed25519PrivateKey.generate()
        issuance.key_path.write_bytes(
            key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        )
    with pytest.raises(ValueError):
        issue(issuance)


def test_expired_window_does_not_read_key(monkeypatch, issuance):
    monkeypatch.setattr(
        issuance.module, "_read_operator_key", lambda *_: pytest.fail("attempted to read key")
    )
    with pytest.raises(ValueError):
        issue(issuance, expires=utc(datetime.now(UTC) - timedelta(seconds=1)))


def test_cli_authorize_writes_only_the_canonical_envelope(issuance, capsysbinary):
    from custos.cli.subcommands import main

    now = datetime.now(UTC)
    assert (
        main(
            [
                "local",
                "authorize",
                "--run-manifest",
                str(issuance.run_path),
                "--authorization-epoch",
                "1",
                "--expires-at-utc",
                utc(now + timedelta(hours=2)),
                "--exit-until-utc",
                utc(now + timedelta(hours=4)),
            ]
        )
        == 0
    )
    report = capsysbinary.readouterr()
    assert not report.err
    assert (
        parse_canonical_document(report.out, SignedLocalRunPermitV1).permit.run_id
        == issuance.manifest.run_id
    )
