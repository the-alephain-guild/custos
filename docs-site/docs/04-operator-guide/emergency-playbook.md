---
title: "Emergency recovery"
sidebar_position: 5
---

First identify the delivery lane, affected instance and venue exposure. Preserve local state before restarting or replacing the runner.

## Connection loss

Local exposure/drawdown checks continue independently of the message transport. A signed runner retains pending facts in its outbox and resumes publication when transport recovers. Offline status is best effort; use local logs when it cannot publish.

A connection failure alone does not request a close. Check engine connectivity and valuation separately from broker availability.

## Inspect

```bash
uv run arx-runner health --json
du -h "$HOME/.arx/state/runner-fact-outbox.db"
```

Use customized paths where applicable. For offline work inspect `offline.db` and the latest `arx.<tenant>.deployment_status.<runner-label>.<spec-id>` instead of expecting signed-fact metrics.

For the signed lane, investigate SQLite errors, overdue in-progress commands, quarantines and invalid transport authority immediately. Suggested initial warning thresholds are 30 seconds for desired/applied drift or pending-fact age, escalating at 120 seconds; less than 2 GiB free disk; and less than 900 seconds to policy/transport expiry. Tune operational thresholds to your workload. An expired authority remains a runtime rejection regardless of alert settings.

## Before a start on testnet or live

On testnet and live, a strategy that prices its own stops (`sl_tp_mode: strategy`) is deployed only on an exchange and account mode where it was measured that the exchange accepts a reduce-only close while stops rest. Today that is `binance_perpetual` in one-way mode, on testnet. Anywhere else the deployment is refused with `strategy_venue_capability_not_registered` before anything is sent, and the orders at the exchange stay as they are.

The other three stop modes that rest stops at the exchange (`exchange`, `hybrid` and `native_trailing`) start as before. Where nothing was measured, the log has `venue_close_with_stops_unmeasured`. There, if the exchange refuses a close for a logical reason, the strategy cancels every order of that instrument and then places the stops again. Watch for it.

If one of these three modes fails to start, it cancels the orders of its instruments, stops included. After a restart with a position open that failed, check the stops at the exchange.

## Stop execution

On the signed lane, request a stopped desired state in ARX and wait for the corresponding lifecycle observation. On the offline lane, publish the same spec id with a higher generation and `lifecycle_state: stopped`, then inspect observed status.

Engine stop follows the supplied shutdown policy. With the default `preserve` policy, positions remain open; do not assume a stopped process has flattened them. When flattening is requested, verify the venue's actual fills and remaining positions. A cancel request also requires confirmation before treating the order as canceled.

If the normal stop path is unavailable, process termination removes local supervision. Use it only with an explicit plan for outstanding venue orders and positions; the runner cannot guarantee containment after it exits.

Before you stop an instance on the signed lane that holds a position, or has an entry order open, read the next section.

### When a stop fails

This holds for every stop mode. After a stop command has arrived, the runner still cancels the instance's orders and closes or keeps the position as the shutdown policy says; it only opens nothing new. On a futures account it sends nothing but cancels and reduce-only orders until the stop is done.

| Situation when the stop arrives | What happens |
|---|---|
| Policy `preserve`, an entry order open | The entry is cancelled and the stops stay. If the entry fills before it is cancelled, the strategy places a stop for what it opened, and the stop passes once that stop rests |
| Policy `preserve`, the position not fully covered by stops, in a stop mode that rests stops at the exchange | While the stop waits, the strategy keeps placing the missing stops and the runner, where needed, cancels take-profits to leave room for them. If they are not in place within the confirmation time, the stop fails with `position_unprotected`; send it again. If it keeps failing, look at the exchange for why the stops are not accepted. A holding too small for any order to sell gets no stop and is not waited for, where the runner, at its own current price, finds it too small as well; the log line names the instruments. With `sl_tp_mode: tick` this is not checked |
| Policy `flatten`, a position open | Orders and stops are cancelled and the position is closed; the stop passes once it is flat. If the exchange refuses the close, the stop fails and, in a stop mode that rests stops at the exchange, the strategy places them again at once |
| Policy `flatten`, the exchange refused a reduce-only close of this position before | On a futures account the stops are not cancelled and the stop fails with `flatten_not_admitted`, the log line naming `superseded_plain_order`. Close the position at the exchange, then stop again |
| The instance was never released before the stop arrived | It can only cancel. `flatten` is carried out as `preserve` and the stops stay. The position may not be fully covered: the log then has `nt_shutdown_preserve_unprotected`. Check at the exchange |
| The runner's host has no platform process registration (`/etc/custos/platform-authority.toml`) | Once the stop has arrived not even a cancel goes out. With a position that stops do not fully cover, the stop does not pass. Place stops at the exchange or close the position first |

The policy in the table is the shutdown policy of the deployment. Proceed like this:

1. Send the stop and look at its outcome.
2. If it failed, find the reason in the tables below and do what they say.
3. The runner tries the command again after 10, 30, 60 and 120 seconds. It passes once nothing stands in its way. After the fifth attempt the command is refused, and the runner goes on trying to stop the node every five minutes. Send the stop again once the exchange is in order, so that it is recorded as applied.
4. Whatever the outcome says, look at the exchange once more: is the position as you want it, and does a stop cover it?

A node whose stop failed goes on running, but its strategy takes no decision any more. It decides again only after a new command has deployed the instance.

The reason is in the log. `engine_stop_incomplete` has `reason_code`; the lines named here come before it:

