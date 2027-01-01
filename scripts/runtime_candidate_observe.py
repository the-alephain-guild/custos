#!/usr/bin/env python3
"""Read a candidate from the registry by digest and write down what was found.

`image` downloads the index, every platform's manifest, config and layers, and hashes
the bytes that arrived. Nothing reported here comes from an argument: a value either
matches what was hashed or the command refuses. `fixtures` stores an OCI artifact in a
layout directory the same way. `unused-tag` checks the release name before a push.
It never resolves a runtime identity from a tag.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import json
import os
import re
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import IO, Any
from urllib.error import HTTPError, URLError

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}")
REFERENCE = re.compile(
    r"(?P<host>[a-z0-9.-]+)/(?P<name>[a-z0-9._/-]+)@(?P<digest>sha256:[0-9a-f]{64})"
)
INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
PLATFORMS = ("linux/amd64", "linux/arm64")
REVISION_LABEL = "org.opencontainers.image.revision"
REVISION_FILE = "usr/local/share/custos/source-revision"
MAX_REGISTRY_ERROR = 64 * 1024
MAX_DOCUMENT = 4 * 1024 * 1024
MAX_LAYER = 4 * 1024 * 1024 * 1024
CHUNK = 1024 * 1024


class ObservationRefused(ValueError):
    """What the registry served is not the candidate."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ObservationRefused(message)


def _unique_fields(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(fields)
    _require(len(result) == len(fields), "ambiguous registry answer")
    return result


class _KeepTokenHome(urllib.request.HTTPRedirectHandler):
    """Blob storage is another host. It gets the request without the registry's token."""

    def __init__(self, *, allow_redirects: bool = True) -> None:
        super().__init__()
        self.allow_redirects = allow_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        _require(self.allow_redirects, "redirect during release tag check")
        target = super().redirect_request(req, fp, code, msg, headers, newurl)
        if target is not None:
            _require(newurl.startswith("https://"), "the registry redirected away from https")
            if (
                urllib.parse.urlsplit(newurl).hostname
                != urllib.parse.urlsplit(req.full_url).hostname
            ):
                target.remove_header("Authorization")
        return target


class Registry:
    """Read-only access to one repository."""

    def __init__(
        self, host: str, name: str, credential: str | None = None, *, allow_redirects: bool = True
    ) -> None:
        self._base = f"https://{host}/v2/{name}"
        self._opener = urllib.request.build_opener(_KeepTokenHome(allow_redirects=allow_redirects))
        headers = {}
        if credential:
            basic = base64.b64encode(f"token:{credential}".encode()).decode()
            headers["Authorization"] = f"Basic {basic}"
        query = urllib.parse.urlencode({"service": host, "scope": f"repository:{name}:pull"})
        with self._open(f"https://{host}/token?{query}", headers) as response:
            raw = response.read(MAX_DOCUMENT + 1)
            _require(len(raw) <= MAX_DOCUMENT, "oversized registry token response")
            auth = json.loads(raw, object_pairs_hook=_unique_fields)
            token = auth.get("token") if isinstance(auth, dict) else None
            _require(isinstance(token, str) and token.strip(), "registry did not issue a token")
            self._token = token

    def _open(self, url: str, headers: Mapping[str, str]) -> Any:
        try:
            return self._opener.open(urllib.request.Request(url, headers=dict(headers)), timeout=60)
        except HTTPError as error:
            raise ObservationRefused(f"the registry answered HTTP {error.code}") from error
        except URLError as error:
            raise ObservationRefused("the registry is unavailable") from error

    def require_unused_tag(self, tag: str) -> None:
        """Only an explicit unknown manifest permits the subsequent publish."""
        url = f"{self._base}/manifests/{tag}"
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": ", ".join(
                    (
                        INDEX,
                        MANIFEST,
                        "application/vnd.docker.distribution.manifest.list.v2+json",
                        "application/vnd.docker.distribution.manifest.v2+json",
                    )
                ),
            },
        )
        try:
            with self._opener.open(request, timeout=60):
                raise ObservationRefused("release tag already exists and cannot be repointed")
        except HTTPError as error:
            with error:
                _require(error.code == 404 and error.url == url, "registry did not confirm absence")
                raw = error.read(MAX_REGISTRY_ERROR + 1)
            _require(len(raw) <= MAX_REGISTRY_ERROR, "oversized registry error")
            document = json.loads(raw, object_pairs_hook=_unique_fields)
            errors = document.get("errors") if isinstance(document, dict) else None
            _require(
                isinstance(errors, list)
                and len(errors) == 1
                and isinstance(errors[0], dict)
                and errors[0].get("code") == "MANIFEST_UNKNOWN",
                "registry did not report an unknown manifest",
            )

    def fetch(
        self, kind: str, digest: str, sink: IO[bytes], limit: int, accept: str = "*/*"
    ) -> int:
        """Copy a manifest or blob into `sink` and refuse it unless it has this digest."""
        _require(DIGEST.fullmatch(digest), "a descriptor has no SHA-256 digest")
        headers = {"Authorization": f"Bearer {self._token}", "Accept": accept}
        seen, size = hashlib.sha256(), 0
        with self._open(f"{self._base}/{kind}/{digest}", headers) as response:
            while chunk := response.read(CHUNK):
                size += len(chunk)
                _require(size <= limit, f"{digest} is larger than allowed")
                seen.update(chunk)
                sink.write(chunk)
        _require(
            f"sha256:{seen.hexdigest()}" == digest,
            f"observed digest sha256:{seen.hexdigest()} is not {digest}",
        )
        return size


