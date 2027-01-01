"""Match a release's package, workspace lock, tag and built distributions before signing."""

from __future__ import annotations

import argparse
import re
import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

_STABLE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def source_version(root: Path, ref: str, image_tag: str) -> str:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    _require(
        project["name"] == "custos-runner" and _STABLE.fullmatch(version) is not None,
        "expected the stable custos-runner package version",
    )
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    runner = [row for row in lock["package"] if row["name"] == "custos-runner"]
    _require(
        len(runner) == 1
        and runner[0]["version"] == version
        and runner[0]["source"] == {"editable": "."},
        "runner version or source differs in uv.lock",
    )
    tag = f"v{version}"
    if ref != "refs/heads/main":
        _require(
            ref == f"refs/tags/{tag}" and image_tag == tag,
            f"source ref and image tag must both name {tag}",
        )
    elif re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", image_tag):
        # Manual builds can also use a unique non-version discovery name.
        _require(image_tag in (version, tag), f"image tag differs from {tag}")
    notes = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    entries = re.split(r"(?m)(?=^## \[)", notes)
    matches = [entry.partition("\n")[2] for entry in entries if entry.startswith(f"## [{version}]")]
    _require(len(matches) == 1 and bool(matches[0].strip()), f"expected one release note for {tag}")
    return version


def _metadata(raw: bytes, version: str) -> None:
    metadata = BytesParser().parsebytes(raw, headersonly=True)
    _require(
        metadata.get_all("Name") == ["custos-runner"] and metadata.get_all("Version") == [version],
        f"built package metadata differs from custos-runner {version}",
    )


def check_dist(directory: Path, version: str) -> None:
    stem = f"custos_runner-{version}"
    wheel = directory / f"{stem}-py3-none-any.whl"
    archive = directory / f"{stem}.tar.gz"
    _require(
        list(directory.glob("custos_runner-*.whl")) == [wheel],
        f"expected exactly one runner wheel named {wheel.name}",
    )
    _require(
        list(directory.glob("*.tar.gz")) == [archive],
        f"expected exactly one runner source archive named {archive.name}",
    )
    with zipfile.ZipFile(wheel) as package:
        names = [name for name in package.namelist() if name.endswith(".dist-info/METADATA")]
        _require(names == [f"{stem}.dist-info/METADATA"], "ambiguous runner wheel metadata")
        _metadata(package.read(names[0]), version)
    with tarfile.open(archive, "r:gz") as package_source:
        infos = [entry for entry in package_source if entry.name.endswith("/PKG-INFO")]
        _require(
            len(infos) == 1 and infos[0].isfile() and infos[0].name == f"{stem}/PKG-INFO",
            "ambiguous runner source archive metadata",
        )
        stream = package_source.extractfile(infos[0])
        if stream is None:
            raise ValueError("missing source archive metadata")
        _metadata(stream.read(), version)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref", required=True)
    parser.add_argument("--image-tag", required=True)
    parser.add_argument("--dist", type=Path)
    args = parser.parse_args()
    try:
        version = source_version(Path.cwd(), args.ref, args.image_tag)
        if args.dist is not None:
            check_dist(args.dist, version)
    except (
        OSError,
        KeyError,
        ValueError,
        TypeError,
        tarfile.TarError,
        zipfile.BadZipFile,
    ) as error:
        print(f"release version refused: {error}", file=sys.stderr)
        return 2
    print(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
