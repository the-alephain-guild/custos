---
title: "Strategy-priced stops in operation"
sidebar_position: 8
---

This page is for whoever runs a strategy with `risk.trade.sl_tp_mode: strategy` on testnet or live. The section on the [state directory](#state-directory) applies to every strategy built on the toolkit. For stops of an instance that fail, whatever the stop mode, see [emergency recovery](/operator-guide/emergency-playbook#when-a-stop-fails).

Two things differ between the lanes:

| | Signed lane | Offline testnet lane |
|---|---|---|
| Record of the stops over a restart | Kept in the state directory | None. A start that finds a position or a stop always quarantines it |
| Orders | Only after the platform has released the instance. See [production preparation](/operator-guide/production-preparation#opening-preparation-is-currently-closed) for the current state | Not held back |

## Where the mode can be deployed

On testnet and live the mode is deployed only on an exchange and account mode where it was measured that the exchange accepts a reduce-only close while the strategy's stops rest: a stop of the instance closes its position that way, with the stops still at the exchange. Today that is `binance_perpetual` in one-way mode, on testnet, measured on Binance's USD-M futures demo exchange. Live and the other exchanges are not measured yet. There the deployment is refused with `strategy_venue_capability_not_registered`, before the strategy runs and before anything is sent, so the orders at the exchange stay as they are.

## Where a stop can be moved

On testnet a strategy can tighten a stop that already rests, on `binance_perpetual` in one-way mode, when the runner keeps the record of the stops described below. The new stop is placed first and the old one is cancelled once the exchange has accepted the new one, so for a moment both rest at the exchange. Both only reduce the position. This was measured on Binance's USD-M futures demo exchange, which takes the same API key as the testnet and shows the same account.

Moving a stop is not measured on the production exchange yet either, and the mode cannot be deployed on live at all for now (see above). Where a strategy asks for a move that is not available, it logs `replacing a resting stop is not available on this venue` and the stop stays at the price it was first placed at. On the offline testnet lane, which keeps no record, a move is refused as well.

## A quarantined instrument

The toolkit quarantines an instrument when it cannot vouch for the stops of its position. Usually this happens at a start, when the exchange shows something other than what was recorded before. While it lasts:

- the stops that rest at the exchange stay there, and are neither moved nor cancelled;
- if they do not cover the whole position, the strategy adds a stop for the rest, and looks again on every bar;
- the strategy takes no decision, neither entries nor exits, on any of its instruments.

This is not the quarantine of a deployment instance, which means that the instance does not run. Here the instance runs, reports ready and has only stopped deciding.

### Recognise it

Look for these lines of the strategy in the runner's output:

| Line contains | Meaning |
|---|---|
| `Slot stops quarantined:` | The quarantine began; the reason follows |
| `Its slot stops were quarantined before the restart` | It was already quarantined and still is |
| `of the quarantined position ... is not covered; guarding it at` | The strategy is placing a stop for what had none |
| `The quarantine is lifted:` | It ended |

The reason tells what differed:

| Reason | What to think of |
|---|---|
| `a recorded order is no longer open`, `an order filled in part while the process was down` | A stop filled or was cancelled while the runner was down |
| `the position's quantity is not the one recorded`, `the position's average price ...`, `the position is on the other side`, `a position is open where the checkpoint has none` | The position changed meanwhile: a stop, a resting entry, or somebody trading by hand |
| `a protective order rests that the checkpoint does not know` | Somebody placed a reduce-only order by hand, or the strategy placed one outside the toolkit's stops |
| `the venue reports no position and nothing confirms the report` | The position seems closed, and the runner cannot tell whether the exchange was really read |
| `the slot checkpoint says nothing about it`, `this run keeps no slot checkpoint to judge it by` | There is no file for this instance, or the runner has no state root |
| `the slot checkpoint found at start cannot be used` | The file is damaged; see [below](#the-file-cannot-be-read) |
| `an event failed after changing its slot state` | The strategy's code raised an error; the error is in the lines before |

### End it

A quarantine ends only when the position is closed. There is no command to end it and keep the position, and pausing and resuming does not end it.

1. At the exchange, look at the position and the open orders of the instrument. Check that stops cover the whole position. If they do not, and the log keeps saying that the position is not covered, place a reduce-only stop by hand now. The strategy does not count your order and may still add its own.
2. Close the position at the exchange. If the exchange refuses the close because the resting stops already claim the quantity, cancel those stops and close at once. Do not leave a pause between the two: on the next bar the strategy places the missing stop again.
3. Cancel by hand every reduce-only order that is left and that the strategy does not cancel itself. The strategy cancels its own stops. Any other reduce-only order keeps the quarantine, also one that the strategy placed outside the toolkit's stops, and also the one you placed in step 1. The log names them: `protective orders that are not this strategy's to cancel still rest`.
4. Wait for `The quarantine is lifted`. The strategy then decides again.
5. If the line does not appear on `binance_perpetual`, check that the instrument has no position and no reduce-only order, then stop the instance and start it again. The start reads the account and lifts the quarantine.

### When it cannot be lifted after a restart

If a position closed while the runner was down, the next start finds none. The runner takes that as proof only at an exchange where a start is known to fail if the account could not be read. Today that is `binance_perpetual`. At another exchange, such as OKX, an empty answer could also mean that the query failed, so the instrument stays quarantined. The toolkit has a method for an operator to confirm that the instrument is flat, but no command of the runner reaches it yet.

To trade that instrument again, make sure that the account has neither a position nor open orders in it, stop the instance, and create a new deployment instance. A new instance has a directory of its own and starts without that record. On the offline lane nothing is kept, so a restart with the instrument flat is enough.

## After a restart, before the release

On the signed lane an instance may not send orders until the platform has released it. Until then the exchange receives no stop from it either. If a position came through the restart with a stop missing, it stays without that stop, and the strategy asks again on every bar.

1. After every restart with a position open, check at the exchange that stops cover it. Do not wait for the release.
2. If they do not, place a reduce-only stop by hand.
3. After the release the strategy places its own stop, because it does not count yours. Check that it rests, then cancel yours. A missing stop is a difference, so the instrument is usually quarantined as well: follow the steps above.

Do not have anything call the strategy's `emergency_close` in this state. It is a method of the strategy, not a command of the runner, and it does not ask first whether orders may go out. It would cancel the stops, and the close after it would be refused. The position would then be open without a stop.

## Trading by hand on the same account

Do not open a position by hand in an instrument the strategy trades. One case is easy to miss: a stop closes the position while the runner is down, and somebody opens a new one on the same side before the runner starts. The file still describes the first position. The new one is quarantined and gets a stop at the old price, if that is tighter than the strategy's limit. If the market has already passed the old price, the new position is closed at once.

If this happened, close the position and cancel its orders before you start the runner.

## State directory {#state-directory}

On testnet and live each deployment instance has a directory:

```text
<state root>/state/protective-checkpoints/<deployment instance id>/
```

The state root is the value of `--production-state-root`; the official image sets `/home/custos/.arx`. The directory holds `protective-slots.json`, the record of positions, stops and prices, and `protective-slots.lock`. Neither contains a credential.

**Do not delete the directory or the file.** Without the record the next start cannot recognise the stops of an open position, and quarantines it. Do not copy it to another instance, and do not restore it from an older backup: it would no longer match the exchange.

A runner without a state root keeps no record and logs `protective_checkpoint_directory_not_declared`. The offline lane never has one. A position or a stop that a testnet start finds is then quarantined for that run.

### Permissions

The runner checks this directory, the state root and every directory above it before a toolkit strategy starts on testnet or live, whatever stop mode the strategy uses. Each one must

- be a real directory, not a symbolic link;
- belong to the user the runner runs as, or to root;
- not be writable for the group or for others. A directory above the state root that belongs to root and has the sticky bit, such as `/tmp`, is accepted.

The two files in it must be regular files that belong to the runner's user and that nobody else can write to.

The runner creates missing directories below the state root with mode `0700`. It does not create the state root, and does not correct permissions.

If a check fails, the instance is quarantined at once with `protective_checkpoint_directory_unsafe`. The detail in the `engine_deployment_refused` log line names the directory and what is wrong. To correct it:

1. Look at every level: `ls -ld` for the state root and for each directory above it.
2. Correct the one that is named, for example `chmod go-w <directory>`.
3. Send a new command that runs the instance. The refused one is not tried again.

A directory that is missing or cannot be read, for example because its volume is not mounted yet, is tried again with the retries of the command. If it is still missing after the last one, the command is refused.

### The file cannot be written

If the disk is full or fails, the strategy logs `The slot checkpoint could not be written` and pauses. It takes no decision on any instrument. Stops at the exchange stay, stops that are needed are still placed, and no stop is moved or cancelled except to close a position.

Free space or repair the disk. No restart is needed: every later event tries to write again, and `The slot checkpoint is written again; the pause for it is lifted` tells you that it worked. Avoid a restart before that. The file is older than the stops at the exchange, so a position would probably be quarantined.

### The file cannot be read

If the file is damaged or belongs to another strategy, the strategy logs `The slot checkpoint in ... cannot be used`. It leaves the file as it is, writes nothing in this run, takes no decision and quarantines each instrument with a position or a reduce-only order.

1. If the message speaks of ownership or permissions, correct them and restart the instance.
2. Otherwise close the positions as in [End it](#end-it).
3. Stop the instance.
4. Move `protective-slots.json` to a place where you keep evidence. Do not delete it.
5. Start the instance. With no file and nothing at the exchange, it starts normally and writes a new one.

If you move the file while a position is open, the position is quarantined at the next start.

### The directory is held by another writer

A start that fails with `the checkpoint directory ... is held by another writer` found the directory in use. Make sure that no second runner uses the same state root. If there is none, the previous run in this process did not let go of it, which happens when the strategy's code overrides `on_dispose` without calling the base method. Restart the runner, and report it to the strategy's author.

## What has not been tested on a real account

The behaviour on this page was tested against a simulated exchange that keeps positions and orders between runs. It has not been verified on a real Binance account that a conditional stop keeps its order id over a restart. If it does not, every restart with an open position ends in a quarantine. Try a restart of a signed testnet deployment with a small position before you rely on it.
