---
title: "Upgrade paths"
sidebar_position: 2
---

Record the current Git revision or image digest, dependency lock and state locations before upgrading. Preserve identity, encrypted credentials and consistent database backups. Read [release status](/release-governance/release-status) to distinguish a source version from a published candidate or supported stable line.

## Nautilus 2 checkout

The current adapter uses the NautilusTrader 2 API on Python 3.12. Use `make install-nt` to install compatible dependencies; do not independently upgrade the engine package.

1. Stop the affected deployment through its normal desired-state path and inspect venue positions/orders.
2. Install the intended checkout with `make install-nt`.
3. Run the relevant source/typing and engine checks.
4. Rehearse startup, readiness and stop in sandbox before a testnet run.
5. Rebuild any local image and confirm its revision label.

The host now admits only one active node per event loop. An initialized portfolio must also have reliable valuation before engine readiness passes. SoDEX support has mode and input limits described [here](/engines/sodex).

## Live runner upgrades

On live, a runner refuses a strategy that was not built against the toolkit and engine in its own image (see [the strategy toolkit](/toolkit/overview#toolkit-and-engine-in-the-runner-image)). A new runner image can change either, so check every live instance against the target image before upgrading:

1. **Have the target image ready for live.** It needs its own runtime approval (see [production preparation](/operator-guide/production-preparation#runtime-approval)).
2. **Check.** Run [`arx-runner toolkit-identity check`](/reference/cli#checking-live-strategies-before-a-runner-upgrade) in the target image, with each live instance's release material and the target image's approval inputs. Custos does not export that material yet: request it from your deployment administrator, one file per live instance, and do not assemble it yourself. Keep the check's output as the evidence for this upgrade.
3. **If every instance is consistent and the image is approved**, upgrade the runner.
4. **If an instance is not consistent, do not upgrade the runner while that instance holds positions.**
   1. Close its positions according to its shutdown policy, which is set in its deployment and shown as `shutdown_position_policy` in the runner's `nt_deploy_started` log: stop the instance if it is `flatten`; with `preserve`, close them manually (see [emergency recovery](/operator-guide/emergency-playbook)).
   2. At the venue, confirm that the account is flat and has no remaining open orders.
   3. Republish the strategy against the target image's toolkit and engine, qualify it on testnet on the target image, and promote it to live as a new deployment.
5. **Confirm that the instance now runs the new release.** Request the new deployment's release material in the same way as in step 2 and run the check again in the target image: it must report the instance consistent. The runner's `nt_deploy_started` log names the activation, not the release, so it cannot show this on its own, and neither can a new wheel.
6. **When every instance has been handled and the check passes**, upgrade the runner. Stop at the first step that fails.

A live instance refused on an upgraded runner does not start. Nothing on the runner manages its positions or orders until it is redeployed, so close them at the venue yourself. The refusal is final for that deployment and does not spend its restart budget; republishing is the only way back.

Every change of engine version in the runner image has the same cost: all live strategies have to be republished against the new engine before the upgrade.

## Binance deployments that name no account

Every signed testnet and live deployment on Binance, spot and perpetual, must name its account in `nautilus_config.venue.binance_uid` ([Binance connector](/engines/binance#name-the-account)). Releases up to 0.8.0 do not check this. A later runner refuses a deployment without the UID when it starts it again after the upgrade. The refusal is final and is not retried, and going back to the earlier runner does not start that deployment again. A position it still has stays at Binance with nothing watching it. Before you upgrade, for each deployment without the UID:

1. Stop it. With `shutdown_position_policy: flatten` the stop closes its positions; with `preserve`, the default, close them yourself.
2. At Binance, confirm that the account has no position and no open order left, stops included.
3. Upgrade the runner.
4. Issue the deployment again with the UID.

## Spot deployments on testnet

On testnet a strategy that brings another version of the strategy toolkit still runs, with a warning. The runner's [rules for spot accounts](/operator-guide/troubleshooting#spot-coins-without-a-position) cover the toolkit's own emergency close only when the toolkit is the one in the runner image. So upgrade spot deployments in this order:

1. Build the strategies against the toolkit of the target runner image.
2. Upgrade the runner together with them, or after them. Do not upgrade the runner first.

## Signed and offline input

Signed deployments continue to come from ARX. The local `deployment validate/publish` commands handle a distinct `OfflineDeploymentSpec`, only for sandbox/testnet. They do not validate or publish canonical signed deployment commands.

`identity standalone` is available for offline operation. Do not convert an enrolled identity by editing `runner.toml`; use a separate state root. Offline code-directory hashes and signed immutable release digests serve different contracts and are not interchangeable.

## Older state layouts

Older single-file venue vaults require deliberate per-key reprovisioning with `vault put`. Keep decrypted migration material in a protected local location, feed secrets through stdin, and remove temporary plaintext after verification. Do not overwrite a machine vault while migrating venue keys.

State uses `~/.arx`. Preserve each runner's metadata/vault binding and re-enroll if its old identity format is no longer accepted. Copying an old enrollment record alone does not create a valid current `runner.toml` and encrypted machine identity.

## Rollback

Restore a tested source/image revision with its matching dependencies. Check state-format and contract compatibility before reusing state written by a newer version. A previous binary does not necessarily understand a newer database or signed payload. Retain the backup and recorded evidence until recovery has been verified.

## Production and 1.0

Production requires independent deployed acceptance, not a local image check. A future 1.0 also requires the documented compatibility and support commitments, including an exercised support window. Local sandbox/testnet success cannot authorize production promotion.
