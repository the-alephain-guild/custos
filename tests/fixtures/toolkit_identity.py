"""A runtime toolkit identity and artifacts whose build identity agrees, or not.

A host refuses a live deployment whose strategy was built against another toolkit
or engine than its image runs, so a live test needs both sides. These stand in
for the image identity file and for the two activated artifact channels: a
strategy release carries its BOM, a development snapshot its wheel metadata.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

from custos.artifacts.development_runtime import ActivatedDevelopmentStrategyArtifact
from custos.artifacts.runtime import ActivatedStrategyArtifact
from custos.core.toolkit_identity import RuntimeToolkitIdentity

RC = "0.1.0rc10"
MANIFEST = "sha256:" + "9" * 64
WHEEL = "a" * 64
ENGINE = "2.0.0rc5+sodex.3"


def runtime_identity(**overrides: object) -> RuntimeToolkitIdentity:
    values: dict[str, object] = {
        "trusted": True,
        "candidate_version": RC,
        "manifest_digest": MANIFEST,
        "nautilus_wheel_sha256": WHEEL,
        "engine_version": ENGINE,
        **overrides,
    }
    return RuntimeToolkitIdentity(**values)  # type: ignore[arg-type]


def running(**overrides: object) -> Callable[[], RuntimeToolkitIdentity]:
    """What a host is given to observe its image: always the same identity."""

    identity = runtime_identity(**overrides)
    return lambda: identity


def release_bom(**overrides: object) -> dict[str, object]:
    return {
        "toolkit_coordinate": f"ghcr.io/example/custos-strategy-toolkit@{MANIFEST}",
        "toolkit_wheel_sha256": WHEEL,
        "engine_version": ENGINE,
        **overrides,
    }


class _Provider:
    def __init__(self, strategy_factory: Callable[[], object]) -> None:
        self._strategy_factory = strategy_factory
        self.created: list[object] = []

    def create_strategy(self) -> object:
        strategy = self._strategy_factory()
        self.created.append(strategy)
        return strategy


def release_artifact(
    strategy_factory: Callable[[], object],
    *,
    bom: dict[str, object] | None = None,
    activation_id: str = "activation-release",
) -> ActivatedStrategyArtifact:
    """An activated strategy release, the class the runner hands a host, carrying a BOM.

    Only the parts a host reads are real; the verification that produced them is
    out of scope here. ``artifact.strategy_provider.created`` lists every strategy
    the host built.
    """

    prepared = SimpleNamespace(
        activation_id=activation_id,
        release_authority=SimpleNamespace(release_bom=bom or release_bom()),
    )
    return ActivatedStrategyArtifact(
        prepared=prepared,  # type: ignore[arg-type]
        activation_root=Path("/nonexistent/activation"),
        strategy_provider=_Provider(strategy_factory),  # type: ignore[arg-type]
    )


def development_artifact(
    strategy_factory: Callable[[], object],
    activation_root: Path,
    *,
    toolkit: str = RC,
    engine: str = ENGINE,
) -> ActivatedDevelopmentStrategyArtifact:
    """An activated sandbox development snapshot whose wheel metadata pins the build."""

    dist_info = activation_root / "example_strategy-2.1.1.dist-info"
    dist_info.mkdir(parents=True, exist_ok=True)
    (dist_info / "METADATA").write_text(
        "Metadata-Version: 2.1\n"
        "Name: example-strategy\n"
        "Version: 2.1.1\n"
        f"Requires-Dist: custos-strategy-toolkit=={toolkit}\n"
        f"Requires-Dist: nautilus-trader=={engine}\n\n",
        encoding="utf-8",
    )
    prepared = SimpleNamespace(
        activation_id="activation-development", verified_artifact=SimpleNamespace()
    )
    return ActivatedDevelopmentStrategyArtifact(
        prepared=prepared,  # type: ignore[arg-type]
        activation_root=activation_root,
        strategy_provider=_Provider(strategy_factory),  # type: ignore[arg-type]
    )