Fetch = Callable[[str, str, IO[bytes], int, str], int]


def _document(fetch: Fetch, kind: str, digest: str, media_type: str) -> dict[str, Any]:
    with tempfile.SpooledTemporaryFile(max_size=MAX_DOCUMENT) as sink:
        fetch(kind, digest, sink, MAX_DOCUMENT, media_type)
        sink.seek(0)
        value = json.loads(sink.read())
    _require(isinstance(value, dict), f"{digest} is not a JSON object")
    _require(value.get("mediaType", media_type) == media_type, f"{digest} is not {media_type}")
    return value


def _layer(fetch: Fetch, descriptor: Mapping[str, Any], diff_id: str) -> bytes | None:
    """Hash one layer, packed and unpacked. Returns the revision file if the layer has it.

    An empty result means that the layer removes the file again.
    """
    digest = descriptor["digest"]
    _require(descriptor["mediaType"] == LAYER, f"layer {digest} has an unexpected type")
    with tempfile.TemporaryFile() as packed:
        size = fetch("blobs", digest, packed, MAX_LAYER, "*/*")
        _require(size == descriptor["size"], f"layer {digest} has another size")
        packed.seek(0)
        unpacked = hashlib.sha256()
        with gzip.GzipFile(fileobj=packed) as stream:
            while chunk := stream.read(CHUNK):
                unpacked.update(chunk)
        _require(f"sha256:{unpacked.hexdigest()}" == diff_id, f"layer {digest} unpacks differently")
        packed.seek(0)
        found: bytes | None = None
        parents = REVISION_FILE.split("/")
        hidden = {"/".join([*parents[:-1], f".wh.{parents[-1]}"])}
        for depth in range(1, len(parents)):
            hidden.add("/".join([*parents[: depth - 1], f".wh.{parents[depth - 1]}"]))
            hidden.add("/".join([*parents[:depth], ".wh..wh..opq"]))
        with tarfile.open(fileobj=packed, mode="r|gz") as archive:
            for member in archive:
                name = member.name.removeprefix("./").lstrip("/")
                if name in hidden and found is None:
                    found = b""
                if name == REVISION_FILE:
                    handle = archive.extractfile(member) if member.isfile() else None
                    found = handle.read(128) if handle else b""
        return found


