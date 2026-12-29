---
title: "Troubleshooting"
sidebar_position: 6
---

Start with the selected lane, source/image revision, CLI arguments and local JSON logs. Keep credential material out of diagnostic output.

| Symptom | Check | Action |
|---|---|---|
| Health passes but signed deployments never arrive | `deployment_subscription` and `--reconcile` | Start with reconciliation enabled and the issued command trust inputs |
| `Runner startup authority check failed` | `runner.toml`, vault path, age key, expiry and identity binding | Correct paths or renew the identity through its supported lifecycle |
| Standalone identity refused by signed command | `backend_url` names `.invalid` | Use the offline lane, or enroll a separate identity with ARX |
| No local desired-state delivery | Broker URL, bootstrap, tenant and strategy id | Use matching `nats bootstrap`, publish and start inputs |
| `stream ... is not owned` | Existing broker topology | Choose an isolated broker/tenant; do not overwrite another application's stream |
| Spec rejected before publish | Mode, exact schema fields, source digest | Run `deployment validate`; live cannot use the offline lane |
| Credential decrypt/scope failure | Key id, tenant, vault path, age identity | Run `vault verify`; signed scope must match the deployment |
| `credential scope already has an active ...` | Existing testnet deployment using that scope | Stop and inspect the existing instance before reusing it |
| `already holds this runner's event loop` | Existing Nautilus node | Stop it or use a separate process and state root |
| `strategy discovery is already pointed at ...` | Mounted strategy directory | Use one directory per offline process |
| `strategy config ... does not set trading.<key>` | `config.yaml` under the spec's `strategy_path` | Set `trading.connector`, `trading.pairs` and `trading.leverage` in that file; built-in defaults are not used |
| Signed deployment quarantined with `strategy_trading_scope_mismatch` | The connector, instruments and leverage in the refusal, strategy side against deployment side | Create the deployment with the scope the strategy release declares; the runner does not run a strategy on instruments or leverage its deployment did not authorize |
| Quarantined with `strategy_trading_scope_undeclared` or `signed_strategy_config_overrides_trading` | The strategy's config, and the signed strategy config | The strategy must declare `trading` in its config; the signed strategy config may not carry a `trading` section |
| Quarantined with `leverage_mismatch`, or an offline deployment that is healthy but runs nothing after `nt_leverage_mismatch` | The pair and the two figures in that line, and the refusal in the engine log above it | Correct the leverage at Binance or in the deployment, then deploy again; see [the Binance connector](/engines/binance#the-leverage-is-read-back-before-a-perpetual-starts) |
| Live deployment quarantined with `runtime_toolkit_differs_from_build`, `runtime_engine_differs_from_build`, `runtime_toolkit_source_build` or `build_toolkit_unreadable` | The runner's local warning `runtime_toolkit_refused_before_activation`: its `build_*` and `runtime_*` fields give the release's and the runner image's toolkit and engine (the signed quarantine record carries only the reason); whether the runner runs an official release image | Republish the strategy against the runner image's toolkit and engine and promote it; the refusal is not retried. See [upgrade paths](/release-governance/upgrade-paths#live-runner-upgrades) |
| Local warning `runtime_toolkit_differs` on testnet or sandbox | `mismatches` and the two sides' versions in the warning; the matching signed [runtime log](/operator-guide/runtime-log-observability), one per deployment, and one more for the recovery deployment after a runner restart | The deployment runs; republish the strategy for this image before it goes live |
| Local error `runtime_toolkit_differs_fact_failed` | An attempt to sign the deployment's `runtime_toolkit_differs` log failed; `error_type` gives only the type of the failure | Nothing to do at once: the runner signs it again at the next valuation, or at stop. If it is still unsigned when the deployment stops, `runtime_toolkit_differs_unsigned_at_stop` follows |
| Local error `runtime_toolkit_differs_unsigned_at_stop` | Its fields, which are what the log would have said: the comparison summary with `mismatches`, and the deployment attempt; the instance's signed runtime logs (in ARX, its execution event log) around the time of the stop | First check the signed runtime logs for a `runtime_toolkit_differs` from this deployment: a signing still in progress when the node stopped can complete after this error was written. Only if none is there was the warning lost; then this local line is its only record, so keep it with the deployment's evidence. A runner process that ends without stopping the deployment can lose the warning without writing this line |
| `portfolio_prices_missing:<instrument>` | Exact missing instrument and its mark/quote asset | Check symbol, network and market-data availability; do not substitute zero |
| `portfolio_equity_missing:<currency>` | Account and settlement currency | Confirm the account balance and required valuation prices |
| `asset_conversion_unavailable:<asset>/<currency>` | The account balance in that asset, and the spot pair that prices it against the settlement currency | Subscribe to a price for that pair, or move the balance out of the account; a balance at or above the pair's minimum order is real inventory and is never valued at zero |
| Quarantined with `protective_checkpoint_directory_unsafe` | The `engine_deployment_refused` line: it names a directory of the state root, or above it, that is a link, belongs to somebody else or can be written to by others | Correct that directory, then send a new command. Applies to every toolkit strategy on testnet and live; see [permissions](/operator-guide/strategy-priced-stops#permissions) |
| The strategy logs `Slot stops quarantined`, or takes no decision after a restart | The reason in that line, and the position and orders at the exchange | See [a quarantined instrument](/operator-guide/strategy-priced-stops#a-quarantined-instrument) |
| The strategy logs `The slot checkpoint could not be written` | Free space and health of the disk that holds the state root | Repair it; the strategy goes on by itself. See [the file cannot be written](/operator-guide/strategy-priced-stops#the-file-cannot-be-written) |
| `engine_stop_incomplete` with `flatten_not_admitted`, `flatten_unfinished` or `position_unprotected` | The position and its stops at the exchange, at once | See [when a stop fails](/operator-guide/emergency-playbook#when-a-stop-fails) |
| Status lists `dust` | The holding, its quantity and the minimum it is below | Nothing to do: no order can sell it, so it is treated as flat; see [dust](/operator-guide/offline-testnet#dust-in-status-and-stop-reports) |
| Signed valuations stop with `portfolio_dust_unpriced` | Unpriced dust named in the runtime log of the same name | Subscribe to a price for the pair; signed valuations resume once the dust is priced |
| `stop_summary.residual_orders` is not empty | Each order at the venue, by the reason counted | See [refused cancels](/operator-guide/offline-testnet#when-the-venue-refuses-a-cancel); resolve the orders at the venue before ending supervision |
| `offline_exposure_stop_failed` repeats | `attempt`, the retry delay and the stop's own error | The guard retries after 15, 30, 60, 120 and then every 300 seconds; inspect what the stop could not withdraw |
| Orders that add exposure are refused with `runner risk latch is active` | The reason in that line: `per-order_fill_cap_exceeded`, `aggregate_fill_cap_exceeded` or `runner_policy_conflict` | A fill over a cap ends by itself once the position is back within it; see [when a fill goes over a cap](/trust-model/safety-survives-disconnect#fill-over-a-cap). A policy conflict ends with the next policy revision |
| Orders are refused with `runner fallback breaker is frozen` after a fill over a cap under 0.8.0 or earlier | `arx-runner breaker status` names `runner_order_fill_accounting_failed`, and the log line of that name has the error type `RunnerPostTradeRiskBreach` | Upgrading ends the hold on the caps but not this freeze: check the position, then run `arx-runner breaker clear` for that deployment |
| Offline generation refused after trip | Guard latch and recent containment logs | Inspect positions/orders, address the cause, then deliberately restart |
| SoDEX testnet account fields unavailable | Offline spec contract | Use the supported sandbox path; see [SoDEX](/engines/sodex) |

## Signed command failures

Check signature/key id, subject identity, exact digest, generation, artifact binding, capability and credential scope. Invalid input is terminal; recoverable local dependency failures are retried. Correct the canonical desired state in ARX rather than injecting unsigned input into the signed subscription.

## Live API-key permission check (Binance USDT perpetual)

Before a live Binance USDT-perpetual engine starts, before a new generation replaces the one running, and before a crashed engine restarts, the runner asks Binance which permissions its key carries. The runtime log event `binance_key_restrictions_refused` names the reason; the local refusal reason is `venue_credential_rejected:<reason>`.

| Reason | Meaning | Action |
|---|---|---|
| `binance_key_rejected` | Binance answered `-2014` or `-2015`: the key is malformed or unknown, lacks the permission, or the request came from an address outside the key's IP allow-list | Check the key at Binance and the address the runner reaches it from (below) |
| `binance_signature_rejected` | `-1022`: the secret does not match the key | Seal the key and its secret again |
| `binance_key_withdrawals_enabled` and the other `binance_key_*_enabled` | A permission other than reading and futures trading is on | Turn it off at Binance |
| `binance_key_ip_unrestricted`, `binance_key_futures_disabled`, `binance_key_reading_disabled` | A required setting is off | Turn on the IP allow-list, futures trading or reading |
| `binance_key_field_missing`, `binance_key_field_invalid`, `binance_key_unknown_field` | The answer does not match what the runner judges | Keep the key out of live and report the runtime log |
| `binance_rate_limited`, `binance_ip_banned`, `binance_clock_skew`, `binance_unreachable`, `binance_http_error`, `binance_read_deadline_exceeded`, `binance_response_unreadable`, `binance_response_unrecognised` | The reading could not be taken | Retried: five attempts, 10, 30, 60 and 120 seconds apart. Check the route, the host clock and the request weight |

### Binance account check

On testnet and live, spot and perpetual, the runner also compares the account the key belongs to with the `binance_uid` of the deployment ([Binance connector](/engines/binance#name-the-account)). It does so at the same three points: before a start, before a replacement, and before a crashed engine restarts. The runtime log events are `venue_account_identity_refused` and `venue_account_identity_unread`. The local refusal reason is again `venue_credential_rejected:<reason>`.

| Reason | Meaning | Action |
|---|---|---|
| `binance_account_uid_differs` | The key belongs to another account | Seal the right account's key, or correct the UID in the deployment |
| `binance_account_uid_unspecified` | The deployment names no valid UID | Issue a deployment that names it |
| `binance_account_uid_unread` | Binance answered without a UID, or did not answer in time | Retried. If it stays, check the route to Binance and report the runtime log |

The key, signature and transport reasons of the table above can also appear here.

A deployment that is started again, after a runner restart or a crash, may still have a position. When its account cannot be read, the attempts end after about four minutes. Each retry line (`durable_command_recovery_retry_scheduled`, or `engine_restart_credential_reading_retry_scheduled` after a crash) says when the last attempt is due and that nothing watches the positions after it. When the runner gives up, at once for the reasons that are not retried, it logs the error `deployment_given_up_positions_unwatched`. Go to the exchange then and handle open positions and orders there. A deployment without a UID meets this at the first start after an upgrade; see [upgrade paths](/release-governance/upgrade-paths#binance-deployments-that-name-no-account).

## A position that is not taken over

A signed Binance perpetual deployment that was released goes on with its position after a restart only when the account, the runner's books and the engine agree ([after a restart](/engines/binance#after-a-restart)). Otherwise it is refused for good, with the reason `live_takeover_refused:<reason>`. The position and its stops stay at the exchange and nothing watches them, so look there first.

| Reason | Meaning | Action |
|---|---|---|
| `position_mismatch` | The account holds another quantity than the books, as after a trade by hand | Handle the position at the exchange |
| `foreign_open_order` | An order rests that this deployment did not send | Cancel it if it is not wanted, then handle the position |
| `unauthorized_instrument_position` | The account has a position in another instrument | Use one account per deployment |
| `account_configuration_mismatch` | Position mode, margin mode, leverage or another asset in the account differs from what was released | Put it back before a new deployment |
| `backfill_incomplete` | The exchange's list of fills for an order has a gap | Compare the orders with the exchange by hand |
| `post_start_mismatch` | The running engine shows another position than the account | Handle the position, and report the runtime log |
| `venue_snapshot_unavailable` | The account could not be read | Check the route to Binance and the key |
| `continuity_unproven`, `continuity_timeout` | The opening release could not be continued, or not within 60 seconds | Report the runtime log |
| `new_generation_unsupported` | A newer generation of a released deployment | Close the position and deploy a new instance |
| `unsupported_takeover_scope` | The deployment trades more than one instrument, or this runner cannot take a position over | Close the position by hand |

After any of them, close the position and its orders at the exchange, then deploy a new instance.

### What a refusal does

A refusal for good is final: the command is refused, a crashed engine is quarantined instead of restarted, and a replacement stops the generation it was to replace before the refusal is signed, with the same key or a new one.

Every refusal that reports the instance as stopped is signed only once the engine reports that no node of the instance runs: a refused replacement, a stop, pause or archive whose deliveries ran out, a command that conflicts with the one already received for its generation, and a command refused when the runner starts again. If the stop before it fails, nothing is signed:

- Until the fifth delivery the stop is tried again with the next delivery, and the runtime log reports `replaced_generation_stop_failed`. The running generation goes back under supervision. For a refused replacement, stop, pause or archive that supervision does not restart a crash, because it already reads the newer command: a crash in this window leaves the node down. A conflicting command is the exception: the instance's command is still the running one, so its supervision restarts a crash, and also restarts a node that ends late after a stop that timed out; the next attempt stops it again before anything is signed.
- From the fifth delivery the command is acknowledged and kept, and the runner keeps trying to stop the node in the background, every five minutes, each failure reported as `replaced_generation_stop_stuck`. A newer command for the instance takes over from the kept refusal. On restart the runner tries to sign any kept conflict before recovering instances. If it reports `refusal_pending_conflict_unsigned_after_restart`, that instance stays down. The runner retries in the background without waiting for another delivery. Check for `refusal_pending_stop_settled` or a handover to a newer command. An acknowledgement alone does not confirm that the refusal was signed.

If startup reports `refusal_pending_stop_unreadable`, the runner has kept a damaged refusal. When it can identify the instance, it skips that instance and continues recovering the others. A new delivery for the affected instance is retried while the record is unreadable. A retry on a control stream that allows one outstanding delivery may delay other commands on that stream. If ownership is unclear or the table cannot be read, startup stops. Keep the state directory intact and obtain a recovery assessment before restarting or rolling back. Do not delete the row.

A pause, archive, replacement or failed start can leave a node to be reaped in the background (`node_still_reaping`) or exceed a stop timeout (`stop_timeout`). A different host exception during start cleanup produces `cleanup_stop_failed`. During command processing the runner reports `engine_stop_incomplete` and retries, keeping the command as described above if necessary from the fifth delivery. If the instance still holds a node before quarantine, the runner reports `node_still_held` and signs no stopped outcome. During a crash restart, incomplete cleanup or a node still held before quarantine ends supervision of that instance with `engine_supervision_ended_with_node_running`. The node may still be running.

#### When a stop is stuck

You see `replaced_generation_stop_stuck`, `engine_stop_incomplete`, `engine_supervision_ended_with_node_running`, `nt_stop_reap_timeout` or `node_still_reaping` for an instance. Its node may still be trading.

1. At the venue, cancel the instance's open orders and handle its positions by hand.
2. Send the **stop** command for the instance. If the host has handed the node to a background reap, the runner records that handoff before acknowledging the command. It signs the result only once the node is gone. If the host has not returned a stop result within the wait limit, the runner records `engine_stop_incomplete` with command kind `stop` and reason `stop_timeout`. In the same process a retry of the exact signed command waits for the original Nautilus stop or takes its late result. If retries run out, a refusal waits for any stop and reap still in progress. The timeout alone proves neither a stop nor a terminal valuation. Do not send an archive or a new generation to clear the wait. If the original stop remains stuck, proceed to step 3.
3. If the node does not end, restart the runner on its host: the node ends with the process.

The default 180-second timeout applies to each bounded stop. A single delivery may stop an earlier generation and then clean up several failed starts. On the fifth delivery the runner may also try to stop the node before recording a refusal. Other commands for the runner can wait while these operations run.

For example, if the first four deliveries each time out once and the fifth times out twice, the six timeouts and the default retry delays (10, 30, 60 and 120 seconds) add up to 1,300 seconds, about 22 minutes. This example excludes other processing and additional attempts. There is no delivery deadline at 22 minutes. Once a refusal is pending in the background, the runner waits five minutes between attempts and releases the instance lock during the wait.

For `node_still_held`, check the instance and generation. The log can say `replacement` even on a first start. The runner found a node still held by this instance and did not sign a stopped outcome.

`runner_command_deferred_while_node_runs` means a command for an instance whose node is running waits for a runner capability that binds it. Until the runner restarts with that capability, the running node keeps running and a crash of it is not restarted.

`replacement_node_unsupervised` means a replacement started its node after the earlier generation was stopped, then failed, and the node could not be stopped: it runs with nobody supervising it. The next retry of the same command stops it first; handle it as a stuck stop above only when that fails too.

### When the egress address drifts

`-2015` also covers a request from an address the key's IP allow-list does not name, so a change of the host's egress address, or of the venue proxy's, refuses the next start or restart for good. Positions held at the time follow the deployment's shutdown policy when an engine is stopped, and stay open at the venue when it was not running. To recover:

1. Find the address the runner reaches Binance from: the venue proxy's egress if `CUSTOS_VENUE_PROXY_URL` is set, otherwise the host's.
2. Check positions and open orders at Binance and handle them by hand if no engine is managing them.
3. Correct the allow-list or the route, so that they name the same address again.
4. Issue a new signed command from ARX; a refused or quarantined generation does not start again on its own.

## When the runner holds new orders

Order refusals carry `custos_runner_new_exposure_held`, the log has `nt_order_needs_attention`, and the heartbeat reports `degraded`. The runner cannot account for an order that may still fill, so it lets no order out that adds exposure. Exits, stops and cancels still go out. The error names the order and a reason:

| Reason | What happened | What to do |
|---|---|---|
| `cancel_refused` | The venue refused the cancel every time it was sent | Cancel the order at the venue |
| `unanswered` | The venue has not answered the order for 30 seconds | Check the connection and look for the order at the venue |
| `unconfirmed` | The engine stopped waiting for an answer, and the venue could not say what became of the order | Look for the order at the venue, then restart the runner |
| `still_at_venue` | The engine counts the order as rejected or canceled, but the venue still has it | Cancel the order at the venue |
| `fill_not_booked` | The venue filled more of the order than the engine knows of | Check the position at the venue and its stop, then restart the runner so that it reads the position again |
| `unowned_at_start` | When the strategy started, an entry order was resting that it does not follow ([which ones](#entry-orders-found-at-a-start)). Only entries on that instrument wait | Cancel the named order at the venue, or let it fill |
| `unfollowed_fill` | An order the strategy does not follow filled and added to its position. The strategy protects the larger position already, and nothing is held | Check at the venue that the position has the size you want |

The hold ends by itself once the runner sees that the order is gone. What that takes depends on the venue:

- **Binance.** The runner asks what became of the order. If Binance never had it, new orders go out again about 36 seconds after it was sent. If the order still rests, filled without the engine knowing, or Binance cannot be reached, somebody has to look: `unconfirmed` and `fill_not_booked` can need a restart, because the engine does not reopen an order it has closed.
- **Other venues.** They cannot be asked. After `unconfirmed` new orders stay held until the runner is restarted.

A refused cancel, like every reason here, is written to the logs and makes the heartbeat `degraded`. The runner sends no message to anybody: watch the heartbeat, or the log, with your own alerting.

When the engine assumes that an order was rejected, the order's share of the runner's total limit is free again although the order may still fill. The hold covers the deployment that sent it, not the others on the same runner. In the worst case each of N deployments on a runner fills the whole limit once: N times the limit.

### Entry orders found at a start

A start follows only an entry order it can prove to be its own. Its orders carry a mark in their id that is made from the deployment, so the mark is the same after a restart.

| Resting order | What the strategy does |
|---|---|
| Its own | Follows it: a fill is protected at once, and the next entry withdraws it first. With more than one it follows the newest, and the others count as the next row |
| From this toolkit, without this deployment's mark: sent by a version before the mark existed, by an earlier deployment, or by another one on the same account | Does not follow it, does not cancel it, and sends no entry on that instrument until it is gone |
| Any other, for example one you placed by hand | Leaves it alone, and goes on entering beside it |

The second row waits because an exchange account has one position per instrument: if both the old order and a new one filled, the position would be twice the size. The id cannot say whether the deployment that sent it is still running. To end the wait, cancel the order named in the log, or let it fill. No restart is needed. On Binance the runner first asks how much of it filled.

Whoever sent an order, when it fills and adds to the position, the strategy protects the whole position at once, the way its `sl_tp_mode` does (`tick` has no stop loss), and reports `unfollowed_fill`.

- **Run one deployment per account and instrument.** Two of them share one position, and each start of one waits for the entry the other has resting.
- **Before you upgrade from a version without the mark,** cancel resting entry orders at the venue, or the first start waits for them. Upgrade all deployments of an account together: one that is not upgraded makes the others wait at every start.

## When the wallet balance is not explained

This applies to `binance_perpetual`. The signed runtime log has an entry of the component `custos.cash_ledger`:

| Message | What happened | What to do |
|---|---|---|
| `wallet_balance_unexplained` | For five minutes the wallet balance has differed from what the account's income explains. The entry names the currency, the difference and since when | Compare the balance and the transaction history at Binance. Look for a movement that is in one and not in the other |
| `wallet_balance_explained` | The balance matches again | Nothing |
| `wallet_income_unexplained` | The account has an income row that the runner cannot report | See the reason below |

| Reason | What it means |
|---|---|
| `income_kind_not_carried` | A bonus or a rebate. The ledger has no place for it yet |
| `income_kind_unknown` | A kind of row the runner does not know |
| `income_symbol_not_deployed` | A row on a pair that is not the deployment's: something else trades in the account |
| `income_currency_not_settled` | A row in another currency than the settlement currency |
| `transfer_unmatched` | A transfer is in the income or in the transfer histories, but not in both |
| `transfer_pending` | A transfer that Binance has not finished |
| `income_posted_late` | A row was posted only after the ledger period it belongs to had been reported, so no period reports it |
| `transfer_unexplained` | The two sides of a transfer differ, or the money came from or went to an account or wallet the ledger has no place for |

A transfer is looked up when its ledger period is about to close. If its record may only be late, it is reported after five minutes.

Trading goes on in every case. The ledger period that the difference or the row falls in is reported with its cash flows incomplete.

A row is normally written once. A difference is written once, and again after a restart if it is still there. The runner sends no message to anybody: watch the log with your own alerting.

## Vault check

```bash
uv run arx-runner vault verify --key-id "$KEY_ID" --tenant-id "$TENANT_ID"
```

Add `--vault-dir` if customized. This uses the same explicit sops JSON decrypt path as the runner. Successful manual sops decryption alone does not test tenant/scope checks.

## Evidence to retain

Record instance/spec id, generation, revision, timestamp, typed failure reason and non-secret health fields. Preserve SQLite state and its WAL/SHM files before recovery. The offline status channel is best effort; check local logs if publication fails. See [emergency recovery](/operator-guide/emergency-playbook).
