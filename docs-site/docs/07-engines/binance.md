---
title: "Binance connector"
sidebar_position: 6
---

Use `binance` for spot and `binance_perpetual` for USDⓈ-M perpetuals. Sandbox uses public prices and local execution. Testnet trades on [Binance Demo Trading](/operator-guide/offline-testnet#binance-demo-trading). Live requires the signed approval described in [production preparation](/operator-guide/production-preparation).

## Name the account

A signed testnet or live deployment names the account it trades in: `nautilus_config.venue.binance_uid`, the UID of that account as a decimal string. For a sub-account, use its own UID and not the master account's.

```json
{ "venue": { "binance_uid": "123456789" } }
```

The value is digits only, without a leading zero, at most `9007199254740991`. Sandbox does not use it, and the offline lane does not check it.

Before the engine starts, the runner asks Binance which account the key belongs to and compares the answer with the deployment. It asks with the same key, in testnet as in live. A different account refuses the start for good. An account that could not be read does not start either, and the read is tried again. The reasons are listed in [troubleshooting](/operator-guide/troubleshooting#binance-account-check).

Spot and perpetuals of one account have the same UID and count as one account. Do not run two deployments with the same UID at the same time.

## What a first start needs on perpetuals

Before a new deployment may open a position, the runner reads the whole USDⓈ-M account and the control plane decides on that reading. The account must:

- be in one-way position mode and in single-asset mode
- hold USDT only; any other asset, a BNB balance for fees included, keeps the deployment waiting
- have no position and no open order, conditional orders included

The runner reads balances, positions, modes and orders twice, around one reading of the exchange clock. If the two readings differ, the account was changing and the reading proves nothing; it is taken again. A host clock more than one second away from the exchange clock stops the reading, so keep the host synchronized.

After a restart the runner reads the account again and goes on with the position it holds, as described [below](#after-a-restart).

The account's equity is read about every 20 seconds. These readings count against Binance's request limit for the host's address, so do not run other heavy readers from the same address.

Binance spot has no such reading yet: a spot deployment cannot prove an opening.

## The leverage is read back before a perpetual starts

The engine asks Binance to set the deployment's leverage while it connects. Binance can refuse, and the engine then goes on with the leverage the account had. So the runner reads the leverage of every pair back before the strategy starts, on testnet and live, in the signed lane and the offline lane. No order goes out before the read.

| What Binance answers | What happens |
|---|---|
| The deployment's leverage | The strategy starts |
| Another one, twice in a row | The start ends with `leverage_mismatch`, which names the pair, both figures and the time of the read. A signed deployment is quarantined and not tried again |
| Nothing usable | The start ends with `leverage_unread`. A signed deployment is tried again within its restart limit |

When a start ends this way, the strategy never ran: the runner sends no order, cancels none and closes nothing. A position from an earlier run stays open with the stops that rest at Binance, and nothing manages it until a start succeeds.

After a `leverage_mismatch`, set the leverage of the pair at Binance, or correct it in the deployment, and deploy again. Binance refuses a leverage that is above the limit for the pair or for the account, among other reasons; the engine's own log has the error code.

The leverage is read at each start, not while the deployment runs. Do not change it at Binance meanwhile.
## After a restart {#after-a-restart}

This applies to a signed testnet or live deployment on perpetuals that was released once, after a restart of the runner and after a crash of its engine. Its position and its stops stay at the exchange meanwhile.

1. **Before the engine starts**, the runner compares the account with its own books: position, open orders, position and margin mode, leverage. Fills of the deployment's own orders that happened meanwhile are booked and signed. Any other difference is a refusal for good.
2. **Once the engine runs**, its position is compared with the account and the books, up to three times. Until that agrees nothing leaves the runner, cancels included.
3. **Then the deployment trades again, but only to reduce.** Closing orders, stops and cancels go out; an order that would add to the position is refused. This stays so over further restarts.
4. **A person ends it** with `control release-reduce-only`, after looking at the position and its stop at the exchange. See [the command](/reference/cli#controlling-a-running-deployment).

The reasons for a refusal, and what to do about them, are in [troubleshooting](/operator-guide/troubleshooting#a-position-that-is-not-taken-over). After a refusal the position and its stops stay as they are, and nothing watches them.

A new generation of a deployment that was released is refused as well. To change the strategy, its parameters or the toolkit, close the position and deploy a new instance.

## How cash flows are accounted for on perpetuals

The runner compares the USDⓈ-M wallet balance with the account's income once a minute and at each ledger period close. Between two readings the balance may change only by the income rows in between. A transfer is reported with where the money came from or went to: another wallet of the same account, or the master account. For that the runner reads the transfer histories, only when a transfer shows in the income.

A ledger period says that its cash flows are complete only when all of this holds:

- the balance was followed from before the period began, without a gap
- every change of the balance is explained by income rows
- every row is of a kind the runner can report, in the settlement currency, on a pair of the deployment
- every transfer is found in a transfer history, with the same amount and direction

So the first period after the runner starts to follow an account is never complete. Demo Trading has no transfer history: a period with a transfer is not complete there.

A ledger period normally ends at midnight UTC. When the wallet balance confirms a transfer, the runner saves a request to report early. Nearby transfers can share a report. The runner waits at least two minutes after the group's cutoff for late rows, then retries automatically. Continued transfers start another group. The next regular boundary stays at midnight.

After a restart the runner resumes pending requests for the same deployment generation. It starts where the last reported period ended. Days without a runner are reported as one longer period, split at month end. Missing rows can delay an early report until the regular boundary. The runner waits up to an hour beyond that boundary before reporting an incomplete period. There is no need to repeat a transfer to trigger a report.

A row can be posted after the time it carries: Binance pays funding up to 15 seconds after the hour. The runner looks for such rows up to ten minutes back. When a transfer is posted only after its period was reported, the next period is reported as incomplete.

What to do when a balance or a row is not explained is in [troubleshooting](/operator-guide/troubleshooting#when-the-wallet-balance-is-not-explained).

Spot accounts are not followed: their periods always say that the cash flows are not complete.

## Not verified yet

Reading the UID, leverage, the account and its cash flows follows Binance's public documentation and has been tested against simulated answers. It has not been checked against a real Binance account, on Demo Trading or in production. The same is true of going on with a position after a restart.

The documentation does not say which key permission the transfer histories need, nor that a transfer has the same id in them as in the income. If either turns out otherwise, a period with a transfer is reported as incomplete; nothing is reported wrongly.
