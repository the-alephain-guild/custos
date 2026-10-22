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
| Live deployment quarantined with `runtime_toolkit_differs_from_build`, `runtime_engine_differs_from_build`, `runtime_toolkit_source_build` or `build_toolkit_unreadable` | The runner's local warning `runtime_toolkit_refused_before_activation`: its `build_*` and `runtime_*` fields give the release's and the runner image's toolkit and engine (the signed quarantine record carries only the reason); whether the runner runs an official release image | Republish the strategy against the runner image's toolkit and engine and promote it; the refusal is not retried. See [upgrade paths](/release-governance/upgrade-paths#live-runner-upgrades) |
| Local warning `runtime_toolkit_differs` on testnet or sandbox | `mismatches` and the two sides' versions in the warning; the matching signed [runtime log](/operator-guide/runtime-log-observability), one per deployment, and one more for the recovery deployment after a runner restart | The deployment runs; republish the strategy for this image before it goes live |
| Local error `runtime_toolkit_differs_fact_failed` | An attempt to sign the deployment's `runtime_toolkit_differs` log failed; `error_type` gives only the type of the failure | Nothing to do at once: the runner signs it again at the next valuation, or at stop. If it is still unsigned when the deployment stops, `runtime_toolkit_differs_unsigned_at_stop` follows |
| Local error `runtime_toolkit_differs_unsigned_at_stop` | Its fields, which are what the log would have said: the comparison summary with `mismatches`, and the deployment attempt; the instance's signed runtime logs (in ARX, its execution event log) around the time of the stop | First check the signed runtime logs for a `runtime_toolkit_differs` from this deployment: a signing still in progress when the node stopped can complete after this error was written. Only if none is there was the warning lost; then this local line is its only record, so keep it with the deployment's evidence. A runner process that ends without stopping the deployment can lose the warning without writing this line |
| `portfolio_prices_missing:<instrument>` | Exact missing instrument and its mark/quote asset | Check symbol, network and market-data availability; do not substitute zero |
| `portfolio_equity_missing:<currency>` | Account and settlement currency | Confirm the account balance and required valuation prices |
| `asset_conversion_unavailable:<asset>/<currency>` | The account balance in that asset, and the spot pair that prices it against the settlement currency | Subscribe to a price for that pair, or move the balance out of the account; a balance at or above the pair's minimum order is real inventory and is never valued at zero |
| Status lists `dust` | The holding, its quantity and the minimum it is below | Nothing to do: no order can sell it, so it is treated as flat; see [dust](/operator-guide/offline-testnet#dust-in-status-and-stop-reports) |
| Signed valuations stop with `portfolio_dust_unpriced` | Unpriced dust named in the runtime log of the same name | Subscribe to a price for the pair; signed valuations resume once the dust is priced |
| `stop_summary.residual_orders` is not empty | Each order at the venue, by the reason counted | See [refused cancels](/operator-guide/offline-testnet#when-the-venue-refuses-a-cancel); resolve the orders at the venue before ending supervision |
| `offline_exposure_stop_failed` repeats | `attempt`, the retry delay and the stop's own error | The guard retries after 15, 30, 60, 120 and then every 300 seconds; inspect what the stop could not withdraw |
| Offline generation refused after trip | Guard latch and recent containment logs | Inspect positions/orders, address the cause, then deliberately restart |
| SoDEX testnet account fields unavailable | Offline spec contract | Use the supported sandbox path; see [SoDEX](/engines/sodex) |

## Signed command failures

Check signature/key id, subject identity, exact digest, generation, artifact binding, capability and credential scope. Invalid input is terminal; recoverable local dependency failures are retried. Correct the canonical desired state in ARX rather than injecting unsigned input into the signed subscription.

## Vault check

```bash
uv run arx-runner vault verify --key-id "$KEY_ID" --tenant-id "$TENANT_ID"
```

Add `--vault-dir` if customized. This uses the same explicit sops JSON decrypt path as the runner. Successful manual sops decryption alone does not test tenant/scope checks.

## Evidence to retain

Record instance/spec id, generation, revision, timestamp, typed failure reason and non-secret health fields. Preserve SQLite state and its WAL/SHM files before recovery. The offline status channel is best effort; check local logs if publication fails. See [emergency recovery](/operator-guide/emergency-playbook).
