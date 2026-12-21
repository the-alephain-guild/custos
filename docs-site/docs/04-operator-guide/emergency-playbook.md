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

## Stop execution

On the signed lane, request a stopped desired state in ARX and wait for the corresponding lifecycle observation. On the offline lane, publish the same spec id with a higher generation and `lifecycle_state: stopped`, then inspect observed status.

Engine stop follows the supplied shutdown policy. With the default `preserve` policy, positions remain open; do not assume a stopped process has flattened them. When flattening is requested, verify the venue's actual fills and remaining positions. A cancel request also requires confirmation before treating the order as canceled.

If the normal stop path is unavailable, process termination removes local supervision. Use it only with an explicit plan for outstanding venue orders and positions; the runner cannot guarantee containment after it exits.

Before you stop an instance on the signed lane that holds a position, or has an entry order open, read the next section: the stop command currently cannot close that position for you.

### When a stop fails

This holds for every stop mode. A stop command is itself a newer signed command, and the runner lets a running node send and cancel orders only while no newer command is there. So once the stop has arrived, the node can neither close a position nor cancel an order:

| Situation when the stop arrives | What happens |
|---|---|
| Policy `preserve`, nothing open but reduce-only stops | The stop passes. The position and its stops stay at the exchange |
| Policy `flatten`, no position and no order | The stop passes |
| Policy `flatten`, a position open | The stop fails at once with `flatten_not_admitted`. The position stays open, and stops that rested stay |
| An entry order open, either policy | The stop fails when its confirmation time has run out. The entry can still fill, and no stop can be placed for what it opens |

Proceed like this:

1. At the exchange, cancel the instance's entry orders. Do this before you send the stop: an entry that fills afterwards opens a position that gets no stop.
2. Send the stop right away. Until it arrives, the strategy can place new entries.
3. Look at the exchange again and cancel any entry that was placed in between. If the position is to be closed, close it there and cancel the stops that are left. If it is to stay, check that stops cover all of it.
4. The runner tries the command again after 10, 30, 60 and 120 seconds. It passes once nothing stands in its way. After the fifth attempt the command is refused, and the runner goes on trying to stop the node every five minutes. Send the stop again once the exchange is in order, so that it is recorded as applied.
5. Whatever the outcome says, look at the exchange once more: is the position as you want it, and does a stop cover it?

A node whose stop failed goes on running, but its strategy takes no decision any more. It decides again only after a new command has deployed the instance.

The reason is in the log. `engine_stop_incomplete` has `reason_code`; the lines named here come before it:

| Reason or line | Meaning | Does a stop protect the position? | What to do |
|---|---|---|---|
| `flatten_not_admitted`, with `nt_shutdown_flatten_not_admitted` | The runner may not send a close now. The line's own `reason_code` says why: `execution_control_unavailable` is usually the stop command itself, `awaiting_opening_release` means that the instance has not been released yet, `opening_gate_revoked` and `opening_gate_unavailable` that the permission was withdrawn or cannot be read | See `position_protected`. `true`: stops for all of it rested at that moment. `false`: they did not, and none can be placed now | With `false`, go to the exchange at once: close, or place a stop by hand. With `true`, follow the steps above |
| `flatten_unfinished`, with `nt_shutdown_flatten_cut_short` | The node ended while it was closing the position. Nothing runs that could finish | Assume that it does not. The stops may have been cancelled for the close | Go to the exchange at once: close, or place a stop by hand. Then see below |
| `nt_shutdown_flatten_unconfirmed` | The close was not finished within the confirmation time. The node runs on | With `sl_tp_mode: strategy` the strategy tries to place its stops again. In every other mode the cancelled stops are not placed again | Go to the exchange at once, and stop the instance again afterwards |
| `nt_shutdown_preserve_unconfirmed` | An order that could add risk could not be cancelled. `residual_orders` counts what is left | Stops that rested stay. If the entry fills, what it opens has none | Cancel the entry at the exchange |
| `nt_shutdown_flatten_left_as_preserve` | The instance had not become ready, and no close could go out. The stop passed without closing | Stops that rested stay | Check the position and close it by hand if needed |
| `nt_shutdown_policy_not_carried_out` | The node had not finished starting. The stop passed, and nothing was closed or cancelled | Unknown. The runner had not read the account yet | Check position and orders at the exchange |
| `stop_timeout`, `node_still_reaping` | The node did not end in time | Unknown | See [when a stop is stuck](/operator-guide/troubleshooting#when-a-stop-is-stuck) |

After `flatten_unfinished`, every further stop, pause or archive of the instance fails with the same reason. Two things end that:

- **Run the instance again.** Its start looks at the position. With `sl_tp_mode: strategy` it places the missing stop, once the instance has been released. Then stop it, with the steps above.
- **Close the position by hand and restart the runner.** The runner keeps this only in memory, so the stop then passes. It would also pass with the position still open. That a stop was applied after a restart does not mean that the position was closed.

On the offline lane a deployment cannot ask for `flatten`; its stops preserve the position. Should its status nevertheless show `flatten_unfinished`, the runner reports the stop as unhealthy and tries it again every five seconds, without an end. Close the position at the exchange, then run the deployment again or restart the runner.

## Offline breaker trip

A trip latches the guard, attempts flattening and stops the deployment. Further generations are refused while the latch remains. Inspect the failure reason, close results, outstanding orders and any residual exposure.

The latch is process-local. Restart clears that memory and retained desired state can restart a strategy. Fix the cause and set an appropriate desired state before restarting; do not restart merely to make health pass.

## Recover durable state

Preserve the database together with its `-wal` and `-shm` files, identity metadata, encrypted vaults, age key and trust configuration. A consistent backup must account for SQLite writes; avoid copying a changing database as if it were a static file.

Do not delete an outbox or applied-state database to clear an error. Restore through an operator-reviewed recovery procedure, restart, then verify daemon health, subscription, applied generation and venue state separately.
