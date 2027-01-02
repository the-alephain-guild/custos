"""Match a release's package, workspace lock, tag and built distributions before signing."""

from __future__ import annotations

import argparse
import json
import re
import sys
import tarfile
import tomllib
import zipfile
from email.parser import BytesParser
from pathlib import Path

_STABLE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")


ADAPTER = "packages/custos-strategy-toolkit-nautilus/pyproject.toml"
PENDING = "The toolkit version is pending registration."


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def release_entry(notes: str, version: str) -> str:
    entries = re.split(r"(?m)(?=^## \[)", notes)
    matches = [entry for entry in entries if entry.startswith(f"## [{version}]")]
    _require(
        len(matches) == 1 and bool(matches[0].partition("\n")[2].strip()),
        f"expected one release note for v{version}",
    )
    return matches[0]


def dependency_note(adapter: str, candidate: str) -> str:
    _require(
        re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+rc[1-9][0-9]*", candidate) is not None,
        "invalid toolkit candidate",
    )
    dependencies = tomllib.loads(adapter)["project"]["dependencies"]
    pins = [dep for dep in dependencies if dep.startswith("nautilus-trader")]
    _require(
        len(pins) == 1
        and re.fullmatch(r"nautilus-trader==[0-9][a-zA-Z0-9.+-]*", pins[0]) is not None,
        "expected one pinned NautilusTrader dependency",
    )
    engine = pins[0].removeprefix("nautilus-trader==")
    return f"Requires NautilusTrader `{engine}` and toolkit `{candidate}`."


def dependency_line(entry: str) -> str:
    lines = [
        line
        for line in entry.splitlines()
        if line == PENDING or line.startswith("Requires NautilusTrader ")
    ]
    _require(len(lines) == 1, "expected one toolkit dependency line in the release notes")
    return lines[0]


def check_release_dependencies(root: Path, directory: Path, version: str) -> None:
    authority = json.loads((directory / "toolkit-authority.json").read_bytes())
    expected = dependency_note((root / ADAPTER).read_text(), authority["candidate_version"])
    entry = release_entry((root / "CHANGELOG.md").read_text(), version)
    _require(
        dependency_line(entry) == expected, f"release notes mismatch for v{version}. {expected}"
    )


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
    release_entry(notes, version)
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
            check_release_dependencies(Path.cwd(), args.dist, version)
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