| Reason or line | Meaning | Does a stop protect the position? | What to do |
|---|---|---|---|
| `flatten_not_admitted`, with `nt_shutdown_flatten_not_admitted` | The runner may not send this close now. The line's own `reason_code` says why: `superseded_plain_order` means that on a futures account this close could only go out as a plain order; `execution_control_unavailable` that the runner cannot read, or no longer holds, the execution control of this instance (for example because the account is taken by a newer run, or the command does not match the instance's deployment spec); `awaiting_opening_release` that the instance has not been released yet; `opening_gate_revoked` and `opening_gate_unavailable` that the permission was withdrawn or cannot be read | See `position_protected`. `true`: stops for all of it rested at that moment. `false`: they did not, and none can be placed now | With `false`, go to the exchange at once: close, or place a stop by hand. With `true`, close the position at the exchange, then stop again |
| `position_unprotected`, with `nt_shutdown_preserve_unprotected` | A `preserve` stop found the position not fully covered by stops within the confirmation time. `unprotected_instrument_count` says how many instruments; `node_ended` whether the node ended while it waited | `false` for those instruments. While the node runs the strategy goes on placing the missing stops | Look at the exchange for why the stops are not accepted, and place one by hand if needed. Then send the stop again. With `node_ended` true see below |
| `nt_shutdown_preserve_unprotected` with `can_place_protection` false, and the stop passed | The instance could send no order at all, so the stop did not wait for stops. `reason_code` says why | Not fully | Place the missing stops at the exchange by hand |
| `nt_shutdown_preserve_protection_unchecked` (warning) | The stop kept a position without full cover, in a stop mode that does not rest stops at the exchange (`tick`, or a strategy outside the toolkit) | No | Check at the exchange whether that is what you want |
| `flatten_unfinished`, with `nt_shutdown_flatten_cut_short` | The node ended while it was closing the position. Nothing runs that could finish | Assume that it does not. The stops may have been cancelled for the close | Go to the exchange at once: close, or place a stop by hand. Then see below |
| `nt_shutdown_flatten_unconfirmed` | The close was not finished within the confirmation time, for example because the exchange refused it. The node runs on | In every stop mode that rests stops at the exchange the strategy places the cancelled stops again at once, and keeps placing what is missing | Go to the exchange at once, and stop the instance again afterwards |
| `nt_shutdown_preserve_unconfirmed` | An order that could add risk was not cancelled within the confirmation time: the exchange did not answer the cancel. `residual_orders` counts what is left | Stops that rested stay. If the entry fills, what it opens has none until the strategy places one | Cancel the entry at the exchange |
| `nt_shutdown_flatten_left_as_preserve` | The instance had not become ready, or was never released before a newer command replaced it, and no close could go out. The stop was carried out as `preserve` | Stops that rested stay | Check the position and close it by hand if needed |
| `nt_shutdown_policy_not_carried_out` | The node had not finished starting. The stop passed, and nothing was closed or cancelled | Unknown. The runner had not read the account yet | Check position and orders at the exchange |
| `stop_timeout`, `node_still_reaping` | The node did not end in time | Unknown | See [when a stop is stuck](/operator-guide/troubleshooting#when-a-stop-is-stuck) |

While a stop is under way, the runner refuses some of the strategy's orders. The refusal names its reason:

| Reason | Meaning |
|---|---|
| `opening_gate_superseded` | The instance was never released before the newer command arrived. Only cancels go out |
| `superseded_plain_order` | On a futures account only reduce-only orders go out after the newer command, and this one was a plain order, or an amendment of one |
| `superseded_risk_increasing` | The order could add risk, or on a spot account would close more than is left of the position once the other closes are counted |
| `order_modification_pending` | The order already has an amendment the exchange has not answered. Cancel it instead, or wait |

After `flatten_unfinished`, or after `position_unprotected` where the node ended before a stop was confirmed (while the stop waited, or later, before the stop was sent again; a moment in between with the stops in place does not count, as an entry may still have filled), every further stop, pause or archive of the instance fails with the same reason. Run the instance again to end that: its start looks at the position, and in a stop mode that rests stops at the exchange it places the stops that are missing, once the instance has been released. Then stop it, with the steps above.

Do not restart the runner to end it. The runner keeps this only in memory, so after a restart the stop passes whether or not the position is closed or covered. That a stop was applied after a restart does not mean that the position was closed.

On the offline lane a deployment cannot ask for `flatten`; its stops preserve the position. Should its status show `position_unprotected`, or nevertheless `flatten_unfinished`, the runner reports the stop as unhealthy and tries it again every five seconds, without an end, and a shutdown of the lane ends with the same outcome and a failing exit code. Place the stops or close the position at the exchange, then run the deployment again or restart the runner.

## Offline breaker trip

A trip latches the guard, attempts flattening and stops the deployment. Further generations are refused while the latch remains. Inspect the failure reason, close results, outstanding orders and any residual exposure.

The latch is process-local. Restart clears that memory and retained desired state can restart a strategy. Fix the cause and set an appropriate desired state before restarting; do not restart merely to make health pass.

## Recover durable state

Preserve the database together with its `-wal` and `-shm` files, identity metadata, encrypted vaults, age key and trust configuration. A consistent backup must account for SQLite writes; avoid copying a changing database as if it were a static file.

Do not delete an outbox or applied-state database to clear an error. Restore through an operator-reviewed recovery procedure, restart, then verify daemon health, subscription, applied generation and venue state separately.
