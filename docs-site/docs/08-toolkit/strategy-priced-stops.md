---
title: "Strategy-priced stops"
sidebar_position: 4
---

With `risk.trade.sl_tp_mode: strategy`, your strategy computes the price of its stops and the toolkit rests them at the exchange. Use it when the stop comes from your own rules. If a fixed, ATR or trailing stop from the configuration is enough, use one of the other modes.

The mode places stops only. It has no take profit, no trailing stop, no break-even move and no exit on ticks. Profit exits are your strategy's own exit signals.

**A stop can be moved on testnet, but not yet on live.** A stop that rests can only be moved where the toolkit knows that this is safe. Today that is `binance_perpetual` in one-way mode, in a backtest and on testnet. The testnet entry was measured on Binance's USD-M futures demo exchange, which takes the same API key as the testnet and shows the same account. On live and in the sandbox a request to move a resting stop is refused and the stop stays where it was first placed, because nothing has been measured on the production exchange yet. Read the answer of `protect()` in your code, and do not expect live results to match a backtest or a testnet run in which stops were moved.

**On testnet and live the mode runs only where a close with stops resting was measured.** When a runner stops your strategy, it closes the position with a reduce-only order while your stops still rest at the exchange, so the exchange has to accept that. Today it is measured for `binance_perpetual` in one-way mode on testnet. Elsewhere, live included, `declare_run_environment` raises `VenueCapabilityNotRegistered` and the runner refuses the deployment before the strategy starts. Backtests and the sandbox are not affected.

## Configure

```yaml
trading:
  connector: binance_perpetual
risk:
  trade:
    sl_tp_mode: strategy
    max_loss_pct: 0.05
```

| Setting | Effect in this mode |
|---|---|
| `trading.connector` | Must be a perpetual connector that can hold a stop order. Spot connectors, `sodex_perpetual` and `papertrade` are refused |
| `risk.trade.max_loss_pct` | The furthest a stop may be from the average entry: a ratio above 0 and at most 1 |
| `risk.trade.stop_loss.trailing.enabled` and `risk.trade.stop_loss.break_even.enabled` | Must be `false`, which is the default. `true` is refused |
| `risk.tick_monitoring.enabled` | Has no effect here. You can leave the default |
| `risk.trade.take_profit` | Not used |
| `position.size_type: fixed_risk` | Still sizes the entry from `risk.trade.stop_loss`, not from the price you give the stop |

An entry on the other side of an open position is refused in this mode. Exit first, then enter.

## Give the stops a price

When an entry fills, the toolkit asks your strategy for the first stop price. After that you move the stop with `protect()`.

```python
class MyStrategy(NautilusTradingStrategy):
    def protective_stop_price(self, ctx, slot, average_entry):
        # Called when the first entry of a slot fills. None uses the max_loss_pct limit.
        if slot == "position":
            return self.main_stop
        return self.add_on_stop

    def on_post_bar(self, ctx, bar):
        if not self.cache.positions_open(instrument_id=ctx.instrument_id):
            return
        decision = self.protect(ctx, self.main_stop)
        if decision.action.value == "refused":
            self.log.warning(f"stop not moved: {decision.reason}")
```

`protect()` returns what it did:

| `action` | Meaning |
|---|---|
| `place` | No stop was resting, and one was placed |
| `replace` | A new stop was sent. It takes over once the exchange accepts it |
| `queued` | Another move is under way. The latest waiting request runs after it |
| `unchanged` | The stop already rests at that price |
| `refused` | Nothing changed; `reason` says why |

## Position stop and part stops

Every position has one stop called `position` that covers all of it. When the position grows, the added quantity gets one more stop at the same price.

You can add tighter stops for parts of the position. Give the entry signal a name in its metadata, for example `metadata={"protective_slot": "addon"}`. The name is 1 to 8 lowercase letters or digits. The part covers exactly what the entries with that name filled, and has its own price: `self.protect(ctx, price, slot="addon")`.

A part is protected twice. If its own stop is missing, the position stop still covers it at its looser price. All stops only reduce the position.

When your strategy exits part of a position, the quantity comes off the position stop's share first. A part becomes smaller only when the parts together would cover more than is left. The stop that rests keeps its size. It is a reduce-only order, but it has not been shown for every exchange that such a stop closes only what is left; the strategy logs a warning where it is larger than the position.

