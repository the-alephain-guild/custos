"""Whether a strategy runs on the toolkit and engine it was built against.

A strategy release records the toolkit it was built with: its BOM names the
toolkit manifest digest, the adapter wheel digest and the engine version. The
runner runs the toolkit installed in its image, and the image records what that
is in ``toolkit-identity.json``, written at build time from the installed wheel
bytes. The two sides are compared at deployment:

- ``RuntimeToolkitIdentity`` is what this process runs. The identity file is read
  as a stable regular file and cross-checked against the installed distribution
  versions. No file means a source build; a file that disagrees with the installed
  versions, or that is not a regular file, is not trusted and counts as a source
  build too.
- ``BuildToolkitIdentity`` is what the release was built against: the BOM of a
  strategy release, or the dependency pins in the wheel metadata of a sandbox
  development snapshot. The manifest digest is not mapped back to a candidate
  version: neither the runner nor the image carries the receipts that would do it.
- ``judge`` compares them and returns one of four states.

Live refuses anything but ``consistent`` before the strategy is built; testnet and
sandbox deploy and warn. The upgrade check runs the same ``judge``.
"""

from __future__ import annotations

import importlib.metadata
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.parser import Parser
from enum import StrEnum
from pathlib import Path

from custos.core.log import get_logger

log = get_logger("custos.toolkit-identity")

TOOLKIT_IDENTITY_FILE = Path("/usr/local/share/custos/toolkit-identity.json")
BASE_DISTRIBUTION = "custos-strategy-toolkit"
NAUTILUS_DISTRIBUTION = "custos-strategy-toolkit-nautilus"
ENGINE_DISTRIBUTION = "nautilus-trader"
_IDENTITY_SCHEMA_VERSION = 1
_MANIFEST_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[0-9A-Za-z.+!_-]{1,64}")
# A Requires-Dist line pinned to one version: "name==1.0", "name[extra]==1.0",
# "name (==1.0)", with an optional environment marker after a semicolon.
_EXACT_PIN = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*"
    r"\(?\s*==\s*(?P<version>[^\s;,()]+)\s*\)?\s*(?:;.*)?$"
)


class ToolkitConsistencyState(StrEnum):
    CONSISTENT = "consistent"
    DIFFERS = "differs"
    RUNTIME_SOURCE_BUILD = "runtime_source_build"
    BUILD_UNREADABLE = "build_unreadable"


class Mismatch(StrEnum):
    TOOLKIT_MANIFEST = "toolkit_manifest"
    TOOLKIT_WHEEL = "toolkit_wheel"
    TOOLKIT_VERSION = "toolkit_version"
    ENGINE = "engine"


# Why live refuses, by state; a ``differs`` that is only the engine has its own code.
REFUSAL_REASON = {
    ToolkitConsistencyState.DIFFERS: "runtime_toolkit_differs_from_build",
    ToolkitConsistencyState.RUNTIME_SOURCE_BUILD: "runtime_toolkit_source_build",
    ToolkitConsistencyState.BUILD_UNREADABLE: "build_toolkit_unreadable",
}
ENGINE_REFUSAL_REASON = "runtime_engine_differs_from_build"


@dataclass(frozen=True, slots=True)
class RuntimeToolkitIdentity:
    """The toolkit and engine this process runs.

    ``candidate_version`` and the digests are set only when the image identity is
    trusted; ``engine_version`` comes from the installed engine in every case.
    """

    trusted: bool
    candidate_version: str | None
    manifest_digest: str | None
    nautilus_wheel_sha256: str | None
    engine_version: str | None


@dataclass(frozen=True, slots=True)
class BuildToolkitIdentity:
    """The toolkit and engine a strategy was built against.

    A strategy release gives the manifest and wheel digests; a development
    snapshot gives the pinned toolkit version. ``unreadable`` says why neither
    could be read, and then nothing else is set.
    """

    channel: str
    manifest_digest: str | None = None
    toolkit_wheel_sha256: str | None = None
    toolkit_version: str | None = None
    engine_version: str | None = None
    unreadable: str | None = None


