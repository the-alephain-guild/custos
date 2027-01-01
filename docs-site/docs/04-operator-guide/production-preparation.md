---
title: "Production preparation"
sidebar_position: 9
---

Live execution uses ARX signed deployment. Offline inputs cannot authorize it. Complete the same sequence for each exchange and product; spot acceptance does not cover perpetuals.

## Prepare the host

Use a Linux host with a supported `amd64` or `arm64` runtime image. Record the Ubuntu version, architecture, operator and recovery access. Synchronize the clock, allow the required exchange and TLS control-plane endpoints, and provision persistent storage for the encrypted vault, outbox and execution state. Keep trust material read-only and verify that the container user can read its own protected files.

A live runner reaches the control plane and downloads strategy artifacts only directly, and refuses to start while `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` or `NO_PROXY` is set. Give the host direct egress to the control plane; if Binance must be reached through a proxy, name it in `CUSTOS_VENUE_PROXY_URL` and put that proxy's egress address in the API key's IP allow-list. See [venue proxy](/reference/configuration#venue-proxy).

Install the exact image selected for acceptance and verify its release signature. Enroll the runner and provision exchange keys locally. Confirm withdrawal is disabled at the exchange. Validate testnet deployment, fills, cancellation, reconnect, restart recovery and account reconciliation before requesting live approval.

## Runtime identity

Every capability the runner publishes declares the runtime it runs: the image digest, the source revision recorded in that image, and the engine and engine version installed in it. `publish-capability` writes this from what the publishing process observes; do not write it into the manifest yourself. A manifest that already declares a different runtime is refused.

A container cannot see its own image digest, so pass it in the runner's environment as `CUSTOS_RUNTIME_IMAGE_DIGEST`: the multi-platform index digest of the release, `sha256:` followed by 64 lowercase hexadecimal digits, the same value on `amd64` and `arm64`. Set it for both `publish-capability` and `start`. An empty or malformed value is refused, and so is an image whose recorded source revision is not a commit, such as a local build. Omit the variable only when running from a source checkout.

Without the variable the runner declares a development runtime, with no image digest and no source revision. A development runtime can run sandbox, but ARX never counts testnet runs on it toward live promotion. Run testnet acceptance on the released image you intend to take live.

The signed lane starts only when its capability receipt declares the runtime running now. After you change the image or the engine, publish the capability again from the new runtime, then restart the runner; until then it refuses to start. Live also needs the capability to declare the approved image and revision; otherwise live stays closed.

## Runtime approval

### Waiting for a signed opening release {#opening-release}

A running process can observe and reconcile the account while orders are still
blocked. For a signed Binance perpetual deployment (`binance_perpetual`), the
runner checks the approved account, funding and current account state. It checks
the account again before accepting the signed release for this deployment.
An empty wallet, zero allocation or a different account prevents release. The
runner reports the result automatically. Operators do not need to move files.

- If the deployment is waiting, check the account, current reconciliation and
  runner connectivity. A restart or a strategy setting cannot grant permission.
  The runner needs its persistent state and opening checks to accept a live start.
- Until the release is confirmed, do not count on new orders, modifications or
  reduce-only closes. Cancellation still requires current deployment authority.
  A stop or pause supersedes the previous generation. Check open orders,
  positions and protective stops at the venue before changing hosts.
- Preserve the state directory and execution records. A restart must reconcile
  existing positions before it can resume. If the runner reports reduce-only
  operation, follow the authorized recovery procedure before increasing exposure.

This describes the signed Binance perpetual path. Check the supported venue,
account mode and stop policy for the exact build. Passing a testnet check does
not authorize live trading.

### Runtime verification inputs {#runtime-verification-inputs}

The deployment administrator provisions the following seven inputs for the
runner. For the first five, an explicit `start` option takes precedence over the
environment variable.

| Environment variable | Option | Purpose |
|---|---|---|
| `CUSTOS_RUNTIME_PROMOTION_RECEIPT` | `--runtime-promotion-receipt` | Signed approval document for the selected runtime; it carries both acceptances |
| `CUSTOS_RUNTIME_PROMOTION_BUNDLE` | `--runtime-promotion-bundle` | Signature and verification evidence for that document |
| `CUSTOS_RUNTIME_SIGSTORE_TRUSTED_ROOT` | `--runtime-sigstore-trusted-root` | Trusted verification roots provisioned by the operator |
| `CUSTOS_RUNTIME_ADMISSION_IMAGE_DIGEST` | `--runtime-image-digest` | Exact image digest selected by deployment configuration |
| `CUSTOS_RUNTIME_ADMISSION_SOURCE_REVISION` | `--runtime-source-revision` | Source revision recorded by that image |
| `CUSTOS_RUNTIME_REVOCATION_LIST` | none | The newest signed list of revoked approvals |
| `CUSTOS_RUNTIME_REVOCATION_BUNDLE` | none | Signature and verification evidence for that list |

`CUSTOS_RUNTIME_IMAGE_DIGEST` says what the runner is. It never stands in for the approved digest.

The runner also needs `--production-state-root`: it remembers there the highest number of a revocation list it has accepted, in `runtime-admission/revocation-sequence.json`, and refuses an older list.

Use release-provided verification roots; a downloaded document must not supply its own trust authority. Mount the files read-only and readable by the container user. Two rules follow from how they are read:

- Each one is a regular file. A symbolic link is refused.
- The runner reads the revocation list again while it runs. Mount its **directory**, not the single file, and replace the files inside it by renaming a new one into place, the bundle first. A single mounted file keeps showing the old content.

#### What a start decides

Before it reads any key, `start` writes one line to standard error: `custos-runtime-admission-v1` and a JSON object with `outcome` (`accepted`, `refused` or `absent`), `reason_code` and the expiry dates. When the published capability declares another image, or promises something else than what was approved, a second line with `"stage":"binding"` says so.

Anything but `accepted` closes live and nothing else. The runner starts, sandbox and testnet run, and live commands are refused. That holds without the inputs as well as with a missing file, an altered document, an unexpected signer or another image. A runner that serves live alone then reports unready.

An approval that was not accepted at the start stays closed until the runner is restarted.

#### While the runner runs

| Situation | An expired approval or list, or a list that cannot be read | A list that names this runtime |
|---|---|---|
| A live deployment that runs | Goes on | Goes on, and `runtime_admission_revoked` is reported: stop it yourself |
| It crashed and the runner restarts it | Restarts | Stays down and is quarantined |
| The runner itself was restarted | Refused | Refused |
| A new deployment, or a new generation | Refused | Refused |

There is one exception to the first row. When a new generation of a running deployment is refused, the running one is stopped first, by its shutdown policy, and is not started again. With `preserve` its position stays at the exchange with nobody to look after it. So do not send a new generation while the approval or the list is not valid.

A deployment refused this way is quarantined with the reason `live_admission_refused:<code>`. It is not tried again, also not after the files are put right: deploy it again. A revocation counts for as long as a list names the runtime, also after that list has expired.

So a runner restarted without valid files leaves its live deployments down, with whatever positions they hold. Keep the files current, and look at them before every planned restart.

- **Every day:** replace the revocation list. It lasts 72 hours. Judge the new one first with [`arx-runner revocation-list check`](/reference/cli#checking-a-revocation-list-before-mounting-it), in the runner's image.
- **Before the approval expires:** replace the approval and its bundle in the mounted directory. No restart is needed for it to count at the next start.
- **To see where you stand:** `arx-runner health --json` shows when the approval expires and whether a restart now would be refused, see [readiness](/operator-guide/readiness-health#runtime-approval).

Every five minutes the runner judges the mounted files as a start would. It reports these events in its log, and signs them for the live deployments that run:

| Event | What to do |
|---|---|
| `runtime_promotion_receipt_expiring` | Less than 72 hours left: replace the approval |
| `runtime_revocation_list_expiring` | Less than 24 hours left: replace the list |
| `runtime_admission_mounted_refused` | A restart now would close live; `reason_code` says why |
| `runtime_admission_revoked` | This runtime was revoked: stop its live deployments |
| `runtime_revocation_stale_hit` | The mounted list is older than one the runner knows, and names this runtime: mount the newest list |
| `runtime_revocation_check_unavailable` | A crashed deployment was restarted although the list could not be read |
| `revocation_state_write_failed` | The number of the list could not be saved: check the state root before a restart |

`revocation_state_unreadable` at a start means that the number file is damaged. Do not delete it: without it an old list would be accepted. Write `{"schema_version":1,"sequence":N}` in its place, where `N` is the number of the newest published list, then restart. While the runner runs it repairs the file itself.

Select `--enabled-mode live` only in the prepared signed configuration. This selects a transport session; it does not bypass approval. Per-deployment signed promotion, verified strategy material and an active runner risk policy remain mandatory. Runtime approval alone does not certify the whole production system.

## Exchange inputs

[SoDEX](/engines/sodex) requires an explicit wallet, account and settlement currency. [OKX](/engines/okx) requires its API passphrase, region and account settings. Perpetual configurations currently cover linear contracts. Keep unrelated manual trading and other strategies out of an acceptance account so account-level evidence can be reconciled to the intended deployment.


Spot base assets must be representable by the signed money contract. The current codes are `USD`, `USDT`, `USDC`, `BTC`, `ETH`, `VUSDC`, `VBTC` and `VETH`; the v-prefixed assets remain distinct. Unsupported spot assets are refused before node construction. Linear perpetual base symbols do not themselves represent collateral balances.

## First live acceptance

Record the approved account, symbols, strategy parameters, maximum order/total notional, loss threshold and stop procedure. Use these exact limits for a bounded first run, and verify venue orders, signed fills, fees, balances and positions through ARX. Include cancellation, disconnect and process restart. A health probe or a successful config build does not replace these checks.

Do not reuse sandbox or old-release acceptance as proof for a newly built image. Missing account evidence, truncated history or mismatched settlement units keeps reconciliation open. Liquidation, ADL and additional builder fees require explicit reconciliation support before those results can pass acceptance.
