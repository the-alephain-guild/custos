"""A host with the seven signed admission files, under one local authority."""

from __future__ import annotations

import base64
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from custos.core import runtime_admission
from custos.core.runtime_admission import ENVIRONMENT, AdmissionInputs
from custos.core.runtime_identity import capability_contract_digest
from custos.core.runtime_revocation import STATE_FILE
from scripts import generate_runtime_admission_vectors as cases
from tests.runtime_candidate_fixture import RUN_A, RUN_B
from tests.signed_file_fixture import Authority, workflow_run

REPOSITORY = "the-alephain-guild/custos"
RUN_PROMOTION = workflow_run(REPOSITORY, "promote-runtime-candidate.yml")
RUN_REVOCATION = workflow_run(REPOSITORY, "revoke-runtime-admission.yml")
IMAGE, REVISION = cases.CANDIDATE["digest"], cases.CANDIDATE["source_revision"]
ENGINE_VERSION = "2.0.0rc5+sodex.3"
_GOLDEN = "docs/authority/runner-fact-capability-receipt-golden-v1.json"
CAPABILITY = json.loads((Path(__file__).resolve().parents[1] / _GOLDEN).read_bytes())[
    "capability_manifest"
]
CONTRACT = capability_contract_digest(CAPABILITY)
_WRITTEN_FOR = datetime.fromisoformat(cases.NOW)


class Admitting:
    """An admission that stands in tests of something else."""

    async def refusal(self, **_: Any) -> None:
        return None

    async def withdrawn(self, **_: Any) -> None:
        return None


def text(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Host:
    """Change what is mounted, sign it, and read it as the runner does."""

    def __init__(self, root: Path, authority: Authority) -> None:
        self.root, self.authority = root, authority
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.state_root = root / "state"
        self.state_root.mkdir(parents=True)
        self.state_file = self.state_root / STATE_FILE
        self.receipts, self.revocations = root / "admission", root / "revocation"
        for directory in (self.receipts, self.revocations):
            directory.mkdir()
        self.b = self.dated(cases.tested())
        self.a = self.dated(cases.deployed("{}"))
        (valid,) = [row for row in cases.promotions() if row["name"] == "promotion_valid"]
        self.promotion = self.dated(json.loads(valid["document_utf8"]))
        for receipt in (self.a, self.b):
            receipt["target_runtime"]["capability_contract_digest"] = CONTRACT
        self.run_a, self.run_b = dict(RUN_A), dict(RUN_B)
        self.run_promotion = dict(RUN_PROMOTION)
        self.inputs = AdmissionInputs(
            promotion_receipt=self.receipts / "promotion-receipt.json",
            promotion_bundle=self.receipts / "promotion-receipt.sigstore.json",
            sigstore_trusted_root=self.receipts / "sigstore-trusted-root.json",
            image_digest=IMAGE,
            source_revision=REVISION,
            revocation_list=self.revocations / "revocation-list.json",
            revocation_bundle=self.revocations / "revocation-list.sigstore.json",
        )
        self.inputs.sigstore_trusted_root.write_bytes(authority.trusted_root)
        self.promote()
        self.publish(10)

    def dated(self, document: dict[str, Any]) -> dict[str, Any]:
        """The same document, as if written for this moment."""
        shift = self.now - _WRITTEN_FOR
        moved = re.sub(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ",
            lambda found: text(datetime.fromisoformat(found[0]) + shift),
            json.dumps(document),
        )
        return json.loads(moved)

    def promote(self) -> None:
        """Sign both acceptances and the promotion that carries them."""
        inputs = self.promotion["inputs"]
        raw_b = json.dumps(self.b).encode()
        self.a["references"]["custos_runtime_acceptance"] = cases.reference(raw_b.decode())
        raw_a = json.dumps(self.a).encode()
        for name, raw, run in (
            ("crucible_acceptance", raw_a, self.run_a),
            ("custos_runtime_acceptance", raw_b, self.run_b),
        ):
            inputs[name] = {
                **cases.reference(raw.decode()),
                "receipt_base64": base64.b64encode(raw).decode(),
                "sigstore_bundle_base64": base64.b64encode(self.authority.sign(raw, run)).decode(),
            }
        self.write_promotion(json.dumps(self.promotion).encode())

    def write_promotion(self, raw: bytes) -> None:
        self.inputs.promotion_receipt.write_bytes(raw)
        self.inputs.promotion_bundle.write_bytes(self.authority.sign(raw, self.run_promotion))

    def publish(
        self,
        sequence: int,
        *revoked: str,
        issued: datetime | None = None,
        valid: timedelta = timedelta(hours=72),
        run: dict[str, str] | None = None,
    ) -> None:
        """Mount list ``sequence``. ``revoked`` names what of this runtime it withdraws."""
        issued = issued or self.now
        value = {
            "schema_version": 1,
            "entries_commit": "4" * 40,
            "entries_author": "octocat",
            "triggering_actor": "operator",
            "sequence": sequence,
            "issued_at": text(issued),
            "expires_at": text(issued + valid),
            "entries": [{"kind": kind, "value": self.subject()[kind]} for kind in revoked],
        }
        raw = json.dumps(value).encode()
        self.inputs.revocation_list.write_bytes(raw)
        self.inputs.revocation_bundle.write_bytes(self.authority.sign(raw, run or RUN_REVOCATION))

    def subject(self) -> dict[str, str]:
        promotion = self.inputs.promotion_receipt.read_bytes().decode()
        rows = json.loads(promotion)["inputs"]
        return {
            "candidate_digest": IMAGE,
            "source_revision": REVISION,
            "receipt_a": rows["crucible_acceptance"]["sha256"],
            "receipt_b": rows["custos_runtime_acceptance"]["sha256"],
            "promotion_receipt": cases.reference(promotion)["sha256"],
        }

    def environment(self) -> dict[str, str]:
        return {name: str(getattr(self.inputs, field)) for field, name in ENVIRONMENT.items()}

    def evaluate(self, **changes: Any) -> Any:
        options = {"now": self.now, "pause": lambda _seconds: None, **changes}
        return runtime_admission.evaluate(self.inputs, self.state_root, **options)

    def admit(self) -> Any:
        return runtime_admission.admit(self.inputs, self.state_root, now=self.now)

    def written(self) -> int:
        return json.loads(self.state_file.read_bytes())["sequence"]


def running_image(patch: pytest.MonkeyPatch, directory: Path) -> None:
    """Make this process the image that the fixture's promotion names."""
    revision = directory / "source-revision"
    revision.write_text(REVISION + "\n")
    patch.setattr(runtime_admission, "RUNTIME_SOURCE_REVISION_FILE", revision)
    patch.setattr(runtime_admission, "installed_engine_version", lambda: ENGINE_VERSION)
    patch.setattr(runtime_admission, "_platform", lambda: "linux/amd64")
