"""Which venue a connector trades on, and which module builds its client configs.

Deliberately free of NautilusTrader imports. Three callers need these answers on a
base install where the nautilus extra is absent: execution admission asks whether a
connector is supported at all, the sandbox RunnerFact host has to name the venue its
facts are about, and the host resolves the venue module before importing it.

The venue names duplicate constants the adapters define (``BINANCE_VENUE``,
``SODEX_SPOT``, ``SODEX_PERPS``). That duplication is the price of staying
importable without NautilusTrader, and it is held in place by a drift-guard test
rather than by care -- see ``tests/test_nt_venue_wiring.py``.
"""

from __future__ import annotations

__all__ = [
    "ACCOUNT_MODEL_BY_CONNECTOR",
    "VENUE_BY_CONNECTOR",
    "account_model_for_connector",
    "order_gate_account_binding",
    "VENUE_MODULE_BY_CONNECTOR",
    "venue_for_connector",
    "venue_module_name_for",
    "venue_module_name_for_venue",
]

# connector (spec.connector) -> the venue it trades on. This is the name that reaches
# the wire: signed RunnerFacts carry it, and the fill event ids are scoped under it,
# so it is a claim about where the order went and not a display label.
VENUE_BY_CONNECTOR: dict[str, str] = {
    "binance": "BINANCE",
    "binance_perpetual": "BINANCE",
    "okx": "OKX",
    "okx_perpetual": "OKX",
    # Spot and perps are separate venues on SoDEX rather than one venue with a
    # product type: they differ in signing domain, API key set, balances and
    # reference price, and the adapter models them apart for that reason.
    "sodex": "SODEX_SPOT",
    "sodex_perpetual": "SODEX_PERPS",
}

# connector -> the module that turns a spec into that venue's NT client configs.
VENUE_MODULE_BY_CONNECTOR: dict[str, str] = {
    "binance": "venue_binance",
    "binance_perpetual": "venue_binance",
    "okx": "venue_okx",
    "okx_perpetual": "venue_okx",
    "sodex": "venue_sodex",
    "sodex_perpetual": "venue_sodex",
}


# connector -> how its account settles, for the order gate. Spot holds what it bought
# and cannot sell what it does not hold; margin can open the other side. Papertrade is
# margin: it never reaches the rules that tell the two apart, and margin lets less out.
# Read from the connector and never from the execution config, whose live builders do
# not carry an account type. A drift-guard test holds this against each venue module.
ACCOUNT_MODEL_BY_CONNECTOR: dict[str, str] = {
    "binance": "spot",
    "okx": "spot",
    "sodex": "spot",
    "binance_perpetual": "margin",
    "okx_perpetual": "margin",
    "sodex_perpetual": "margin",
    "papertrade": "margin",
}


def account_model_for_connector(connector: str) -> str:
    """``spot`` or ``margin`` for a connector, rejecting one with no recorded model."""
    model = ACCOUNT_MODEL_BY_CONNECTOR.get(str(connector).lower())
    if model is None:
        raise NotImplementedError(f"connector {connector!r} has no recorded account model")
    return model


def order_gate_account_binding(connector: str) -> tuple[str, str | None]:
    """The account model and, for spot, the venue whose cache account confirms it."""
    model = account_model_for_connector(connector)
    return model, (venue_for_connector(connector) if model == "spot" else None)


def venue_module_name_for(connector: str) -> str:
    """The venue module for a connector, rejecting one this runner has no wiring for."""
    module_name = VENUE_MODULE_BY_CONNECTOR.get(connector.lower())
    if module_name is None:
        raise NotImplementedError(
            f"connector {connector!r} has no venue wiring in this runner "
            f"(wired: {', '.join(sorted(VENUE_MODULE_BY_CONNECTOR))})"
        )
    return module_name


def venue_for_connector(connector: str) -> str:
    """The venue a connector trades on, rejecting one this runner has no wiring for."""
    venue = VENUE_BY_CONNECTOR.get(connector.lower())
    if venue is None:
        raise NotImplementedError(
            f"connector {connector!r} has no venue wiring in this runner "
            f"(wired: {', '.join(sorted(VENUE_BY_CONNECTOR))})"
        )
    return venue


def venue_module_name_for_venue(venue: str) -> str | None:
    """The venue module for a venue as NautilusTrader names it, or None if none is wired.

    What a position or an instrument carries is its venue, not the connector that
    traded it. Every venue here is wired by exactly one module, so the answer is
    unambiguous.
    """
    for connector, name in VENUE_BY_CONNECTOR.items():
        if name == str(venue).upper():
            return VENUE_MODULE_BY_CONNECTOR[connector]
    return None