## Price rules

- **There is a limit.** A stop is never placed further away than the average entry times `1 - max_loss_pct` for a long, or `1 + max_loss_pct` for a short. A looser price is placed at the limit instead, and the decision has `held_to_bound` set. Each part is measured from the average of its own entries.
- **Tightening is always allowed, loosening is not.** To loosen a stop, pass `loosen_reason`. The reason is logged, and the limit still holds.
- **An add can move the limit.** If the limit is then tighter than the resting stop, the added quantity is covered at the limit.
- **A price the market has passed exits at once.** Such a stop cannot rest. The quantity it was to cover is sold, or bought back, at the market. The toolkit compares with the last fill or the last bar close, so choose a price that leaves room.

If the exchange refuses a stop, the toolkit tries again on a later bar, at least 30 seconds after. After three refusals in a row your strategy takes no decision until you look at it.

## After a restart

On testnet and live, the runner keeps a small file of your positions and stops for each deployment instance. When the strategy starts again, the toolkit compares it with what the exchange reports:

- **Everything matches:** the strategy goes on with the same stops, prices and averages.
- **The position is gone:** if the runner knows that the exchange was really read, the leftover stops are cancelled and the instrument is free again. Today this holds for `binance_perpetual`.
- **Anything differs:** the instrument is **quarantined**. Its stops stay, a part of the position without a stop gets one, and your strategy takes no decision, on this or any other instrument, until the position is closed.

On the offline testnet lane there is no such file. There every position or stop that a start finds is quarantined.

A difference does not have to be a fault. If a part stop fills while the runner is down, the toolkit cannot see why the order is gone, and quarantines. Whoever operates the runner has to close the position; see [strategy-priced stops in operation](/operator-guide/strategy-priced-stops).

Two consequences for your code:

- What `on_strategy_start` asks of the exchange is refused, because the comparison comes after it. Place orders from the first bar on.
- Use `protect()` and named parts for every stop. A reduce-only order you place yourself with `submit_order` is not known to the toolkit, and keeps a quarantine from ending until somebody cancels it at the exchange.

It has not been verified on a real Binance account that a conditional stop keeps its order id over a restart. If it does not, the position is quarantined after the restart.

## Methods you may override

Put your logic into `on_strategy_start`, `on_strategy_stop` and the hooks above. If you override one of these, call the base method as well:

| Method | What is lost otherwise |
|---|---|
| `on_dispose` | The instance's directory stays locked, and the instance cannot start again until the runner is restarted |
| `on_start`, `on_stop` | Stops are not checked after a restart, or not kept at a stop |
| `prepare_shutdown`, `shutdown_incomplete` | The strategy does not know that the runner is stopping it, or that a close was given up |
| `on_order_*`, `on_position_*` | The toolkit loses track of its stops |
| `submit_order`, `submit_order_list`, `modify_order`, `modify_orders`, all `cancel_*` | The checks of a quarantine and of the start are skipped. Return what the base method returns: `False` means that nothing was sent |

`on_reset` does not need the base method.

An exception raised after you changed a stop in the same event quarantines the instrument. Compute first, then call `protect()`.

## Backtests

A strategy cannot tell that it runs in a backtest. Whoever starts the backtest has to say so before the start, and has to say whether the simulated exchange enforces reduce-only orders:

```python
strategy.declare_run_environment("backtest", use_reduce_only=True)
```

Pass the same value to the simulated exchange. Without this call no stop is ever moved, and the results are those of stops that stay where they were first placed.

| | Backtest | Sandbox | Testnet | Live |
|---|---|---|---|---|
| The mode runs | Yes | Yes | `binance_perpetual`, one-way mode | Not yet |
| Move a resting stop | `binance_perpetual`, one-way mode, reduce-only enforced | Refused | `binance_perpetual`, one-way mode, when the file of stops is kept | Refused |
| File of stops over a restart | None | None | Kept on the signed lane, if the runner has a state root | Kept on the signed lane, if the runner has a state root |
| Environment declared by | You, or your backtest tool | The runner | The runner | The runner |

The simulated exchange resizes resting reduce-only orders after a fill. A part's stop may then close more than its part in a backtest; the strategy logs a warning when that happens.