def observe(fetch: Fetch, digest: str, source_revision: str) -> dict[str, Any]:
    """The `observed` section of an acceptance, from the bytes behind this digest."""
    _require(REVISION.fullmatch(source_revision), "expected a full source commit id")
    index = _document(fetch, "manifests", digest, INDEX)
    rows: dict[str, str] = {}
    for item in index["manifests"]:
        platform = f"{item['platform']['os']}/{item['platform']['architecture']}"
        if platform == "unknown/unknown":
            continue  # Build attestations travel in the same index.
        _require(platform in PLATFORMS and platform not in rows, f"unexpected platform {platform}")
        rows[platform] = item["digest"]
    _require(set(rows) == set(PLATFORMS), f"the index has only {', '.join(sorted(rows)) or 'none'}")
    observed = []
    for platform in PLATFORMS:
        manifest = _document(fetch, "manifests", rows[platform], MANIFEST)
        config = _document(fetch, "blobs", manifest["config"]["digest"], CONFIG)
        _require(
            f"{config['os']}/{config['architecture']}" == platform,
            f"the {platform} manifest holds an image for another platform",
        )
        diff_ids, layers = config["rootfs"]["diff_ids"], manifest["layers"]
        _require(layers and len(layers) == len(diff_ids), f"{platform}: layer count differs")
        written: bytes = b""
        for descriptor, diff_id in zip(layers, diff_ids, strict=True):
            found = _layer(fetch, descriptor, diff_id)
            written = written if found is None else found
        label = (config["config"].get("Labels") or {}).get(REVISION_LABEL)
        recorded = written.decode("ascii", "replace").strip()
        for name, value in (("revision label", label), ("source revision file", recorded)):
            _require(value == source_revision, f"{platform}: the {name} is {value!r}")
        observed.append(
            {
                "platform": platform,
                "manifest_digest": rows[platform],
                "config_digest": manifest["config"]["digest"],
                "layers": [descriptor["digest"] for descriptor in layers],
                "revision_label": label,
                "source_revision_file": recorded,
            }
        )
    return {"index_digest": digest, "platforms": observed}


def store(fetch: Fetch, digest: str, layout: Path) -> None:
    """Keep an artifact's exact bytes under their digests, manifest last."""
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    manifest = _document(fetch, "manifests", digest, MANIFEST)
    for descriptor in (manifest["config"], *manifest["layers"]):
        target = blobs / descriptor["digest"].removeprefix("sha256:")
        if not target.exists():
            with target.open("xb") as sink:
                fetch("blobs", descriptor["digest"], sink, MAX_LAYER, "*/*")
    with (blobs / digest.removeprefix("sha256:")).open("xb") as sink:
        fetch("manifests", digest, sink, MAX_DOCUMENT, MANIFEST)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    unused = commands.add_parser("unused-tag")
    unused.add_argument("--image", required=True)
    unused.add_argument("--tag", required=True)
    image = commands.add_parser("image")
    image.add_argument("--source-revision", required=True)
    image.add_argument("--output", type=Path, required=True)
    fixtures = commands.add_parser("fixtures")
    fixtures.add_argument("--layout", type=Path, required=True)
    for command in (image, fixtures):
        command.add_argument("--reference", required=True, help="repository@sha256:...")
        command.add_argument(
            "--credential-env", help="environment variable with a token for a private repository"
        )
    args = parser.parse_args(argv)
    try:
        if args.command == "unused-tag":
            _require(args.image == "ghcr.io/the-alephain-guild/custos", "unexpected release image")
            _require(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", args.tag), "invalid release tag")
            release_token = os.environ.get("REGISTRY_TOKEN", "")
            _require(release_token.strip(), "missing registry credential")
            host, name = args.image.split("/", 1)
            registry = Registry(host, name, release_token, allow_redirects=False)
            registry.require_unused_tag(args.tag)
            return 0
        found = REFERENCE.fullmatch(args.reference)
        _require(found, "expected a reference by digest")
        assert found is not None
        credential = os.environ[args.credential_env] if args.credential_env else None
        fetch = Registry(found["host"], found["name"], credential).fetch
        if args.command == "image":
            document = observe(fetch, found["digest"], args.source_revision)
            with args.output.open("x", encoding="utf-8") as output:
                output.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
        else:
            store(fetch, found["digest"], args.layout)
    except (KeyError, OSError, TypeError, ValueError, tarfile.TarError) as error:
        print(f"candidate observation refused: {type(error).__name__}: {error}", file=sys.stderr)
        return 2
    print(f"observed {args.reference}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
