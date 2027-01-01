"""What an entry's client order id says about who sent it."""

from __future__ import annotations

import re

import pytest

pytest.importorskip("nautilus_trader")

from custos_toolkit_nautilus.adapter.entry_order_ids import (  # noqa: E402
    EntryOrigin,
    entry_origin,
    new_entry_order_id,
)
from nautilus_trader.common import Clock, OrderFactory  # noqa: E402
from nautilus_trader.model import StrategyId, TraderId  # noqa: E402

_INSTANCE = "CUSTOS-0f1e2d3c4b5a69788796"


def _factory(trader: str = _INSTANCE, strategy: str = "Trend-000", *, uuids: bool = True):
    return OrderFactory(
        TraderId(trader),
        StrategyId(strategy),
        Clock.new_test(),
        use_uuid_client_order_ids=uuids,
        use_hyphens_in_client_order_ids=not uuids,
    )


def test_an_id_keeps_the_form_every_venue_takes_and_none_repeats() -> None:
    factory = _factory()
    ids = {str(new_entry_order_id(factory)) for _ in range(1000)}
    assert len(ids) == 1000
    assert all(re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", each) for each in ids)


@pytest.mark.parametrize("uuids", [True, False], ids=["bare UUID", "the engine's own form"])
def test_a_later_start_of_the_same_deployment_knows_its_own(uuids) -> None:
    order_id = new_entry_order_id(_factory(uuids=uuids))
    assert entry_origin(_factory(uuids=uuids), order_id) is EntryOrigin.OWN
    # Its class may have another name in a new version of the strategy.
    assert entry_origin(_factory(strategy="TrendV2-000"), order_id) is EntryOrigin.OWN
    assert entry_origin(_factory("CUSTOS-ffffffffffffffffffff"), order_id) is EntryOrigin.UNKNOWN


def test_an_id_of_an_earlier_toolkit_proves_nothing() -> None:
    factory = _factory()
    assert entry_origin(factory, factory.generate_client_order_id()) is EntryOrigin.UNKNOWN
    without_hyphens = "O20261224061444" + "0f1e2d3c4b5a69788796" + "0001"
    assert entry_origin(factory, without_hyphens) is EntryOrigin.UNKNOWN


@pytest.mark.parametrize(
    "order_id",
    ["web_Zk3aP9", "ios_9fKq2", "6gCrw2kRUAF9CvJDGP16IP", "28141225091", "autoclose-17", ""],
)
def test_an_id_this_toolkit_never_gave_is_somebody_elses(order_id) -> None:
    assert entry_origin(_factory(), order_id) is EntryOrigin.FOREIGN
