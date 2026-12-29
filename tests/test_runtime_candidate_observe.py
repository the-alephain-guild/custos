"""What the registry serves is hashed, never taken from an argument."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
import urllib.request
from pathlib import Path
from typing import IO, Any

import pytest

from scripts import runtime_candidate_observe as subject

REVISION = "a" * 40
FILE = subject.REVISION_FILE


def sha(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def layer(files: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return raw.getvalue()


class Registry:
    """Blobs by digest. `served` replaces the bytes behind one digest."""

    def __init__(self) -> None:
        self.held: dict[str, bytes] = {}
        self.served: dict[str, bytes] = {}

    def add(self, raw: bytes | dict[str, Any]) -> dict[str, Any]:
        raw = raw if isinstance(raw, bytes) else json.dumps(raw).encode()
        self.held[sha(raw)] = raw
        return {"digest": sha(raw), "size": len(raw)}

    def fetch(self, kind: str, digest: str, sink: IO[bytes], limit: int, accept: str = "") -> int:
        raw = self.served.get(digest, self.held[digest])
        if sha(raw) != digest:
            raise subject.ObservationRefused("observed digest differs")
        sink.write(raw)
        return len(raw)

    def image(self, platform: str, layers: list[dict[str, bytes]], **changes: Any) -> dict:
        os_name, architecture = platform.split("/")
        plain = [layer(files) for files in layers]
        config = {
            "os": os_name,
            "architecture": changes.get("architecture", architecture),
            "config": {"Labels": {subject.REVISION_LABEL: changes.get("label", REVISION)}},
            "rootfs": {"diff_ids": changes.get("diff_ids", [sha(raw) for raw in plain])},
        }
        manifest = {
            "mediaType": subject.MANIFEST,
            "config": self.add(config),
            "layers": [
                {**self.add(gzip.compress(raw, mtime=0)), "mediaType": subject.LAYER}
                for raw in plain
            ],
        }
        platform_field = {"os": os_name, "architecture": architecture}
        return {**self.add(manifest), "platform": platform_field}

    def index(self, *images: dict[str, Any]) -> str:
        attestation = {
            **self.add(b"{}"),
            "platform": {"os": "unknown", "architecture": "unknown"},
        }
        document = {"mediaType": subject.INDEX, "manifests": [*images, attestation]}
        return str(self.add(document)["digest"])


GOOD: list[dict[str, bytes]] = [{"etc/x": b"1"}, {FILE: REVISION.encode() + b"\n"}]


def published(layers: list[dict[str, bytes]] | None = None, **changes: Any) -> tuple[Registry, str]:
    registry = Registry()
    return registry, registry.index(
        registry.image("linux/amd64", GOOD),
        registry.image("linux/arm64", GOOD if layers is None else layers, **changes),
    )


def test_the_observation_lists_what_was_hashed() -> None:
    registry, digest = published()
    found = subject.observe(registry.fetch, digest, REVISION)
    assert found["index_digest"] == digest
    assert [row["platform"] for row in found["platforms"]] == ["linux/amd64", "linux/arm64"]
    for row in found["platforms"]:
        manifest = json.loads(registry.held[row["manifest_digest"]])
        assert row["config_digest"] == manifest["config"]["digest"]
        assert row["layers"] == [item["digest"] for item in manifest["layers"]]
        assert row["revision_label"] == row["source_revision_file"] == REVISION


def test_every_blob_behind_the_index_is_hashed() -> None:
    registry, digest = published()
    fetched = []

    def fetch(kind: str, wanted: str, sink: IO[bytes], limit: int, accept: str) -> int:
        fetched.append(wanted)
        return registry.fetch(kind, wanted, sink, limit, accept)

    subject.observe(fetch, digest, REVISION)
    attestation = sha(b"{}")
    assert set(fetched) == set(registry.held) - {attestation}
    for wanted in set(fetched):
        registry.served = {wanted: registry.held[wanted] + b" "}
        with pytest.raises(subject.ObservationRefused, match="digest differs"):
            subject.observe(registry.fetch, digest, REVISION)


@pytest.mark.parametrize(
    ("layers", "changes", "message"),
    [
        (None, {"label": "b" * 40}, "revision label"),
        (None, {"label": None}, "revision label"),
        ([{FILE: b"b" * 40}], {}, "source revision file"),
        ([{"etc/x": b"1"}], {}, "source revision file"),
        ([*GOOD, {FILE: b"b" * 40}], {}, "source revision file"),
        ([*GOOD, {"usr/local/share/custos/.wh.source-revision": b""}], {}, "source revision file"),
        ([*GOOD, {"usr/local/share/custos/.wh..wh..opq": b""}], {}, "source revision file"),
        ([*GOOD, {"usr/local/.wh.share": b""}], {}, "source revision file"),
        (None, {"diff_ids": ["sha256:" + "0" * 64] * 2}, "unpacks differently"),
        (None, {"diff_ids": ["sha256:" + "0" * 64]}, "layer count"),
        (None, {"architecture": "amd64"}, "another platform"),
    ],
)
def test_an_image_that_differs_from_its_claims_is_refused(
    layers: list[dict[str, bytes]] | None, changes: dict[str, Any], message: str
) -> None:
    registry, digest = published(layers, **changes)
    with pytest.raises(subject.ObservationRefused, match=message):
        subject.observe(registry.fetch, digest, REVISION)


def test_both_platforms_and_no_others_are_required() -> None:
    registry = Registry()
    amd64 = registry.image("linux/amd64", GOOD)
    for images in ([], [amd64], [amd64, amd64], [amd64, registry.image("linux/riscv64", GOOD)]):
        with pytest.raises(subject.ObservationRefused):
            subject.observe(registry.fetch, registry.index(*images), REVISION)


def test_the_registry_client_refuses_other_bytes_than_the_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = object.__new__(subject.Registry)
    client._base, client._token = "https://registry.invalid/v2/x", "t"
    monkeypatch.setattr(client, "_open", lambda url, headers: io.BytesIO(b"other"), raising=False)
    with pytest.raises(subject.ObservationRefused, match="is not sha256:"):
        client.fetch("blobs", sha(b"wanted"), io.BytesIO(), 100)
    with pytest.raises(subject.ObservationRefused, match="larger"):
        client.fetch("blobs", sha(b"other"), io.BytesIO(), 4)
    assert client.fetch("blobs", sha(b"other"), io.BytesIO(), 5) == 5
    with pytest.raises(subject.ObservationRefused, match="no SHA-256"):
        client.fetch("blobs", "latest", io.BytesIO(), 5)


def test_a_redirect_to_another_host_loses_the_token() -> None:
    handler = subject._KeepTokenHome()
    request = urllib.request.Request(
        "https://ghcr.invalid/v2/x/blobs/y", headers={"Authorization": "Bearer t"}
    )
    away = handler.redirect_request(request, None, 307, "", {}, "https://blobs.invalid/y")
    home = handler.redirect_request(request, None, 307, "", {}, "https://ghcr.invalid/z")
    assert away is not None and not away.has_header("Authorization")
    assert home is not None and home.has_header("Authorization")
    with pytest.raises(subject.ObservationRefused, match="away from https"):
        handler.redirect_request(request, None, 307, "", {}, "http://ghcr.invalid/z")


def test_a_stored_artifact_keeps_every_blob_under_its_digest(tmp_path: Path) -> None:
    registry = Registry()
    manifest = {
        "mediaType": subject.MANIFEST,
        "config": registry.add(b'{"config": 1}'),
        "layers": [registry.add(b"one"), registry.add(b"two"), registry.add(b"one")],
    }
    digest = registry.add(manifest)["digest"]
    subject.store(registry.fetch, digest, tmp_path / "layout")
    stored = {
        "sha256:" + path.name: path.read_bytes()
        for path in (tmp_path / "layout/blobs/sha256").iterdir()
    }
    assert stored == registry.held


@pytest.mark.parametrize("reference", ["ghcr.io/x/y:latest", "ghcr.io/x/y", "sha256:" + "0" * 64])
def test_only_a_reference_by_digest_is_read(
    reference: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = ["image", "--reference", reference, "--source-revision", REVISION]
    assert subject.main([*arguments, "--output", str(tmp_path / "out.json")]) == 2
    assert "expected a reference by digest" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()