@dataclass(frozen=True, slots=True)
class ToolkitConsistency:
    state: ToolkitConsistencyState
    # The runtime candidate version, only while the runtime identity is trusted. On
    # live a deployment that started is consistent, so this is also the build rc.
    runtime_candidate_version: str | None
    mismatches: tuple[Mismatch, ...]
    build: BuildToolkitIdentity
    runtime: RuntimeToolkitIdentity

    @property
    def consistent(self) -> bool:
        return self.state is ToolkitConsistencyState.CONSISTENT

    def refusal_reason(self) -> str | None:
        if self.consistent:
            return None
        if self.state is ToolkitConsistencyState.DIFFERS and self.mismatches == (Mismatch.ENGINE,):
            return ENGINE_REFUSAL_REASON
        return REFUSAL_REASON[self.state]

    def summary(self) -> dict[str, object]:
        """Versions, digest prefixes, the state and what differs; nothing else."""

        return {
            "state": self.state.value,
            "mismatches": [mismatch.value for mismatch in self.mismatches],
            "build_channel": self.build.channel,
            "build_toolkit_manifest": _prefix(self.build.manifest_digest),
            "build_toolkit_version": self.build.toolkit_version,
            "build_engine_version": self.build.engine_version,
            "runtime_candidate_version": self.runtime_candidate_version,
            "runtime_toolkit_manifest": _prefix(self.runtime.manifest_digest),
            "runtime_engine_version": self.runtime.engine_version,
        }


def _prefix(digest: str | None) -> str | None:
    if digest is None:
        return None
    return digest.removeprefix("sha256:")[:12]


def _installed_engine_version(
    installed_version: Callable[[str], str],
) -> str | None:
    try:
        return installed_version(ENGINE_DISTRIBUTION)
    except importlib.metadata.PackageNotFoundError:
        return None


def _read_identity_file(path: Path) -> bytes:
    from custos.artifacts.sigstore_verifier import _read_stable_regular_file

    return _read_stable_regular_file(path, "runtime toolkit identity")


def observe_runtime_toolkit_identity(
    path: Path = TOOLKIT_IDENTITY_FILE,
    installed_version: Callable[[str], str] = importlib.metadata.version,
) -> RuntimeToolkitIdentity:
    """Read the image identity and cross-check it against the installed toolkit."""

    engine_version = _installed_engine_version(installed_version)
    untrusted = RuntimeToolkitIdentity(
        trusted=False,
        candidate_version=None,
        manifest_digest=None,
        nautilus_wheel_sha256=None,
        engine_version=engine_version,
    )
    if not path.exists() and not path.is_symlink():
        return untrusted
    try:
        document = json.loads(_read_identity_file(path))
        candidate = document["candidate_version"]
        manifest = document["manifest_digest"]
        wheel = document["nautilus_wheel_sha256"]
        if document.get("schema_version") != _IDENTITY_SCHEMA_VERSION:
            raise ValueError("toolkit identity schema version differs")
        if not (
            isinstance(candidate, str)
            and _VERSION.fullmatch(candidate)
            and isinstance(manifest, str)
            and _MANIFEST_DIGEST.fullmatch(manifest)
            and isinstance(wheel, str)
            and _SHA256.fullmatch(wheel)
        ):
            raise ValueError("toolkit identity fields are malformed")
        installed = {
            name: installed_version(name) for name in (BASE_DISTRIBUTION, NAUTILUS_DISTRIBUTION)
        }
        if any(version != candidate for version in installed.values()):
            raise ValueError(
                "installed toolkit versions differ from the image identity: "
                + ", ".join(f"{name} {version}" for name, version in sorted(installed.items()))
                + f" against {candidate}"
            )
    except Exception as error:  # noqa: BLE001 - an untrusted identity is a source build
        log.error(
            "runtime_toolkit_identity_untrusted",
            path=str(path),
            error_type=type(error).__name__,
            detail=str(error)[:200],
        )
        return untrusted
    return RuntimeToolkitIdentity(
        trusted=True,
        candidate_version=candidate,
        manifest_digest=manifest,
        nautilus_wheel_sha256=wheel,
        engine_version=engine_version,
    )


