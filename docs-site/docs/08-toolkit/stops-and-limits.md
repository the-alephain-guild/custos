---
title: "Stops, profits and risk limits"
sidebar_position: 3
---

What a strategy built on the toolkit's `NautilusTradingStrategy` does by itself about its stops, its take-profits and its risk limits. Everything here runs in a backtest too, unless a section says otherwise.

## Risk limits

`risk.global` sets three limits. A limit that is reached keeps new positions out. What is open is managed as before: stops, take-profits and exit signals go on.

| Limit | Default | It ends |
|---|---|---|
| `max_drawdown` | 10% below the highest equity | When somebody resets the peak |
| `max_daily_loss` | 5% | At the next `reset_time` |
| `consecutive_loss_pause` | 3 losses in a row | After `pause_duration` |

**The drawdown limit is final.** A recovery, a new day or a restart does not lift it. It is judged on every bar, also while no signal comes. `strategy.drawdown_stop` says since when, why and at what equity, and is `None` while there is no stop. A backtest stays out of the market from that point on too; read `drawdown_stop` after the run to see whether it happened.

**What outlives a restart.** On testnet and live, the peak, the day's result, the losses in a row, a pause and a drawdown stop are kept in `risk-state.json` in the deployment's own directory. A file that is damaged or cannot be written keeps new positions out. A backtest, and a run whose runner names no directory, keeps nothing; `strategy.risk_state_kept` says which it is.

**Ending a drawdown stop** is a person's decision. `reset_drawdown_peak(operator=..., reason=...)` takes the present equity for the new peak, which allows the whole `max_drawdown` once more. Nothing in the toolkit calls it.

With `capital_mode: fixed_capital` the drawdown is measured from `initial_capital`, not from a peak. Such a stop cannot be reset: `reset_drawdown_peak` refuses with `fixed_capital_unsupported`.

## Selling on a spot account

A stop that rests on a spot exchange sets its coins aside, and nothing else can sell them. So an exit, a partial exit, a close before a reversal, the runner's containment and `emergency_close()` go in steps:

1. The stops of the position are cancelled. Nothing is sold until the exchange has confirmed that.
2. Once the account shows the coins as free, they are sold at the market.
3. What was not sold gets its stop back at the price it had, without waiting for a bar. If the market has gone through that price meanwhile, it is sold instead.

If a cancel is refused, nothing is sold and the other stops are put back.

**The position is without a stop at the exchange for that time.** It is one order's way to the exchange when the sale fills or is refused at once, and five seconds more when nobody answers for the sale. Each of the waits for the balance and for an answer ends after five seconds. These figures come from the simulated exchange and from the code; we have not measured them on a real one.

## Stops at the exchange

In `exchange`, `hybrid` and `native_trailing` the toolkit keeps a stop at the exchange for the whole position.

**A stop that is missing** was refused, was cancelled from outside, or was never answered. It is placed again at once, then 2, 10 and 30 seconds after it went missing, and every minute from then on. Until it is there the strategy opens nothing new on any instrument. Exits go on, and a reversal may still close the position that lacks its stop. The hold ends by itself.

**Its price.** In `exchange` mode it goes where another stop of the position still rests, or else where the last one was, so a stop moved to break-even stays there. A price is computed anew only where neither is known, and is held to `max_loss_pct`. An ATR stop without an ATR, as while indicators warm up, goes to the `max_loss_pct` bound.

**A price the market has passed.** When the exchange refuses a stop because it would fire at once, what no other stop covers is closed at the market, reduce-only, as the stop would have done. `risk.trade.stop_loss.close_if_passed: false` turns that off; the strategy then only holds new entries and keeps trying. A stop at the `max_loss_pct` bound closes nothing where nobody wrote `max_loss_pct` into the configuration.

**A stop that stays missing.** `risk.trade.unprotected_close_after` closes the position after that many seconds without its stop. It is 0, never, or at least 60. The default is 0. Time in which the runner let no stop through does not count.

