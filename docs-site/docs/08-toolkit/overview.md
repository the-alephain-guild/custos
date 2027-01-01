---
title: "Strategy toolkit"
sidebar_position: 1
---

The toolkit defines the strategy execution ABI and the artifact metadata consumed by Custos. ARX supplies release selection and deployment intent; Custos verifies material before importing it.

## Packages

<!-- generated:packages -->

| Package | Source version | Python |
|---|---|---|
| `custos-strategy-toolkit` | `0.1.0` | `>=3.11` |
| `custos-strategy-toolkit-nautilus` | `0.1.0` | `>=3.12,<3.13` |

<!-- /generated:packages -->

The Nautilus package requires an exactly matching base toolkit version. Use [installation](/getting-started/installation) for supported platforms and dependency installation.

## Execution ABI

The entry-point group is `alephain.strategy_runtime.v1`. An adapter receives a verified `StrategyExecutionContext`; runtime addressing uses `deployment_instance_id`. Spec id, digest and generation retain provenance and ordering.

Effective configuration is parsed with finite `Decimal` numbers, duplicate keys rejected, containers recursively frozen, and `effective_config_digest` recomputed. Adapters must use that supplied configuration without loading different defaults or mutating it.

`sha256-canonical-json-v1` uses compact UTF-8, recursively sorted object keys, preserved array order and finite Decimal values. Use the contract vectors when implementing another encoder.

## Artifact boundary

`StrategyArtifactRefV1` describes pre-sign executable and manifest bytes, runtime artifacts, SBOM and contract schema. Detached attestation material, approvals, release selection and deployment state are outside that reference.

The runner resolves the complete release BOM through the authenticated release resolver. It verifies all members and detached evidence, quarantines downloads, activates an immutable root and imports only after verification. Artifact metadata cannot choose its own trust root. See [signing](/toolkit/artifact-signing) and [materialization](/toolkit/artifact-materialization).

## Toolkit and engine in the runner image

A strategy does not bring its own toolkit. It runs on the toolkit and engine installed in the runner image, so the image decides what a strategy's code is executed with.

An official release image installs only an authorized toolkit version. While the image is built, the identity of the installed toolkit is computed from its bytes and written to `/usr/local/share/custos/toolkit-identity.json`. At runtime the runner reads that file only as a regular file and cross-checks it against the installed package versions; a missing, unreadable or contradicted file counts as an unidentified toolkit. An image built from source has no such file.

Every strategy release records the toolkit and the engine version it was built against. Before a strategy is activated, the runner compares that record with the image:

| Mode | Toolkit or engine differs, or cannot be established |
|---|---|
| Live | The deployment is refused before any strategy code is imported or constructed |
| Testnet and sandbox | The deployment proceeds; the runner writes a local warning and signs one runtime log, component `custos.runtime`, message `runtime_toolkit_differs`, for each deployment, including the recovery deployment after a runner restart |

The runner keeps asking to sign that log until it is recorded; if it is still unsigned when the deployment stops, a local error records it instead; see [troubleshooting](/operator-guide/troubleshooting) before concluding that it was lost. The warning comes from the Nautilus host. The `sandbox-sim` engine loads no strategy code, so it neither checks nor warns. A development snapshot used in sandbox is compared through the exact toolkit and engine pins in its wheel metadata.

Before upgrading the runner image or its engine, republish every live strategy against the new image's toolkit and engine, or it will be refused after the upgrade. [Upgrade paths](/release-governance/upgrade-paths#live-runner-upgrades) gives the order and the pre-upgrade check.

## Stops

`risk.trade.sl_tp_mode` decides how a position is protected. In `exchange` and `hybrid` the toolkit rests a stop at the exchange that it prices from the configuration, in `native_trailing` the exchange trails it, and in `tick` there is no stop loss. In `strategy` your strategy sets the prices itself; see [strategy-priced stops](/toolkit/strategy-priced-stops). What the toolkit does by itself about stops, take-profits and risk limits is in [stops, profits and risk limits](/toolkit/stops-and-limits).

## Reversing a position

When a strategy signals an entry against its open position, the toolkit closes that position with a reduce-only market order and sends the entry as soon as the close has filled, without waiting for the next bar or another signal. The stop of the old position rests until the position is closed.

- **A reversal is two orders,** also when `order_type` is `limit`: the close always trades at the market and pays the taker fee.
- **The entry is sent only when nothing is left to close.** It is dropped when the close fills in part or is refused, and it waits while the exchange has not answered the close.
- **The signal is good for 30 seconds from when it was acted on,** or until its own `max_lag` runs out, if that is sooner. A market order normally fills within a second. After 30 seconds without an answer the runner no longer counts on an order, and the price behind the signal is gone.
- **The account can stay flat.** Risk limits, filters and a hold on new orders are checked again after the close. What is known to refuse the entry beforehand leaves the old position and its stop alone.
- **After a restart** nothing is opened on a signal from before it.

A backtest runs the same code. Results change for a strategy that reversed directly with limit entries. In our tests with market entries on the simulated exchange, the position and the balance were the same as with one order. A strategy that exits first and enters later is not affected, and `sl_tp_mode: strategy` still refuses such an entry.

## Development checks

`make toolkit-typecheck` checks the base and Nautilus packages. Run the relevant contract tests when changing strategy integration, and use matching toolkit package versions.

Production use is not yet enabled. See [release status](/release-governance/release-status) for supported workflows and limitations.
