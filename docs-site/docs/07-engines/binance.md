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

After a restart the runner takes the same reading again to show that the account is still the released one. A position is allowed then.

The account's equity is read about every 20 seconds. These readings count against Binance's request limit for the host's address, so do not run other heavy readers from the same address.

Binance spot has no such reading yet: a spot deployment cannot prove an opening.

## Not verified yet

Reading the UID and the account follows Binance's public documentation and has been tested against simulated answers. It has not been checked against a real Binance account, on Demo Trading or in production.
