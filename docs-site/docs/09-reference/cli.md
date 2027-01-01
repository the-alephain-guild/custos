---
title: "CLI reference"
sidebar_position: 1
---

`arx-runner` is the runner's console interface. Use `uv run arx-runner` from the source checkout or `arx-runner` in an activated environment. `python -m custos` is retired. There is no HTTP administration API.

## Command map

| Command | Purpose |
|---|---|
| `enroll` | Obtain an ARX-attested machine identity |
| `credential verify/rotate/revoke` | Manage that enrolled credential |
| `control show/enter-reduce-only/release-reduce-only/reset-drawdown-peak/plan-restart` | Ask the running daemon what a deployment may do, or change it |
| `identity standalone` | Create a local unattested identity for offline work |
| `vault put/verify/list` | Store and inspect local exchange credentials |
| `nats bootstrap` | Provision owned offline streams with `--profile standalone` |
| `deployment validate/publish/schema` | Validate or publish `OfflineDeploymentSpec` (sandbox/testnet only), or print the spec version and schema it accepts |
| `nats-transport enroll/rotate/revoke/resume/verify` | Manage signed-lane transport authority |
| `platform-storage` | Initialize the host registry, register or check existing storage, or inspect publication records offline |
| `publish-capability` | Publish a signed capability revision using an enrolled identity |
| `release-policy generate-development-authority/issue` | Create local trust-policy material; development authorities are not production approval |
| `restart check` | Ask whether a restart of this runner would be admitted for live, before restarting it |
| `revocation-list check` | Before a new revocation list is mounted, judge it as a start would |
| `start` | Start the selected lane |
| `toolkit-identity check` | Before a live runner upgrade, check live release material against the target image |
| `health` | Read the local readiness document |

## Starting a runner

On a stopped, isolated Nautilus host, `start --account-review-only` runs the
account reader without starting trading. It requires `--enabled-mode live` alone
and the registered `--production-state-root`. Account review and execution cannot
run together. Use the ordinary deployment flow for automatic account checks.

Use `--reconcile` to consume signed deployment commands. This requires enrolled identity, capability and trust inputs, and at least one `--enabled-mode`. Repeat the latter for additional signed transport sessions. The Nautilus host allows one active node per event loop.

For a single mode with `--production-state-root`, the Nautilus host also accepts an explicit choice in place of `--reconcile`. Use `--deployment-subscription=transport` to establish transport only. After the safety policy is active, restart with `--deployment-subscription=signed` to request the same verified command path as `--reconcile`. Confirm the actual subscription in `health --json`. Neither choice grants trading permission.

Offline operation requires `--reconcile-strategy-id`, an existing local identity and `--nats-url`. It reads mode from the spec, uses `--offline-state` for its own database and reports under `--runner-label` (runner UUID by default). It rejects live. `--production-state-root` is for the signed lane and cannot select offline composition.

Experimental external-source intake on the signed sandbox/testnet lane requires all three `--external-source-*` options together, a running admitted Nautilus deployment, and a separate pre-provisioned NATS credential. It is off by default and unavailable in live or the offline lane. If source authorization or transport fails, new source entries stop while existing positions remain under local protection; check the runner's source-subscription fault log.

See [signed sandbox](/getting-started/first-sandbox-run), [standalone sandbox](/getting-started/standalone-sandbox) and [configuration](/reference/configuration).

## Managed host storage

Use `platform-storage check` to verify the existing local registration. A failed
check is a reason to inspect the original storage and its binding. Do not
initialize a replacement to bypass a failed check.

The installer uses `platform-storage initialize` for a new registry and
`platform-storage register` to bind an existing runner state directory.
`platform-storage publications` reads publication records from a stopped,
read-only copy of the registered state.

## Publishing a capability

`publish-capability` signs the manifest after adding the `runtime` the publishing process observes: `distribution`, `image_digest`, `source_revision`, `engine` and `engine_version`. Leave `runtime` out of the manifest; one that differs from the observed runtime is refused. In an image, set `CUSTOS_RUNTIME_IMAGE_DIGEST` to the release's index digest for both this command and `start`. From a source checkout, leave it unset: the runtime is `development`, which runs sandbox but never qualifies a runtime for live promotion. Both commands need the Nautilus extra installed, because the engine version comes from the installed package.

