"""Venue-config helpers — pure functions from spec+credential to NT client configs.

Opens with the cross-venue drift guard: the host's per-mode venue allow-list is what
execution admission answers from, and it is a plain set of strings with no venue code
behind it. These tests hold it against what the venue modules can actually build, so
widening one side alone turns red instead of admitting a deployment that then fails at
assembly (or refusing one that would have worked).

The rest covers the failure-mode contract for the Binance venue-assembly layer:
- sandbox data uses the anonymous public feed and ignores bootstrap credentials
- missing api_key in an authenticated mode -> KeyError (fail-fast, no NT build)
- unsupported connector (non-binance) -> NotImplementedError (explicit reject)

Plus happy-path field assertions on the constructed NT config objects. Requires
the nautilus extra (NautilusTrader); skipped cleanly when it is absent.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("nautilus_trader")

from nautilus_trader.adapters.binance import (  # noqa: E402
    BinanceEnvironment,
    BinanceProductType,
    BinanceSpotMarketDataMode,
)
from nautilus_trader.model import AccountType, Money, Venue  # noqa: E402

from custos.engines.nautilus import venue_binance  # noqa: E402
from custos.engines.nautilus.venue_binance import (  # noqa: E402
    _BINANCE_CONNECTORS,
    binance_account_id,
    build_binance_futures_leverages,
    build_data_client_config,
    build_data_client_config_for_mode,
    build_exec_client_config_live,
    build_exec_client_config_sandbox,
    build_exec_client_config_testnet,
    build_instrument_id_strings,
    build_sandbox_leverage,
    data_environment_for_mode,
    require_live_owner_evidence,
)


def _approved_spec(connector: str = "binance_perpetual") -> dict:
    spec = _spec(connector)
    spec["promotion_id"] = "44444444-4444-4444-8444-444444444444"
    spec["promotion_evidence_digest"] = "a" * 64
    return spec


# Every venue module this runner dispatches to. Read from the host's own dispatch
# table rather than listed here, so a venue added there without a row below cannot
# pass by being forgotten.
def _venue_modules() -> dict[str, object]:
    from custos.engines.nautilus.host import _venue_module_for
    from custos.engines.nautilus.venues import VENUE_MODULE_BY_CONNECTOR

    return {connector: _venue_module_for(connector) for connector in VENUE_MODULE_BY_CONNECTOR}


@pytest.mark.parametrize("mode", ["sandbox", "testnet", "live"])
def test_the_allow_list_for_a_mode_is_exactly_what_the_venue_modules_wire(mode: str) -> None:
    from custos.engines.nautilus.host import _VENUES_BY_MODE

    wired: set[str] = set()
    for module in set(_venue_modules().values()):
        wired |= module.CONNECTORS_BY_MODE[mode]
    assert _VENUES_BY_MODE[mode] == frozenset(wired)


@pytest.mark.parametrize("mode", ["sandbox", "testnet", "live"])
def test_every_allowed_connector_can_actually_build_that_modes_exec_config(mode: str) -> None:
    """Declaring a mode is not wiring it — the builder has to exist and return.

    The allow-list and CONNECTORS_BY_MODE are both declarations, so checking them
    against each other alone would let a pair of matching lies through. This asks the
    venue module to build the thing.
    """
    from custos.engines.nautilus.host import _VENUES_BY_MODE, _venue_module_for

    for connector in _VENUES_BY_MODE[mode]:
        module = _venue_module_for(connector)
        spec = _spec_for(connector)
        if mode == "sandbox":
            config = module.build_exec_client_config_sandbox(
                spec, _credential_for(connector), ["10_000 USDT"]
            )
        elif mode == "testnet":
            config = module.build_exec_client_config_testnet(spec, _credential_for(connector))
        else:
            config = module.build_exec_client_config_live(spec, _credential_for(connector))
        assert config is not None


def test_real_venue_builders_refuse_unapproved_live_deployments() -> None:
    from custos.engines.nautilus.host import _venue_module_for

    for connector in ("sodex", "sodex_perpetual", "okx", "okx_perpetual"):
        spec = _spec_for(connector)
        del spec["promotion_id"]
        with pytest.raises(RuntimeError, match="live_owner_evidence_missing"):
            _venue_module_for(connector).build_exec_client_config_live(
                spec, _credential_for(connector)
            )


def test_binance_remains_available_in_the_live_allow_list() -> None:
    from custos.engines.nautilus.host import _VENUES_BY_MODE

    assert frozenset(_BINANCE_CONNECTORS) <= _VENUES_BY_MODE["live"]


def _spec_for(connector: str) -> dict:
    spec = _approved_spec(connector)
    if connector.startswith("sodex"):
        spec["pairs"] = ["vBTC_vUSDC" if connector == "sodex" else "BTC-USD"]
        spec["nautilus_config"] = {
            "venue": {
                "wallet_address": "0x" + "a" * 40,
                "sodex_account_id": 4242,
                "settlement_currency": "VUSDC",
            }
        }
    if not connector.endswith("perpetual"):
        spec["leverage"] = 1
    return spec


def _credential_for(connector: str) -> dict:
    credential = _credential()
    if connector.startswith("okx"):
        credential["api_passphrase"] = "test-passphrase"
    return credential


def _spec(connector: str = "binance_perpetual") -> dict:
    return {
        "connector": connector,
        "pairs": ["BTC-USDT", "ETH-USDT"],
        "leverage": 3,
    }


def _credential() -> dict:
    return {
        "api_key": "test-key",
        "api_secret": "test-secret",
        "permission_scope": "trade_no_withdraw",
    }


def _captured_kwargs(monkeypatch, config_name: str) -> dict:
    """Record what is handed to an NT config constructor.

    2.0's config objects do not read the credential back: there is no ``api_key``
    attribute and the repr redacts it (asserted separately). That is the behaviour
    red line 0.1 wants, and it also means the only place to observe what this module
    forwarded is the call itself.
    """
    captured: dict = {}
    original = getattr(venue_binance, config_name)

    def _record(**kwargs):
        captured.update(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(venue_binance, config_name, _record)
    return captured


def test_build_instrument_ids() -> None:
    ids = build_instrument_id_strings(_spec("binance_perpetual"))
    assert ids == ("BTCUSDT-PERP.BINANCE", "ETHUSDT-PERP.BINANCE")


def test_build_instrument_ids_spot() -> None:
    ids = build_instrument_id_strings(_spec("binance"))
    assert ids == ("BTCUSDT.BINANCE", "ETHUSDT.BINANCE")


def test_build_instrument_ids_singular_pair_fallback() -> None:
    ids = build_instrument_id_strings({"connector": "binance_perpetual", "pair": "SOL-USDT"})
    assert ids == ("SOLUSDT-PERP.BINANCE",)


def test_the_sandbox_leverage_is_the_declared_one() -> None:
    assert build_sandbox_leverage(_spec("binance_perpetual")) == Decimal("3")


def test_build_data_client_config_perpetual(monkeypatch) -> None:
    spec = _spec("binance_perpetual")
    spec["trading_mode"] = "live"
    forwarded = _captured_kwargs(monkeypatch, "BinanceDataClientConfig")
    cfg = build_data_client_config(spec, _credential())
    assert forwarded["api_key"] == "test-key"
    assert forwarded["api_secret"] == "test-secret"
    assert cfg.product_type == BinanceProductType.USD_M
    assert cfg.environment == BinanceEnvironment.LIVE
    assert cfg.instrument_provider.load_all is False
    assert "BTCUSDT-PERP.BINANCE" in cfg.instrument_provider.load_ids


def test_build_data_client_config_spot() -> None:
    spec = _spec("binance")
    spec["trading_mode"] = "live"
    cfg = build_data_client_config(spec, _credential())
    assert cfg.product_type == BinanceProductType.SPOT


def test_build_data_client_config_sandbox_uses_anonymous_public_feed(monkeypatch) -> None:
    spec = _spec("binance_perpetual")
    spec["trading_mode"] = "sandbox"
    forwarded = _captured_kwargs(monkeypatch, "BinanceDataClientConfig")

    build_data_client_config(spec, _credential())

    assert forwarded["api_key"] is None
    assert forwarded["api_secret"] is None


def test_sandbox_spot_reads_the_public_json_feed() -> None:
    # Nautilus 2.0 defaults spot market data to SBE, which needs Ed25519 credentials
    # even for public streams. Sandbox authenticates nothing, so it must ask for JSON
    # or its data client never connects and the engine never becomes ready.
    spec = _spec("binance")
    spec["trading_mode"] = "sandbox"

    cfg = build_data_client_config(spec, _credential())

    assert cfg.product_type == BinanceProductType.SPOT
    assert cfg.spot_market_data_mode == BinanceSpotMarketDataMode.Json


def test_testnet_spot_reads_the_json_feed_because_sbe_has_only_a_live_host() -> None:
    # The SBE client dials the production stream whatever the environment says, so a
    # testnet deployment on it would price Demo orders off the live book.
    spec = _spec("binance")
    spec["trading_mode"] = "testnet"

    cfg = build_data_client_config_for_mode(spec, _credential(), "testnet")

    assert cfg.environment == BinanceEnvironment.DEMO
    assert cfg.spot_market_data_mode == BinanceSpotMarketDataMode.Json


def test_live_spot_keeps_the_authenticated_default_feed() -> None:
    spec = _spec("binance")
    spec["trading_mode"] = "live"

    cfg = build_data_client_config_for_mode(spec, _credential(), "live")

    assert cfg.spot_market_data_mode == BinanceSpotMarketDataMode.Sbe


def test_build_exec_client_config_sandbox_futures() -> None:
    cfg = build_exec_client_config_sandbox(
        _spec("binance_perpetual"), _credential(), ["10_000 USDT"]
    )
    assert cfg.venue == Venue("BINANCE")
    assert cfg.account_id == binance_account_id()
    assert cfg.account_type == AccountType.MARGIN
    assert cfg.starting_balances == [Money.from_str("10_000 USDT")]
    # 2.0 replaced the per-instrument map with one account-wide default. The spec
    # carries a single leverage, so the old map said this same thing per instrument.
    assert cfg.default_leverage == Decimal("3")


def test_build_exec_client_config_sandbox_spot_is_cash() -> None:
    cfg = build_exec_client_config_sandbox(_spec("binance"), _credential(), ["10_000 USDT"])
    assert cfg.account_type == AccountType.CASH


def test_missing_api_key_raises() -> None:
    # Failure-mode contract: credential without api_key -> KeyError (fail-fast).
    bad_credential = {"api_secret": "s", "permission_scope": "trade_no_withdraw"}
    spec = _spec("binance_perpetual")
    spec["trading_mode"] = "live"
    with pytest.raises(KeyError):
        build_data_client_config(spec, bad_credential)


def test_unsupported_connector_notimpl() -> None:
    # Failure-mode contract: non-binance connector -> NotImplementedError (explicit).
    with pytest.raises(NotImplementedError, match="okx"):
        build_data_client_config(_spec("okx_perpetual"), _credential())


def test_testnet_env_pin() -> None:
    cfg = build_exec_client_config_testnet(_spec("binance_perpetual"), _credential())
    assert cfg.environment == BinanceEnvironment.DEMO
    assert cfg.product_type == BinanceProductType.USD_M
    assert cfg.account_id == binance_account_id()


def test_testnet_env_pin_spot() -> None:
    cfg = build_exec_client_config_testnet(_spec("binance"), _credential())
    assert cfg.environment == BinanceEnvironment.DEMO
    assert cfg.product_type == BinanceProductType.SPOT


def test_live_env_pin() -> None:
    cfg = build_exec_client_config_live(_approved_spec("binance_perpetual"), _credential())
    assert cfg.environment == BinanceEnvironment.LIVE
    assert cfg.product_type == BinanceProductType.USD_M


def test_live_missing_owner_evidence_rejected() -> None:
    with pytest.raises(RuntimeError, match="live_owner_evidence_missing"):
        build_exec_client_config_live(_spec("binance_perpetual"), _credential())


def test_live_missing_evidence_digest_rejected() -> None:
    spec = _spec("binance_perpetual")
    spec["promotion_id"] = "44444444-4444-4444-8444-444444444444"
    with pytest.raises(RuntimeError, match="live_owner_evidence_missing"):
        build_exec_client_config_live(spec, _credential())


def test_live_invalid_evidence_digest_rejected() -> None:
    spec = _spec("binance_perpetual")
    spec["promotion_id"] = "44444444-4444-4444-8444-444444444444"
    spec["promotion_evidence_digest"] = "short"
    with pytest.raises(RuntimeError, match="live_owner_evidence_missing"):
        require_live_owner_evidence(spec)


def test_data_environment_for_mode() -> None:
    # Sandbox drives local sim with real-time live prices; testnet must feed
    # Demo market data so instruments match the exec venue, which is Demo.
    assert data_environment_for_mode("sandbox") == BinanceEnvironment.LIVE
    assert data_environment_for_mode("testnet") == BinanceEnvironment.DEMO
    assert data_environment_for_mode("live") == BinanceEnvironment.LIVE


def test_data_environment_for_mode_unknown_maps_live() -> None:
    # An unknown mode maps to LIVE data here, but that is never reached for a real
    # deploy: NtTradingNodeHost._build_exec_plan rejects an unknown trading_mode at
    # dispatch (test_deploy_unknown_trading_mode_rejected), so this default only
    # guards the data-env lookup in isolation — asserted explicitly so the safe
    # default is intentional, not accidental.
    assert data_environment_for_mode("paper_trading") == BinanceEnvironment.LIVE


def test_build_data_client_config_testnet_env() -> None:
    spec = _spec("binance_perpetual")
    spec["trading_mode"] = "testnet"
    cfg = build_data_client_config(spec, _credential(), BinanceEnvironment.DEMO)
    assert cfg.environment == BinanceEnvironment.DEMO


def test_testnet_pins_the_declared_leverage() -> None:
    """The declared leverage has to reach the exchange, not just the simulator.

    Measured on testnet 2026-08-01: the spec said ``leverage: 3`` and the exchange
    reported initial margin 447.77 against a notional of 447.77 at mark -- a margin
    ratio of 1.0, so 1x. The map was being built and then only handed to the sandbox,
    leaving the account default in force everywhere it mattered.

    It matters beyond position size: the strategy's startup check estimates liquidation
    distance as 1/leverage to decide whether a fixed stop can trigger in time. That
    check reads the spec, and nothing was making the venue agree with it.
    """
    cfg = build_exec_client_config_testnet(_spec("binance_perpetual"), _credential())

    assert cfg.futures_leverages == {"BTCUSDT": 3, "ETHUSDT": 3}


def test_live_pins_the_declared_leverage() -> None:
    cfg = build_exec_client_config_live(_approved_spec("binance_perpetual"), _credential())

    assert cfg.futures_leverages == {"BTCUSDT": 3, "ETHUSDT": 3}


def test_the_pinned_leverage_is_keyed_the_way_binance_reads_it() -> None:
    """Each key is sent to the venue as the ``symbol`` of a set-leverage call.

    So it has to be the exchange's own symbol -- ``BTCUSDT`` -- not the instrument id,
    which carries a ``-PERP`` suffix the venue does not know. The 1.x adapter had a
    ``BinanceSymbol`` type that stripped it; 2.0 takes plain strings, so nothing would
    complain about an id-shaped key until the exchange rejected the call.
    """
    cfg = build_exec_client_config_testnet(_spec("binance_perpetual"), _credential())

    for symbol, value in cfg.futures_leverages.items():
        assert "-PERP" not in symbol, f"{symbol!r} is an instrument id, not a venue symbol"
        assert type(value) is int, f"{value!r} is {type(value).__name__}, not int"
    assert set(cfg.futures_leverages) == {"BTCUSDT", "ETHUSDT"}


def test_the_leverage_map_is_built_from_the_spec_alone() -> None:
    assert build_binance_futures_leverages(_spec("binance_perpetual")) == {
        "BTCUSDT": 3,
        "ETHUSDT": 3,
    }


def test_spot_declares_no_leverage() -> None:
    """There is no futures leverage to set on a spot account."""
    cfg = build_exec_client_config_testnet(_spec("binance"), _credential())

    assert cfg.futures_leverages is None


def test_margin_type_is_left_alone_until_the_spec_can_say() -> None:
    """Isolated and cross give different liquidation distances, and the spec cannot
    express which. Sending one anyway would be inventing the policy here rather than
    reading it, so the account setting stands and the gap stays visible."""
    cfg = build_exec_client_config_testnet(_spec("binance_perpetual"), _credential())

    assert cfg.futures_margin_types is None


@pytest.mark.parametrize("key_type", ["HMAC", "hmac", "ED25519"])
def test_a_supported_key_type_is_accepted(monkeypatch, key_type: str) -> None:
    """The declared key type now goes nowhere, so this module has to read it.

    1.x carried it into the client config. 2.0 dropped the field and reads the key
    material instead, which means a key type 2.0 cannot sign with would only surface
    at the exchange, in a message about the credential rather than about the type.
    """
    credential = dict(_credential(), key_type=key_type)
    forwarded = _captured_kwargs(monkeypatch, "BinanceExecutionClientConfig")

    build_exec_client_config_testnet(_spec("binance_perpetual"), credential)

    assert forwarded["api_key"] == "test-key"


def test_an_absent_key_type_means_hmac(monkeypatch) -> None:
    credential = {"api_key": "test-key", "api_secret": "test-secret"}
    forwarded = _captured_kwargs(monkeypatch, "BinanceExecutionClientConfig")

    build_exec_client_config_testnet(_spec("binance_perpetual"), credential)

    assert forwarded["api_key"] == "test-key"


def test_rsa_is_refused_here_rather_than_at_the_exchange() -> None:
    credential = dict(_credential(), key_type="RSA")

    with pytest.raises(RuntimeError, match="key type 'RSA' is not supported"):
        build_exec_client_config_testnet(_spec("binance_perpetual"), credential)


def test_the_data_client_refuses_it_too() -> None:
    """The exec client is not the only authenticated one; testnet and live data
    clients sign as well, so the same credential has to be refused on both paths."""
    spec = dict(_spec("binance_perpetual"), trading_mode="testnet")
    credential = dict(_credential(), key_type="RSA")

    with pytest.raises(RuntimeError, match="key type 'RSA' is not supported"):
        build_data_client_config(spec, credential, BinanceEnvironment.DEMO)


def test_the_config_objects_do_not_read_the_credential_back() -> None:
    """Red line 0.1, and stronger than it was in 1.x.

    The 2.0 config exposes no ``api_key`` attribute at all and its repr redacts the
    material, so a credential cannot reach a log through a config repr -- which is
    exactly the accident this red line is about. Asserted rather than assumed,
    because the whole authenticated path hands real keys to these constructors.
    """
    spec = dict(_spec("binance_perpetual"), trading_mode="testnet")
    credential = {"api_key": "key-material-abc", "api_secret": "secret-material-xyz"}

    exec_cfg = build_exec_client_config_testnet(spec, credential)
    data_cfg = build_data_client_config(spec, credential, BinanceEnvironment.DEMO)

    for cfg in (exec_cfg, data_cfg):
        assert not hasattr(cfg, "api_key")
        assert not hasattr(cfg, "api_secret")
        assert "key-material-abc" not in repr(cfg)
        assert "secret-material-xyz" not in repr(cfg)


def test_the_nt_free_venue_names_match_the_adapters_own_constants() -> None:
    """The table in ``venues`` duplicates constants the adapters define.

    It has to: admission and the sandbox fact host answer on a base install where
    NautilusTrader is absent, so they cannot read the adapter's own names. The
    duplication is therefore held here rather than by care.
    """
    from nautilus_trader.adapters.sodex import SODEX_PERPS, SODEX_SPOT

    from custos.engines.nautilus.venue_binance import BINANCE_VENUE
    from custos.engines.nautilus.venues import VENUE_BY_CONNECTOR

    assert VENUE_BY_CONNECTOR == {
        "binance": BINANCE_VENUE,
        "binance_perpetual": BINANCE_VENUE,
        "sodex": SODEX_SPOT,
        "sodex_perpetual": SODEX_PERPS,
        "okx": "OKX",
        "okx_perpetual": "OKX",
    }


def test_the_venue_modules_and_the_nt_free_table_answer_alike() -> None:
    """Two ways to ask the same question must not be two answers."""
    from custos.engines.nautilus.host import _venue_module_for
    from custos.engines.nautilus.venues import VENUE_BY_CONNECTOR

    for connector, venue in VENUE_BY_CONNECTOR.items():
        assert _venue_module_for(connector).venue_name({"connector": connector}) == venue


# How a venue says no to a cancel is the venue's to declare, like its order id cap:
# the safety path's back-off depends on telling "this order does not exist" from
# "this account is rate limited", and the two read differently on every venue.
_REFUSAL_KINDS = {"not_found", "rate_limited", "transport", "refused", "unknown"}


def test_every_venue_module_declares_its_refusal_kinds_and_request_budget() -> None:
    from custos.engines.nautilus.cancel_discipline import SafetyRequestBudget

    for connector, module in _venue_modules().items():
        kind = module.cancel_rejection_kind("anything at all")
        assert kind is None or kind in _REFUSAL_KINDS, connector
        budget = module.safety_request_budget()
        assert budget is None or isinstance(budget, SafetyRequestBudget), connector
        # Whether a holding below the smallest order counts as flat for safety
        # depends on what one minimum order is worth there, so it is the venue's too.
        assert module.dust_counts_as_flat() in {True, False}, connector


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        # Each verbatim from the SoDEX spot testnet probe run.
        ("order rejected: OrderNotFound", "not_found"),
        (
            'venue returned HTTP 429: {"code":-1,"error":"per-account order rate limit exceeded"}',
            "rate_limited",
        ),
        (
            "transport failed: HTTP transport error: client error (Connect): tls handshake "
            "eof for url (https://testnet-gw.sodex.dev/api/v1/spot/trade/orders/batch)",
            "transport",
        ),
        ("venue order id abc is not numeric", "unknown"),
    ],
)
def test_sodex_refusal_texts_are_classified_from_the_logged_originals(
    reason: str, kind: str
) -> None:
    from custos.engines.nautilus import venue_sodex

    assert venue_sodex.cancel_rejection_kind(reason) == kind


def test_the_sodex_request_budget_is_a_tenth_of_its_account_order_limit() -> None:
    from custos.engines.nautilus import venue_sodex

    budget = venue_sodex.safety_request_budget()
    assert budget.capacity == 10
    assert budget.refill_per_second == 1


@pytest.mark.parametrize("module_name", ["venue_binance", "venue_okx"])
def test_unmeasured_venues_declare_no_refusal_classification(module_name: str) -> None:
    from importlib import import_module

    module = import_module(f"custos.engines.nautilus.{module_name}")
    assert module.cancel_rejection_kind("order rejected: OrderNotFound") is None
    assert module.cancel_rejection_kind("venue returned HTTP 429: {}") is None
    assert module.safety_request_budget() is None


# ---- the account model the order gate acts on ------------------------------------------


def test_every_wired_connector_and_papertrade_have_an_account_model() -> None:
    from custos.engines.nautilus.venues import ACCOUNT_MODEL_BY_CONNECTOR, VENUE_BY_CONNECTOR

    assert set(ACCOUNT_MODEL_BY_CONNECTOR) == set(VENUE_BY_CONNECTOR) | {"papertrade"}
    assert ACCOUNT_MODEL_BY_CONNECTOR["papertrade"] == "margin"


def test_the_account_models_agree_with_each_venue_modules_own_wiring() -> None:
    from custos.engines.nautilus import venue_okx, venue_sodex
    from custos.engines.nautilus.venues import account_model_for_connector

    for connector, product in venue_binance._BINANCE_CONNECTORS.items():
        assert account_model_for_connector(connector) == ("spot" if product == "spot" else "margin")
    for connector, (_market, _venue, account_type) in venue_sodex._SODEX_CONNECTORS.items():
        assert account_model_for_connector(connector) == (
            "spot" if account_type == AccountType.CASH else "margin"
        )
    for connector in ("okx", "okx_perpetual"):
        kind = venue_okx._type(_spec_for(connector))
        assert account_model_for_connector(connector) == (
            "spot" if kind == venue_okx.OKXInstrumentType.SPOT else "margin"
        )


def test_the_sandbox_account_type_agrees_with_the_account_model() -> None:
    from custos.engines.nautilus.venues import VENUE_BY_CONNECTOR, account_model_for_connector

    for connector in VENUE_BY_CONNECTOR:
        module = _venue_modules()[connector]
        config = module.build_exec_client_config_sandbox(
            _spec_for(connector), _credential_for(connector), ["10_000 USDT"]
        )
        assert account_model_for_connector(connector) == (
            "spot" if config.account_type == AccountType.CASH else "margin"
        ), connector


@pytest.mark.parametrize("mode", ["testnet", "live"])
def test_the_real_binance_exec_config_names_no_account_type(mode: str) -> None:
    """The model is taken from the connector because the live configs do not carry one."""
    from custos.engines.nautilus.venues import order_gate_account_binding

    for connector, expected in (
        ("binance", ("spot", "BINANCE")),
        ("binance_perpetual", ("margin", None)),
    ):
        builder = (
            venue_binance.build_exec_client_config_testnet
            if mode == "testnet"
            else venue_binance.build_exec_client_config_live
        )
        config = builder(_spec_for(connector), _credential_for(connector))
        assert isinstance(config, venue_binance.BinanceExecutionClientConfig)
        assert getattr(config, "account_type", None) is None
        assert order_gate_account_binding(connector) == expected


def test_a_connector_is_matched_regardless_of_case_and_an_unknown_one_is_refused() -> None:
    from custos.engines.nautilus.venues import account_model_for_connector

    assert account_model_for_connector("BINANCE") == "spot"
    with pytest.raises(NotImplementedError):
        account_model_for_connector("kraken")
