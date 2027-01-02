"""Check the same native simulated account across a strategy replacement."""

from contextvars import ContextVar
from decimal import Decimal

from nautilus_trader.model import Currency, Venue
from nautilus_trader.trading import Controller, ImportableControllerConfig

_active: ContextVar[Controller] = ContextVar("replacement_controller")


class ReplacementController(Controller):
    def on_start(self):
        _active.set(self)


def controller_config():
    return ImportableControllerConfig(
        controller_path=f"{__name__}:ReplacementController",
        config_path="nautilus_trader.common:DataActorConfig",
        config={"actor_id": "Replacement-001"},
    )


def wallet(engine):
    account = engine.cache.account_for_venue(Venue("BINANCE"))
    return account.balance_total(Currency.from_str("USDT")).as_decimal()


def assert_flat(engine, strategy):
    (ctx,) = strategy._contexts.values()
    assert ctx.position_tracker.entry_count == 0
    assert not ctx.order_tracker.exchange_sl_order_ids and not ctx.order_tracker.sl_order_ids
    assert not engine.cache.positions_open() and not engine.cache.orders_open()
    assert len(engine.cache.orders()) == 2
    assert wallet(engine) == Decimal("9979.94518784")


def check_stopped_fill(engine, original, held):
    """Run actual takeover arithmetic against a fixture record and simulated venue."""
    from custos.engines.nautilus import binance_takeover as takeover

    stop = engine.cache.order(original[0])
    assert stop.venue_order_id == original[1] and str(stop.status) == "FILLED"
    assert stop.avg_px == 58900.0 and stop.last_trade_id is not None
    assert not engine.cache.positions_open() and not engine.cache.orders_open()
    symbol = "BTCUSDT"
    order_id = str(original[1])
    record = takeover.DeploymentRecord(
        (symbol,),
        "USDT",
        3,
        (takeover.RecordedLot(symbol, "buy", held[1]),),
        (takeover.RecordedOrder(order_id, symbol, "sell"),),
    )
    venue = takeover.VenueAccount(
        (("USDT", wallet(engine)),),
        (),
        (),
        (takeover.SymbolSettings(symbol, "ISOLATED", 3),),
        False,
        False,
    )
    filled = stop.filled_qty.as_decimal()
    trade = takeover.VenueTrade(str(stop.last_trade_id), "sell", filled)

    def compare(trades):
        return takeover.decide_takeover(
            record,
            venue,
            {order_id: takeover.OrderOutcome("over", filled, trades)},
            venue,
            is_recorded=lambda _order, _trade: False,
        )

    incomplete = compare(())
    assert not incomplete.accepted and incomplete.code == "backfill_incomplete"
    complete = compare((trade,))
    assert complete.accepted and len(complete.missed) == 1
    assert complete.missed[0].trade == trade and held[1] + trade.signed == 0
    print(
        "Stop filled while offline, missing trade blocked takeover, one fill reconciled", flush=True
    )


def account_state(engine):
    """Compare stable order facts, excluding generated client and venue IDs."""
    cache = engine.cache
    balance = wallet(engine)
    (position,) = cache.positions_open()
    orders = sorted(
        (
            o.ts_init,
            str(o.side),
            str(o.order_type),
            str(o.status),
            o.is_reduce_only,
            str(o.quantity),
            str(o.filled_qty),
            str(o.avg_px),
            str(getattr(o, "trigger_price", None)),
            o.ts_last,
        )
        for o in cache.orders()
    )
    return (
        balance,
        Decimal(str(position.signed_qty)),
        position.avg_px_open,
        str(position.realized_pnl),
        orders,
    )


def protection(engine, side, trigger):
    (order,) = engine.cache.orders_open()
    assert str(order.order_type) == "STOP_MARKET" and order.is_reduce_only
    assert str(order.side) == side and str(order.trigger_price) == trigger
    assert str(order.quantity) == "0.016" and str(order.status) == "ACCEPTED"
    assert order.venue_order_id is not None
    return order.client_order_id, order.venue_order_id


def replace_strategy(engine, strategy, create, first_quote, *, gap):
    saved = strategy.on_save()
    assert saved and all(isinstance(v, bytes) for v in saved.values())
    held = account_state(engine)
    assert held[:3] == (Decimal("9999.82681984"), Decimal("0.016"), 60132.0)
    assert len(held[-1]) == 2
    original = protection(engine, "SELL", "58929.3")
    strategy.prepare_shutdown("preserve")
    ctrl = _active.get()
    ctrl.stop_strategy(strategy.strategy_id)
    assert not strategy.is_running()
    ctrl.remove_strategy(strategy.strategy_id)
    assert protection(engine, "SELL", "58929.3") == original
    engine.clear_data()
    new = create()
    new.declare_run_environment("backtest", use_reduce_only=True)
    engine.add_strategy(new)
    assert new is not strategy and new.strategy_id == strategy.strategy_id
    new.on_load(saved)
    # A registered clock starts at zero. Let one actual quote advance it
    # before snapshot warmup requests history. Never replay the quote twice.
    engine.add_data([first_quote])
    engine.run(streaming=True)
    engine.clear_data()
    assert not new.is_running() and new.clock.timestamp_ns() == first_quote.ts_init
    if gap:
        check_stopped_fill(engine, original, held)
    ctrl.start_strategy(new.strategy_id)
    assert new.is_running()
    if gap:
        assert_flat(engine, new)
        return new
    (ctx,) = new._contexts.values()
    assert ctx.position_tracker.entry_count == 1
    assert list(ctx.order_tracker.exchange_sl_order_ids) == [original[0]]
    assert account_state(engine) == held
    assert protection(engine, "SELL", "58929.3") == original
    print("Replacement preserved long position and original venue stop", flush=True)
    return new


def final_account(engine):
    state = account_state(engine)
    assert state[:3] == (Decimal("10010.83639872"), Decimal("-0.016"), 60832.0)
    protection(engine, "BUY", "62048.7")
    assert [o[1:5] for o in state[-1]] == [
        ("BUY", "MARKET", "FILLED", False),
        ("SELL", "STOP_MARKET", "CANCELED", True),
        ("SELL", "MARKET", "FILLED", True),
        ("BUY", "STOP_MARKET", "ACCEPTED", True),
        ("SELL", "MARKET", "FILLED", False),
    ]
    return state
