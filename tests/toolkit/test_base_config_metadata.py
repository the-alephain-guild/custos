"""The base config describes the risk fields the way the config objects check them.

``base_config.yaml`` carries ``enum``, ``minimum`` and ``maximum`` next to each value, for
whoever shows or checks a configuration before it is loaded. The runtime never reads them:
it goes by the ``__post_init__`` of the config objects. So the two could say different
things of one value, and a configuration the strategy loads could be refused by its own
metadata. Both sides are asked here about the same values.
"""

from collections.abc import Callable
from importlib.resources import files

import pytest
import yaml

pytest.importorskip("msgspec")
pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.config.risk import (  # noqa: E402
    SL_TP_MODES,
    build_risk_config,
)

_STEP = 0.0001


def _risk() -> dict:
    text = files("custos_toolkit.config").joinpath("base_config.yaml").read_text("utf-8")
    return yaml.safe_load(text)["risk"]


def _described(field: dict, value: float) -> bool:
    """Whether the metadata of ``field`` admits ``value``."""
    return (
        value >= field.get("minimum", float("-inf"))
        and value > field.get("exclusiveMinimum", float("-inf"))
        and value <= field.get("maximum", float("inf"))
    )


def _loads(section: str, name: str, value: object) -> bool:
    try:
        build_risk_config({section: {name: value}})
    except ValueError:
        return False
    return True


def test_the_stop_modes_described_are_the_ones_accepted() -> None:
    assert tuple(_risk()["trade"]["sl_tp_mode"]["enum"]) == SL_TP_MODES


def test_every_stop_mode_is_explained() -> None:
    description = _risk()["trade"]["sl_tp_mode"]["description"]
    explained = [line.split(":")[0].strip() for line in description.strip().splitlines()]
    assert tuple(explained) == SL_TP_MODES


@pytest.mark.parametrize(
    ("section", "name"),
    [
        ("trade", "max_loss_pct"),
        ("global", "max_daily_loss"),
        ("global", "max_drawdown"),
        ("global", "max_daily_profit"),
    ],
)
@pytest.mark.parametrize("value", [-_STEP, 0.0, _STEP, 0.4, 1.0, 1.0 + _STEP, 5.0])
def test_a_ratio_is_described_as_it_is_checked(section: str, name: str, value: float) -> None:
    assert _described(_risk()[section][name], value) is _loads(section, name, value)


@pytest.mark.parametrize("name", ["consecutive_loss_pause", "max_daily_trades"])
@pytest.mark.parametrize("value", [0, 1, 50])
def test_a_count_that_loads_is_described(name: str, value: int) -> None:
    """Zero switches either limit off, and neither has a largest value."""
    assert _loads("global", name, value)
    assert _described(_risk()["global"][name], value)


def _fields(node: object, path: str = "") -> list[tuple[str, dict]]:
    if not isinstance(node, dict):
        return []
    if "value" in node and "type" in node:
        return [(path, node)]
    return [found for key, child in node.items() for found in _fields(child, f"{path}.{key}")]


def _in_enum(field: dict) -> bool:
    return "enum" not in field or field["value"] in field["enum"]


def _in_range(field: dict) -> bool:
    bounds = {"minimum", "exclusiveMinimum", "maximum"} & set(field)
    return not bounds or _described(field, field["value"])


@pytest.mark.parametrize("holds", [_in_enum, _in_range])
def test_every_risk_default_meets_its_own_metadata(holds: Callable[[dict], bool]) -> None:
    fields = _fields(_risk())
    assert len(fields) > 20
    assert [path for path, field in fields if not holds(field)] == []