def build_identity_from_release_bom(bom: Mapping[str, object]) -> BuildToolkitIdentity:
    """The toolkit and engine a strategy release's BOM records."""

    coordinate = bom.get("toolkit_coordinate")
    wheel = bom.get("toolkit_wheel_sha256")
    engine = bom.get("engine_version")
    manifest = coordinate.rpartition("@")[2] if isinstance(coordinate, str) else None
    if manifest is None or not _MANIFEST_DIGEST.fullmatch(manifest):
        return BuildToolkitIdentity("release", unreadable="toolkit_coordinate has no digest")
    if not isinstance(wheel, str) or not _SHA256.fullmatch(wheel):
        return BuildToolkitIdentity("release", unreadable="toolkit_wheel_sha256 is missing")
    if not isinstance(engine, str) or not _VERSION.fullmatch(engine):
        return BuildToolkitIdentity("release", unreadable="engine_version is missing")
    return BuildToolkitIdentity(
        "release",
        manifest_digest=manifest,
        toolkit_wheel_sha256=wheel,
        engine_version=engine,
    )


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def build_identity_from_wheel_metadata(metadata: str) -> BuildToolkitIdentity:
    """The toolkit and engine a development snapshot's wheel pins."""

    pins: dict[str, str] = {}
    for requirement in Parser().parsestr(metadata).get_all("Requires-Dist") or []:
        match = _EXACT_PIN.match(requirement)
        if match is not None:
            pins.setdefault(_normalized(match["name"]), match["version"])
    toolkit = pins.get(BASE_DISTRIBUTION) or pins.get(NAUTILUS_DISTRIBUTION)
    engine = pins.get(ENGINE_DISTRIBUTION)
    if toolkit is None:
        return BuildToolkitIdentity("development", unreadable="no exact toolkit pin")
    if engine is None:
        return BuildToolkitIdentity("development", unreadable="no exact engine pin")
    return BuildToolkitIdentity("development", toolkit_version=toolkit, engine_version=engine)


def build_identity_from_activation_root(root: Path) -> BuildToolkitIdentity:
    """Read the METADATA of the single wheel distribution activated under ``root``."""

    dist_infos = sorted(root.glob("*.dist-info"))
    if len(dist_infos) != 1:
        return BuildToolkitIdentity(
            "development", unreadable=f"expected one dist-info, found {len(dist_infos)}"
        )
    try:
        metadata = (dist_infos[0] / "METADATA").read_text(encoding="utf-8")
    except OSError as error:
        return BuildToolkitIdentity(
            "development", unreadable=f"wheel metadata is unreadable: {type(error).__name__}"
        )
    return build_identity_from_wheel_metadata(metadata)


def build_identity_of(artifact: object) -> BuildToolkitIdentity:
    """The build identity of an activated artifact, whichever channel it came from."""

    prepared = getattr(artifact, "prepared", None)
    release_authority = getattr(prepared, "release_authority", None)
    if release_authority is not None:
        bom = getattr(release_authority, "release_bom", None)
        if isinstance(bom, Mapping):
            return build_identity_from_release_bom(bom)
        return BuildToolkitIdentity("release", unreadable="release BOM is missing")
    if getattr(prepared, "verified_artifact", None) is not None:
        root = getattr(artifact, "activation_root", None)
        if isinstance(root, Path):
            return build_identity_from_activation_root(root)
        return BuildToolkitIdentity("development", unreadable="activation root is missing")
    return BuildToolkitIdentity("unknown", unreadable="artifact carries no build identity")


def judge(build: BuildToolkitIdentity, runtime: RuntimeToolkitIdentity) -> ToolkitConsistency:
    """Compare what the strategy was built against with what this process runs."""

    candidate = runtime.candidate_version if runtime.trusted else None
    mismatches: list[Mismatch] = []
    if build.unreadable is None:
        if runtime.trusted:
            if build.channel == "release":
                if build.manifest_digest != runtime.manifest_digest:
                    mismatches.append(Mismatch.TOOLKIT_MANIFEST)
                if build.toolkit_wheel_sha256 != runtime.nautilus_wheel_sha256:
                    mismatches.append(Mismatch.TOOLKIT_WHEEL)
            elif build.toolkit_version != runtime.candidate_version:
                mismatches.append(Mismatch.TOOLKIT_VERSION)
        # The engine is observable without the image identity, so it is compared
        # for a source build too.
        if build.engine_version != runtime.engine_version:
            mismatches.append(Mismatch.ENGINE)
    if build.unreadable is not None:
        state = ToolkitConsistencyState.BUILD_UNREADABLE
    elif not runtime.trusted:
        state = ToolkitConsistencyState.RUNTIME_SOURCE_BUILD
    elif mismatches:
        state = ToolkitConsistencyState.DIFFERS
    else:
        state = ToolkitConsistencyState.CONSISTENT
    return ToolkitConsistency(
        state=state,
        runtime_candidate_version=candidate,
        mismatches=tuple(mismatches),
        build=build,
        runtime=runtime,
    )


__all__ = [
    "BuildToolkitIdentity",
    "ENGINE_REFUSAL_REASON",
    "Mismatch",
    "REFUSAL_REASON",
    "RuntimeToolkitIdentity",
    "TOOLKIT_IDENTITY_FILE",
    "ToolkitConsistency",
    "ToolkitConsistencyState",
    "build_identity_from_activation_root",
    "build_identity_from_release_bom",
    "build_identity_from_wheel_metadata",
    "build_identity_of",
    "judge",
    "observe_runtime_toolkit_identity",
]
