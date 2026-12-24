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