`start` refuses the signed lane when the capability receipt declares a different runtime from the one running. After changing the image or the engine, publish the capability again from the new runtime and restart. See [runtime identity](/operator-guide/production-preparation#runtime-identity).

### First image publication

For an enrolled testnet runner with no deployment yet, use `publish-capability --initial-onboarding TENANT RUNNER REVISION` instead of supplying a manifest. REVISION is the full image source commit. The image digest must be set as for regular publication. Use the default state filenames under one root. Do not combine this option with version or idempotency overrides.

This operation declares the opening release channel but no instance bindings or qualified account models. It fixes version 1 and uses stable operation identifiers if the process loses the response. An exact local receipt returns `state=existing` without another request. A mismatch stops the operation. Both results require separate confirmation of the backend restart and consumer readiness. Do not delete an existing receipt to request a new version.

Use `--existing-only` with `--initial-onboarding` for a read-only restart check. It refuses a missing receipt and never publishes. Both publication modes take the same exclusive directory lock. Wait for an in-progress publication to finish before retrying.

## First testnet transport

After confirming the backend restart, add `--initial-onboarding TENANT RUNNER` to `nats-transport enroll`. Supply the same HTTPS endpoint recorded at enrollment and the approved issue intent. This option requires the unbound first image capability with opening release support and the standard state paths. It does not apply to rotation, revocation, or live mode.

On interruption, repeat the same command. Only a pending initial issue with the same intent, tenant, runner and testnet mode can resume. A completed first generation returns local metadata with state `existing` without submitting the supplied intent. This is not evidence that a new intent was consumed. Confirm the current generation separately with the operator and run the read-only check below. The other success states are `issued` and `resumed`.

If the returned transport cannot support the declared opening channel, the original issue stays pending locally. Stop onboarding and ask the operator to reconcile the same intent with the service. Do not remove pending state or begin a second issue. A completed remote operation may need separate operator resolution before the same command can succeed.

## Checking local onboarding state

On a testnet image, add `--onboarding-readback` to `nats-transport verify` to compare the local identity, capability receipt, image runtime and active transport. Use the standard `runner.toml`, `vault/runner-machine.enc`, `runner-capability.json` and `vault/runner-nats-transport` under one state root. Keep the same image index digest setting used for publication.

Success prints one JSON line containing `tenant_id`, `runner_id`, `capability_version`, `enabled_mode` and `nats_credential_generation`. A mismatch or pending operation fails without a summary. This local check does not contact the control plane or start the runner. Compare the result with a separate control-plane readback before starting the runner.

## Controlling a running deployment

`control` talks to the running daemon over a local socket. Run it inside the runner's container, as the runner's own user. When the daemon is not running, nothing changes.

| Command | Effect |
|---|---|
| `control show` | Lists the running deployments: `new_exposure_refused_by` says what keeps each one from adding to its position, `reduce_only` names the takeover in force and `drawdown_stop` the stop in force |
| `control enter-reduce-only` | Stops the deployment from adding to its position. Closing orders and stops go on |
| `control release-reduce-only` | Ends that, or the reduce-only state that a takeover left. Refused while the account, the books and the engine disagree |
| `control reset-drawdown-peak` | Allows new entries again after the strategy's maximum drawdown stopped them. The account's present value becomes the new peak, so the whole drawdown may be lost once more |
| `control plan-restart` | Announces a restart for maintenance, so that it uses up none of the restarts a deployment may make. It stops nothing |

A successful `enter-reduce-only` blocks new exposure immediately. Check the venue for
outstanding orders when the command warns that cancellation is unconfirmed. An
order can fill before cancellation. Keep protective stops in place.

If `control show` lists `reduce_only` in `new_exposure_refused_by` but the
`reduce_only` record is null, the process is blocking new exposure without a
confirmed durable record. Check storage and signing. While the original command
is current, the daemon retries the record every five seconds. This does not
repeat venue requests. Check the record again before restarting. If another
command replaced the original, review the new state and request a hold again
if needed. A new hold during an account check interrupts a pending release.

Before `release-reduce-only`, look at the venue: the position's stop has to be there. Once released, the strategy may add to the position.

`release-reduce-only` and `reset-drawdown-peak` name the generation and the event they answer to, as `control show` gives them. A command prepared for an earlier event is refused. Every change is recorded with `--operator` and `--reason` and reported in a signed fact. `--operator` is attribution, not authentication: whoever can run a command in the container can use it.

If only the trading engine restarts, the daemon keeps the local hold for the same
deployment. A hold requested while the engine is restarting also applies before
the strategy can send an order. A new daemon cannot recover an in-memory hold.
While the hold lacks a confirmed record, `control plan-restart` refuses a new
maintenance announcement. It cannot prevent an external shutdown or a crash.

An announced restart is used up by the next start within 12 hours, and a generation may have three. The announcement is refused when `restart check` would not pass, or when a deployment could not be taken over again.

| Exit code | Meaning |
|---|---|
| `0` | Done; the answer is on standard output as JSON |
| `1` | Nothing was changed; the reason is on standard error |
| `2` | The answer did not arrive, so the change may have taken effect; look at `control show` before repeating it. Unusable arguments also exit with `2`, and change nothing |

## Checking before a restart

`restart check` answers whether a restart of this runner would be admitted for live. Run it in the runner's container, because the answer depends on its image, its environment and its mounts. It evaluates the [runtime approval](/operator-guide/production-preparation#runtime-approval) as the next start would, and requires the approval and the revocation list to be valid for at least another day. It writes nothing, reads no credential and does not reach the network.

```bash
arx-runner restart check --production-state-root <the runner's state root>
```

The other inputs default to the environment variables that `start` takes.

| Exit code | `outcome` | What to do |
|---|---|---|
| `0` | `usable` | A restart would be admitted |
| `3` | `revoked` | The mounted list names this image. Do not restart, and call a person |
| `4` | `unusable` | Do not restart. See to `reason_code` first |
| any other | none | The call itself failed. Treat it as `4` |

Output is one JSON line with the outcome, the reason, the image and source revision, the number of the revocation list and both expiry times. Diagnostics go to standard error. The check covers the approval only: it does not say whether the venue, the credentials or the account would let the deployment continue.
## Checking a revocation list before mounting it

`revocation-list check` answers whether a newly fetched [revocation list](/operator-guide/production-preparation#runtime-approval) may replace the mounted one. Run it in the runner's own image, as the container user, with everything mounted read-only. It judges the list with the code a start uses: the signature, the workflow and the kind of machine that signed it, its number, its age, and whether it names this image. It writes nothing, reads no credential and does not reach the network.

```bash
arx-runner revocation-list check \
  --list <new list> --bundle <its bundle> \
  --trusted-root <Sigstore trusted root> \
  --image-digest sha256:<approved digest> \
  --promotion-receipt <approval> --promotion-bundle <its bundle> \
  --production-state-root <the runner's state root>
```

The trusted root, the image digest, the approval and its bundle default to the environment variables that `start` takes for live. The list and its bundle are always named, so that the mounted pair is not checked by mistake. Without the approval and its bundle, only the image digest and the source commit are compared with the list, not the receipts.

The exit code says what to do:

| Exit code | `outcome` | Meaning |
|---|---|---|
| `0` | `usable` | Put the list in place |
| `3` | `revoked` | The list is genuine and names this image. Put it in place, so that the runner sees it, and call a person |
| `4` | `unusable` | Keep the mounted list and report `reason_code` |
| any other | none | The call itself failed. Treat it as `4` |

Output is one JSON line. Diagnostics go to standard error.

| Member | Content |
|---|---|
| `schema_version`, `check` | `1` and `revocation_list` |
| `outcome`, `reason_code`, `reason_class` | The result and why; `reason_code` is `null` for a usable list |
| `revocation_sequence`, `revocation_issued_at`, `revocation_expires_at` | The list, or `null` when it could not be verified |
| `highest_seen_sequence` | The highest number this runner has accepted; `0` when it has accepted none |
| `candidate_digest`, `source_revision` | The image the list was compared with |
| `checked_against` | The kinds of entry that were compared |
| `promotion_issue` | Why the receipts could not be compared, or `null`. The list is judged all the same, so report this one too |
| `checked_at` | When, in UTC |

A list with the number of the newest accepted one is usable; a lower number is refused. A state root that does not exist is refused, because it is a wrong mount rather than a runner that has seen no list.

## Checking live strategies before a runner upgrade

`toolkit-identity check` answers, before a live runner upgrade, whether each live instance would pass the toolkit and engine check on the target image. Run it inside the target image, with the release material mounted read-only. It reads only the files it is given and the image it runs in: it does not reach a venue, read a credential or write any state. The order of an upgrade is described in [upgrade paths](/release-governance/upgrade-paths#live-runner-upgrades).

Custos does not export this material yet. Request each live instance's release material from your deployment administrator; do not assemble it yourself. Material that does not come from the instance's actual release can pass the check and still say nothing about the instance.

Pass one `--material` file per live instance; repeat the option. Each file is a JSON object:

| Field | Required | Content |
|---|---|---|
| `deployment_instance_id` | yes | The instance the material belongs to |
| `release_bom_canonical_json` | yes | The release BOM of the instance's strategy release, as its canonical JSON text |
| `release_bom_digest` | yes | SHA-256 of that text, 64 lowercase hexadecimal digits |
| `testnet_qualification` | no | An object with `runtime_image_digest` and `engine_version`: the image and engine the instance's live promotion qualified on |

The BOM is checked against its digest before it is read; a BOM that does not match, or that lacks its toolkit or engine record, is reported as unreadable. `testnet_qualification` is a hint only: the check says whether it names the target image and engine. An instance that is already running is not promoted again when the runner restarts, but a strategy republished for the new image is, and its testnet qualification then has to come from the target image.

The other options are the target image's runtime approval, the seven inputs `start` takes for live and the same `--production-state-root` (see [production preparation](/operator-guide/production-preparation#runtime-approval)). The check fails as a whole unless a start of the image named by `--runtime-image-digest` would open live with them. It only reads the state root.

Output is one JSON line per instance, then one line with the overall result. An instance line carries `deployment_instance_id`, `state` (`consistent`, `differs`, `runtime_source_build` or `build_unreadable`), `mismatches`, `refusal_reason` (the reason live would give, or `null`), the build's toolkit digest prefix (`build_toolkit_manifest`) and engine version (`build_engine_version`), the image's toolkit version and engine version (`runtime_engine_version`), and `qualification_image_is_target` and `qualification_engine_is_target` (`null` when the material carries no qualification). The overall line carries `overall` (`pass` or `fail`), `instances`, `not_consistent`, `image_admitted`, `admission_error` (the reason code of the refusal, or `null`), `target_image_digest` and the image's toolkit and engine versions. Diagnostics, such as why the image's toolkit identity is not trusted, go to standard error.

| Exit code | Meaning |
|---|---|
| `0` | Every instance is consistent and the image is approved |
| `1` | At least one instance needs handling, or the image is not approved |
| `2` | A material file cannot be read, is not a JSON object, or names no instance |

`pass` means only that the toolkit and engine check will pass for the material given. It does not show that the material is the instance's current release, that the list of instances is complete, or that the instance's other deployment checks will pass.

## Provisioning notes

- `vault put` requires exactly one secret input method. Prefer `--api-secret-stdin`; command-line secrets can appear in process listings/history.
- `--scope-digest` binds signed-lane credential scope. Offline specs reference a local key id and derive their host scope separately.
- `deployment --mode` asserts the spec mode; it does not convert it. `--strategy-dir` binds/checks a directory digest in memory without rewriting the spec file.
- `credential rotate/revoke` require `--reason`. Standalone identities cannot use these remote lifecycle operations.
- Release trust-policy issuance requires the expected authority key and Sigstore identity/root. See [deployment](/operator-guide/deployment).

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Command succeeded; `health` predicate passed |
| `1` | Operation failed or health is not ready |
| `2` | Parser usage error or retired entry point |

## Parser reference

The following tables are generated from the actual parser. Defaults are shown with optional environment overrides cleared. Paths use `~` for the current user's home. Runtime checks can impose additional requirements, such as signed-lane `--enabled-mode`; inspect the command-specific help and the guides above.

<!-- generated:cli -->

### breaker

### breaker status

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--deployment-instance-id` | required | — | — |
| `--runner-fact-outbox` | optional | `~/.arx/state/runner-fact-outbox.db` | — |
| `--json` | optional | `False` | — |

### breaker clear

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--deployment-instance-id` | required | — | — |
| `--runner-fact-outbox` | optional | `~/.arx/state/runner-fact-outbox.db` | — |
| `--operator` | required | — | — |
| `--reason` | required | — | — |

### control

### control show

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-fact-outbox` | optional | `~/.arx/state/runner-fact-outbox.db` | — |

### control enter-reduce-only

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--deployment-instance-id` | required | — | — |
| `--operator` | required | — | — |
| `--reason` | required | — | — |
| `--runner-fact-outbox` | optional | `~/.arx/state/runner-fact-outbox.db` | — |

### control release-reduce-only

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--deployment-instance-id` | required | — | — |
| `--generation` | required | — | — |
| `--takeover-id` | required | — | — |
| `--operator` | required | — | — |
| `--reason` | required | — | — |
| `--runner-fact-outbox` | optional | `~/.arx/state/runner-fact-outbox.db` | — |

### control reset-drawdown-peak

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--deployment-instance-id` | required | — | — |
| `--generation` | required | — | — |
| `--stopped-at` | required | — | — |
| `--operator` | required | — | — |
| `--reason` | required | — | — |
| `--runner-fact-outbox` | optional | `~/.arx/state/runner-fact-outbox.db` | — |

### control plan-restart

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--cause` | required | — | `host_maintenance` |
| `--operator` | required | — | — |
| `--reason` | required | — | — |
| `--runner-fact-outbox` | optional | `~/.arx/state/runner-fact-outbox.db` | — |

### credential

### credential verify

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |

### credential rotate

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--reason` | required | — | — |
| `--age-recipient` | optional | — | — |

### credential revoke

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--reason` | required | — | — |
| `--authority-path` | optional | `~/.arx/runner-capability.json` | — |
| `--ready-file` | optional | `~/.arx/state/runner-ready.json` | — |

### deployment

### deployment validate

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--spec-file` | required | — | — |
| `--strategy-dir` | optional | — | — |
| `--mode` | optional | — | — |

### deployment publish

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--spec-file` | required | — | — |
| `--tenant-id` | required | — | — |
| `--strategy-id` | required | — | — |
| `--nats-url` | optional | `nats://localhost:4222` | — |
| `--strategy-dir` | optional | — | — |
| `--mode` | optional | — | — |

### deployment schema

### enroll

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--token-file` | required | — | — |
| `--backend` | required | — | — |
| `--tenant-id` | required | — | — |
| `--runner-id` | required | — | — |
| `--agent-version` | optional | — | — |
| `--trading-mode` | optional | — | `testnet`, `live` |
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--machine-vault` | optional | `~/.arx/vault/runner-machine.enc` | — |
| `--age-recipient` | optional | — | — |

### platform-storage

### publish-capability

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--trading-mode` | optional | — | `testnet`, `live` |
| `--manifest` | one in group | — | — |
| `--initial-onboarding` | one in group | — | — |
| `--existing-only` | optional | `False` | — |
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--authority-path` | optional | `~/.arx/runner-capability.json` | — |
| `--idempotency-key` | optional | — | — |
| `--capability-version-id` | optional | — | — |
| `--capability-version` | optional | — | — |

### release-policy

### release-policy generate-development-authority

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--private-key-output` | required | — | — |
| `--public-key-output` | required | — | — |
| `--receipt-output` | required | — | — |

### release-policy issue

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--authority-private-key` | required | — | — |
| `--authority-public-key` | required | — | — |
| `--sigstore-trusted-root` | required | — | — |
| `--policy-id` | required | — | — |
| `--version` | required | — | — |
| `--not-before` | required | — | — |
| `--expires-at` | required | — | — |
| `--issuer` | required | — | —; repeatable |
| `--workflow-identity` | required | — | —; repeatable |
| `--source-repository` | required | — | —; repeatable |
| `--envelope-output` | required | — | — |
| `--receipt-output` | required | — | — |
| `--environment-output` | required | — | — |

### restart

### restart check

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--production-state-root` | required | — | — |
| `--runner-capability` | optional | — | — |
| `--runtime-promotion-receipt` | optional | — | — |
| `--runtime-promotion-bundle` | optional | — | — |
| `--runtime-sigstore-trusted-root` | optional | — | — |
| `--runtime-image-digest` | optional | — | — |
| `--runtime-source-revision` | optional | — | — |
| `--runtime-revocation-list` | optional | — | — |
| `--runtime-revocation-bundle` | optional | — | — |

### revocation-list

### revocation-list check

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--list` | required | — | — |
| `--bundle` | required | — | — |
| `--production-state-root` | required | — | — |
| `--trusted-root` | optional | — | — |
| `--image-digest` | optional | — | — |
| `--promotion-receipt` | optional | — | — |
| `--promotion-bundle` | optional | — | — |

### health

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--ready-file` | optional | `~/.arx/state/runner-ready.json` | — |
| `--json` | optional | `False` | — |

### identity

### identity standalone

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--tenant-id` | required | — | — |
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--machine-vault` | optional | `~/.arx/vault/runner-machine.enc` | — |
| `--age-recipient` | optional | — | — |
| `--valid-days` | optional | `365` | — |

### local

### local prepare

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--strategy-wheel` | required | — | — |
| `--strategy-manifest` | required | — | — |
| `--release-bom` | required | — | — |
| `--effective-config` | required | — | — |
| `--toolkit-identity` | optional | `/usr/local/share/custos/toolkit-identity.json` | — |

### local authorize

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--authorization-epoch` | required | — | — |
| `--not-before-utc` | optional | — | — |
| `--expires-at-utc` | required | — | — |
| `--exit-until-utc` | required | — | — |

### local authorize-handoff

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--authorization-epoch` | required | — | — |
| `--transfer-id` | required | — | — |
| `--target-run-id` | required | — | — |
| `--target-descriptor-sha256` | required | — | — |

### local simulation-init

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--state-root` | required | — | — |

### local start

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--strategy-wheel` | required | — | — |
| `--strategy-manifest` | required | — | — |
| `--release-bom` | required | — | — |
| `--effective-config` | required | — | — |
| `--toolkit-identity` | optional | `/usr/local/share/custos/toolkit-identity.json` | — |
| `--state-root` | required | — | — |
| `--permit` | required | — | — |
| `--operator-public-key` | required | — | — |
| `--simulation-session-file` | required | — | — |
| `--operator-id` | required | — | — |
| `--simulation-origin` | required | — | — |

### local production-status

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |

### local production-handoff-check

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--chain-check` | optional | `False` | — |

### local production-handoff-verify-flat

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--permit` | required | — | — |

### local production-handoff-export

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--permit` | required | — | — |

### local production-handoff-verify-prepared

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--permit` | required | — | — |
| `--prepared-receipt` | required | — | — |

### local production-handoff-commit

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--permit` | required | — | — |
| `--prepared-receipt` | required | — | — |

### local production-handoff-export-commit

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--permit` | required | — | — |

### local production-handoff-export-opening

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--permit` | required | — | — |

### local production-handoff-export-return-source

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--deployment-instance-id` | required | — | — |

### local production-handoff-return-commit

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--permit` | required | — | — |
| `--return-authorization` | required | — | — |

### local production-preflight

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--strategy-wheel` | required | — | — |
| `--strategy-manifest` | required | — | — |
| `--release-bom` | required | — | — |
| `--effective-config` | required | — | — |
| `--permit` | required | — | — |

### local production-start

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--run-manifest` | required | — | — |
| `--strategy-wheel` | required | — | — |
| `--strategy-manifest` | required | — | — |
| `--release-bom` | required | — | — |
| `--effective-config` | required | — | — |
| `--permit` | required | — | — |

### local cex-seal

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--credential-id` | required | — | — |
| `--connector` | required | — | `okx_perpetual`, `binance_perpetual` |
| `--pair` | required | — | — |
| `--region` | optional | `global` | `global`, `eea`, `us` |
| `--age-recipient` | required | — | — |
| `--sops` | required | — | — |
| `--output` | required | — | — |

### local cex-preflight

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--credential-id` | required | — | — |
| `--connector` | required | — | `okx_perpetual`, `binance_perpetual` |
| `--pair` | required | — | — |
| `--region` | optional | `global` | `global`, `eea`, `us` |
| `--initialize` | optional | `False` | — |
| `--watch` | optional | `False` | — |

### nats

### nats bootstrap

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--profile` | required | — | `standalone` |
| `--nats-url` | optional | `nats://localhost:4222` | — |
| `--tenant-id` | required | — | — |
| `--timeout-secs` | optional | `30.0` | — |

### nats-transport

### nats-transport enroll

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--machine-vault` | optional | — | — |
| `--transport-vault-dir` | optional | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | required | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | required | — | — |
| `--nats-ca` | optional | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | required | — | — |
| `--verification-timeout-secs` | optional | `30.0` | — |
| `--issuer-public-key` | optional | — | — |
| `--crucible-url` | required | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | required | — | — |
| `--operation-timeout-secs` | optional | `300.0` | — |
| `--age-recipient` | optional | — | — |
| `--initial-onboarding` | optional | — | — |

### nats-transport rotate

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--machine-vault` | optional | — | — |
| `--transport-vault-dir` | optional | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | required | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | required | — | — |
| `--nats-ca` | optional | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | required | — | — |
| `--verification-timeout-secs` | optional | `30.0` | — |
| `--issuer-public-key` | optional | — | — |
| `--crucible-url` | required | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | required | — | — |
| `--operation-timeout-secs` | optional | `300.0` | — |
| `--age-recipient` | optional | — | — |

### nats-transport revoke

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--machine-vault` | optional | — | — |
| `--transport-vault-dir` | optional | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | required | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | required | — | — |
| `--nats-ca` | optional | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | required | — | — |
| `--verification-timeout-secs` | optional | `30.0` | — |
| `--issuer-public-key` | optional | — | — |
| `--crucible-url` | required | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | required | — | — |
| `--operation-timeout-secs` | optional | `300.0` | — |
| `--age-recipient` | optional | — | — |

### nats-transport resume

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--machine-vault` | optional | — | — |
| `--transport-vault-dir` | optional | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | required | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | required | — | — |
| `--nats-ca` | optional | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | required | — | — |
| `--verification-timeout-secs` | optional | `30.0` | — |
| `--issuer-public-key` | optional | — | — |
| `--crucible-url` | required | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--operation-timeout-secs` | optional | `300.0` | — |
| `--age-recipient` | optional | — | — |

### nats-transport verify

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--machine-vault` | optional | — | — |
| `--transport-vault-dir` | optional | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | required | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | required | — | — |
| `--nats-ca` | optional | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | required | — | — |
| `--verification-timeout-secs` | optional | `30.0` | — |
| `--issuer-public-key` | optional | — | — |
| `--onboarding-readback` | optional | `False` | — |

### start

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--runner-toml` | optional | `~/.arx/runner.toml` | — |
| `--machine-vault` | optional | — | — |
| `--nats-transport-vault-dir` | optional | `~/.arx/vault/runner-nats-transport` | — |
| `--enabled-mode` | optional | — | `sandbox`, `testnet`, `live`; repeatable |
| `--development-local-nats-url` | optional | — | — |
| `--nats-sim-url` | optional | — | — |
| `--nats-sim-ca` | optional | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-sim-server-name` | optional | — | — |
| `--nats-sim-issuer-public-key` | optional | — | — |
| `--nats-live-url` | optional | — | — |
| `--nats-live-ca` | optional | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-live-server-name` | optional | — | — |
| `--nats-live-issuer-public-key` | optional | — | — |
| `--vault-dir` | optional | `~/.arx/vault` | — |
| `--account-review-only` | optional | `False` | — |
| `--reconcile` | optional | `False` | — |
| `--deployment-subscription` | optional | — | `transport`, `signed`; repeatable |
| `--reconcile-strategy-id` | optional | — | — |
| `--runner-label` | optional | — | — |
| `--nats-url` | optional | `nats://localhost:4222` | — |
| `--offline-state` | optional | `~/.arx/state/offline-lane.db` | — |
| `--crucible-domain-public-key` | optional | `~/.arx/crucible-domain-event.pub` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--crucible-domain-key-id` | optional | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--engine` | optional | `nautilus` | `nautilus`, `sandbox-sim` |
| `--ready-file` | optional | `~/.arx/state/runner-ready.json` | — |
| `--runner-capability` | optional | `~/.arx/runner-capability.json` | — |
| `--native-runtime-bundle` | optional | — | — |
| `--runner-fact-outbox` | optional | `~/.arx/state/runner-fact-outbox.db` | — |
| `--development-artifact-root` | optional | `~/.alephain/v1-team/strategy-artifacts` | — |
| `--development-producer-repository` | optional | `[]` | —; repeatable |
| `--artifact-quarantine-dir` | optional | `~/.arx/state/artifact-quarantine` | — |
| `--artifact-activation-dir` | optional | `~/.arx/state/artifact-activations` | — |
| `--artifact-cache-dir` | optional | `~/.arx/state/artifact-cache` | — |
| `--artifact-registry` | optional | `ghcr.io` | — |
| `--artifact-registry-username` | optional | — | — |
| `--artifact-release-policy-envelope` | optional | — | — |
| `--artifact-release-policy-key-id` | optional | — | — |
| `--artifact-release-policy-public-key` | optional | — | — |
| `--artifact-sigstore-trusted-root` | optional | — | — |
| `--runner-fact-snapshot-interval-secs` | optional | `10.0` | — |
| `--runner-fact-period-secs` | optional | `86400` | — |
| `--runner-fact-period-retry-secs` | optional | `30.0` | — |
| `--runtime-promotion-receipt` | optional | — | — |
| `--runtime-promotion-bundle` | optional | — | — |
| `--runtime-sigstore-trusted-root` | optional | — | — |
| `--runtime-image-digest` | optional | — | — |
| `--runtime-source-revision` | optional | — | — |
| `--production-state-root` | optional | — | — |
| `--external-source-instance-id` | optional | — | — |
| `--external-source-authorization` | optional | — | — |
| `--external-source-nats-credentials` | optional | — | — |

### toolkit-identity

### toolkit-identity check

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--material` | required | — | —; repeatable |
| `--runtime-image-digest` | required | — | — |
| `--runtime-source-revision` | required | — | — |
| `--runtime-promotion-receipt` | required | — | — |
| `--runtime-promotion-bundle` | required | — | — |
| `--runtime-sigstore-trusted-root` | required | — | — |
| `--runtime-revocation-list` | required | — | — |
| `--runtime-revocation-bundle` | required | — | — |
| `--production-state-root` | required | — | — |

### vault

### vault put

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--key-id` | required | — | — |
| `--tenant-id` | required | — | — |
| `--api-key` | required | — | — |
| `--api-passphrase-env` | optional | — | — |
| `--scope-digest` | required | — | — |
| `--api-secret-stdin` | one in group | `False` | — |
| `--api-secret-env` | one in group | — | — |
| `--api-secret` | one in group | — | — |
| `--age-recipient` | optional | — | — |
| `--permission-scope` | optional | `trade_no_withdraw` | `trade_no_withdraw` |
| `--vault-dir` | optional | `~/.arx/vault` | — |

### vault verify

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--key-id` | required | — | — |
| `--tenant-id` | required | — | — |
| `--vault-dir` | optional | `~/.arx/vault` | — |
| `--age-key-file` | optional | — | — |

### vault list

| Option | Requirement | Default | Choices / repetition |
|---|---|---|---|
| `--vault-dir` | optional | `~/.arx/vault` | — |

<!-- /generated:cli -->