`strategy.unprotected_positions()` lists what no stop covers, since when, how often it was tried and why.

## Take-profits at the exchange

In `exchange` mode the take-profit is looked at on every bar and once at a start. One that was refused or cancelled is placed again at the price it had, once a minute, until it was refused five times in a row. One of this deployment that rested over a restart is taken up. A scaled take-profit is taken up and not placed again. On a spot account none is placed again, because the stop holds the coins.

## Taking profit on ticks

In `tick` and `hybrid` mode the strategy watches the price itself and closes at the market. `risk.trade.take_profit.method` decides where:

| Method | The position is closed |
|---|---|
| `none` | Never for a profit |
| `fixed` | At `fixed.value` above the entry |
| `atr` | At `atr.multiplier` times the ATR of the entry |
| `scaled`, `trailing` | As their own settings say |
| Not set, and no `atr.multiplier` either | At 4%. The start logs `fixed(4.0%, risk.trade.take_profit.method is not set)` |

A method that does not exist refuses the start. Without an ATR, as for a position found at a start while the indicator warms up, an ATR take-profit waits until there is one. For a short the prices are below the entry.

## A spot account after a restart

A spot exchange reports balances, not positions. After a restart the engine has no position for coins the account already holds, and two things follow.

**A stop an earlier run left stays** as long as the account holds enough of the coin for an order to sell. The log names it once, `earlier_spot_stop_kept`. Exits, `emergency_close()` and the end of a run leave it as well. Exits and `emergency_close()` sell the position the engine shows, and no more. When the runner is set to close positions as it stops a strategy, it decides about such an account itself: it may sell nothing, leave every stop and ask for a person. `emergency_close()` logs `emergency_close_leaves_coins` with what is left; sell by hand what belongs to the strategy. `strategy.earlier_spot_stops()` lists those stops.

**While such a stop rests, the strategy does not buy that coin.** The engine would take the sale of the old coins for a sale of the new ones, and as many would be left without a stop. An entry signal is ignored and logged as `earlier_spot_stop_holds_entry`, and an entry order from before the restart is cancelled. Exits, stops and other instruments go on. To enter again, cancel the stop at the exchange, then sell or keep its coins by hand. The hold ends by itself.

**The engine may show a short that is not there.** It books the sale of coins it had no position for as one that opens a short. A spot account has none, and nothing is owed. The strategy then:

- buys nothing on that instrument, and places no stop and no take-profit for that short,
- keeps the sell stops that rest, and cancels its own resting buys,
- opens nothing on that instrument and logs `false_spot_short`, at once and every hour.

`strategy.false_spot_shorts()` lists them. To end it: stop the strategy, look at the account, sell or keep by hand what is left, and start the strategy again.

A strategy built on `NautilusStrategyCore` alone may count by the account's balance, where buying after a sale is ordinary work. For it only the closes are held: `close_position`, `close_all_positions`, `close_all_positions_with_fallback` and `emergency_close` do not buy.

## What keeps an entry back

- **The runner.** A runner may hand over a question with `declare_entry_admission(ask)`, where `ask()` returns the reasons why an order that adds exposure would be refused now, or an empty tuple. It is asked before an entry, before a reversal closes the open position, again before the entry that follows, and before a break-even move on a spot account. With a reason, the open position and its stop stay as they are. No answer counts as a refusal. Without the question, as in a backtest, entries go ahead. A strategy that sends its own entries can ask `entry_refusals()`.
- **More than one position on an instrument.** The toolkit follows one, as a one-way account has. With a second one, no entry goes out for that instrument, and `several_positions` is logged at once and every hour. The others have no stop from the toolkit: close all but one by hand, and set the account to one-way mode.
- **Reversals switched off.** With `trading.allow_reversal: false` an entry signal for the other side is ignored while a position is open. The default is `true`.
