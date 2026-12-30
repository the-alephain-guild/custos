# Changelog

All notable changes to `custos-runner` are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The complete versioning contract — what is allowed and forbidden per MAJOR /
MINOR / PATCH bump, the LTS window, the security patch SLA and the key-rotation
protocol — is published at
[SemVer and LTS](https://custos.alephain.com/release-governance/semver-lts) and
[upgrade paths](https://custos.alephain.com/release-governance/upgrade-paths).

## [Unreleased]

## [0.9.0] - Unreleased

The source targets `publish-strategy-release.yml@v0.9.0` and NautilusTrader
`2.0.0rc5+sodex.3`. The local build uses toolkit `0.1.0rc12` for rehearsal.
Before publishing, verify the registered toolkit against this source and
use the image digest from that release. Do not reuse the 0.8.0 image.
A local version string alone grants no deployment authority.

- Live startup requires an explicit production state root. On an isolated
  node, `--account-review-only` checks the stopped account without starting
  execution. A successful check temporarily blocks trading restarts.
- Confirm the exchange account UID and review the shutdown policy for each
  existing deployment before the upgrade. Retained positions require
  independent protection and reconciliation.

- A Binance USD-M node with a tracked USDT wallet records the net transfer
  of a closed period in the same signed outbox transaction as the ledger.
  The platform uses the observed margin equity to adjust its drawdown peak.
  When the transfer has no verified basis the node reports it without a ratio.
  This does not reset a tripped breaker or alter the strategy's own risk limits.

- A single-mode production node can select transport only or signed command
  consumption with `--deployment-subscription`. Existing invocations keep their behavior.

The RunnerFact batch contract moves to revision 6 and the strategy signal fact
gets its own contract, `alephain.custos.strategy_signal.v1`, at revision 3. The
contract changes leave the runner as it was: it does not sign the new facts or
fields yet, every capability published today keeps loading, and a signal signs
the bytes it signed before. Revisions 4 and 5 are in the revision index but were
never released; revision 6 keeps their wire shape and replaces their vectors and
sequences.

A strategy can now price the stops it rests at the exchange, and the runner keeps
what it knows of them over a restart. What a stop of an instance confirms has
become stricter for every strategy. Read these before upgrading:

- The runner's state root and every directory above it are checked for every
  strategy built on the new toolkit, on testnet and live, whichever stop mode it
  uses. One that others can write to stops the deployment (see Changed).
- A stop that did not close the position is no longer recorded as applied, and a
  `preserve` stop in a mode that rests stops at the exchange is not applied until
  they cover what it keeps (see Changed). Plan to look at the exchange after a stop.
- `sl_tp_mode: strategy` is deployed on testnet and live only where a close with
  its stops resting was measured; today that is `binance_perpetual` in one-way
  mode on testnet. Live and other exchanges refuse the deployment (see Changed).
- `sl_tp_mode: strategy` is new and in no earlier release. A stop placed by a
  development build of it under the earlier order id format is not recognised:
  the instrument is quarantined at the next start, and its position has to be
  closed. Close such positions before moving to this version.

### Added

- **`risk.trade.unprotected_close_after`** closes a position that has been without its stop at
  the exchange for that many seconds. It is 0, never, by default, and otherwise at least 60.
- **`strategy.unprotected_positions()`** lists what no stop at the exchange covers, since when,
  how often it was tried and why.
- **Cash flows of a `binance_perpetual` account are reported.** The runner compares the USDⓈ-M
  wallet balance with the account's income once a minute and at each ledger period close,
  and reports every transfer with where the money came from or went to. A period says that
  its cash flows are complete only when every change of the balance is explained. A
  difference that lasts five minutes, and an income row the runner cannot report, are
  written to the signed runtime log. Demo Trading has no transfer history, so a period with
  a transfer is not complete there. This was tested against simulated answers, not yet
  against a real account. See [the Binance connector](https://custos.alephain.com/engines/binance).
- **A new testnet or live deployment on `binance_perpetual` can prove its account before it
  opens a position.** The runner reads the whole USDⓈ-M account twice around one exchange
  clock reading and reports it in the opening inventory, for the control plane to decide on.
  The account must be in one-way and single-asset mode, hold USDT only and have no position
  and no order. After a restart the runner reads it again to show that it is still the same
  account; a position is allowed then. The RunnerFact batch contract moves to revision 11
  and the opening release command to revision 3 for it. This was tested against simulated
  answers, not yet against a real account. Binance spot has no such reading.
- **A runner reports which safety policy it works under.** Every running deployment signs
  a runtime log fact when the runner accepts, passes over or refuses a policy, and one for
  the policy in use after it starts. The component is `custos.safety_policy` and the
  message `runner_safety_policy_reported`. The structured fields name the outcome, the
  reason code, the policy that arrived and the policy in use. A message delivered again is
  reported once. A trading mode with no running deployment reports nothing until one starts.
- **A released Binance perpetual deployment goes on with its position after a restart.**
  Before its engine starts again, on testnet and live, the runner compares the account with
  its own books and books the fills it missed. Once the engine runs, the engine's position
  is compared as well, and nothing leaves the runner until all three agree. The deployment
  then only reduces its position until a person lets it add again. Any other difference
  refuses the start for good and leaves the position and its stops at the exchange. This was
  tested against simulated answers, not yet against a real account. See the
  [Binance connector](https://custos.alephain.com/engines/binance#after-a-restart).
- **`arx-runner control` speaks to the running daemon over a local socket.** `show` lists the
  running deployments and what keeps each one from adding to its position.
  `enter-reduce-only` and `release-reduce-only` start and end the reduce-only state.
  `reset-drawdown-peak` ends a stop at the strategy's maximum drawdown. `plan-restart`
  announces a restart for maintenance, so that it uses up none of a deployment's restarts.
  Every change is signed with who asked for it and why. The name is attribution, not
  authentication: whoever can run a command in the container can use it.
- **`arx-runner restart check` says whether a restart would be admitted for live** before the
  runner is restarted. It writes nothing and answers with one JSON line and an exit code.
- **Signed reports of what a person has to look at.** The runner signs a log fact when the
  order gate starts to refuse orders that add to a position and when it stops, and when a
  position has no stop at the exchange and when it has one again. The second needs a
  strategy that can say so.
- **Contracts for admitting a runtime image to live.**
  Five documents under `docs/gateway-contract/v1/`: the candidate declaration and
  the revocation list, both at version 1, and version 2 of the two runtime
  acceptances and of the promotion that joins them. An acceptance now states when
  it expires, what was read from the registry, who approved it, and who signed it.
  The promotion carries both acceptances with their signature bundles, so that
  each can be verified again when the runner starts. A GitHub workflow identity signs
  each document. The deployed acceptance can also name a team key as its signer. No
  team key is trusted yet: such a document is well formed and always refused, with
  `issuer_profile_not_trusted`. The runtime's own acceptance and the promotion can only
  come from a machine hosted by GitHub. These contracts verify no signature and look for
  no file; the code that loads the documents has to.
  `runtime-admission-vectors-v1.json` holds 168 shared cases, 1011 single changes that
  must each be refused, and every reason code.
- **The runtime tests its own published image and signs what it found.**
  `acceptance/runtime/` runs one image, by digest, through 25 scenarios against a real
  broker and a control-plane stub, without importing the runner. The acceptance workflow
  checks the source and the build signature, hashes every layer of both platforms, runs
  all scenarios on amd64 and arm64, waits for an approval and signs a receipt that is
  written from the result files. A failed, missing or unfinished scenario leaves no
  receipt. See `acceptance/README.md`.
- **Promotion from two signed acceptances.** The promotion
  workflow takes one input, the image digest. It verifies the deployed acceptance and the
  runtime's own acceptance, waits for an approval, observes the published image before and
  after it, and signs a promotion that carries both acceptances. The approval policy is a
  file on main that only grows, and a looser version waits for a cooling period.
- **Signed list of revoked runtime admissions.**
  `docs/authority/runtime-admission/revocations.json` holds the entries, and none is
  revoked today. A workflow signs and publishes the list every day and whenever it is
  started by hand. A list is valid for 72 hours. See `docs/authority/runtime-revocation-list.md`.
- **The runner says what it decided about live.** `start` writes one line to standard
  error before it reads any key, with the outcome, the reason code and the expiry dates.
  The readiness file has three new fields, `live_admission`, `promotion_expires_at` and
  `runtime_admission`. While it runs, the runner judges the mounted files every five
  minutes and reports an approval with less than 72 hours left, a list with less than 24
  hours left, files that a restart would refuse, and a runtime that was revoked.
- **Payout-account fact contract, `alephain.custos.payout_account_fact_batch.v1`,
  revision 1.** A separate signed contract for a payout observer that belongs to
  no deployment: one batch per payout account, one window fact per observation
  window, with the reserve sub-account's flows and balances and the master
  account's payout flows inside a fixed collection boundary. It has its own
  signing domain `CRUCIBLE-PAYOUT-ACCOUNT-FACT-BATCH-V1\0`, subject
  `crucible.payout_account.fact.v1.{tenant}.{mode}` and stream key
  `tenant:mode:account_id:key_id`. Schema, golden batch, signing-preimage
  vector, conformance vectors and sequences, and an asset index are generated by
  `scripts/generate_payout_account_fact_contract.py`. The revision is revisable:
  the asset index lists the fields that wait on venue verifications, alignment
  with the payout service or venue documentation. The master balance check
  carries both bounds whenever it is evaluated: below the pass-through amount
  and above it by more than the idle cap. The list the consumer hands the
  observer each window is part of the contract, published under the companion
  id `alephain.custos.payout_account_collection_list.v1`, revision 1: the
  refunds of reversed payouts to collect, each with the payout it reverses and
  that payout's venue instant; the intent payout amount of each funding
  transfer whose payout is an untagged Pay outflow; and the pass-through
  amounts with their cutoff and the idle cap the balance check uses. The
  observer decodes the list as strictly as a consumer decodes a batch; the list
  is not signed under this contract, since the consumer's signed read interface
  carries it. No field of either waits on a decision.
  The runner does not produce these facts and no collector exists yet.
  The decoder checks schema patterns with JSON Schema's own end-of-input `$`
  (Python's `$` also accepts one trailing newline), settles a decimal whose
  exponent alone is out of range without building the number, refuses a
  non-list `flows` or balance list as a schema violation instead of failing,
  and parses a watermark on an incomplete side too. Counter-vectors cover each.
- **Order events and fill corrections in RunnerFact V1.** Two optional fact
  kinds join the closed union. `RunnerOrderEventFact.v1` records an order's life
  one engine event at a time (initialized, submitted, updated, rejected, denied,
  refused, canceled, expired, the three refused or rejected amendments and
  cancellations, and fill_voided), with which fields each event carries fixed in
  the schema. `RunnerFillCorrectionFact.v1` reverses part of a settlement fill
  this instance signed and the engine has since voided; it carries the same
  `source_event_id`, quantities and commission as the matching `fill_voided`
  event. A capability declares them with two new optional flags,
  `reconciliation.order_lineage = "v1"` and `settlement.fill_correction = "v1"`,
  offered only on the current shape; the canonical capability manifest declares
  neither, so a deployment opts in. Every native quantity comes with its
  multiplier and an exact base-asset quantity.
- **`runner-fact-lineage-golden-v1.json`** signs one order through its life,
  with a fill void and its correction, under a capability that declares both
  flags.
- **`runner-fact-batch-v1.sequences.json`** publishes sequences of batches with
  the state a consumer's fold must reach after each step: cumulative voids,
  repeated and refused versions, a reopen on an open and on a voided order, a
  void without a local fill, refused amendments with the quantity and price
  they keep, prices on an update, and fill corrections of a settled fill with
  the quantity and commission each one takes off it.
- **Refusal classes and stages are defined in the vector file.** Each error
  class has a one-line definition, and a third stage, `admission`, comes after
  decoding and before the batch is taken in, for the checks that need the
  capability record: a kind the capability does not declare is refused there,
  not while decoding, with one vector for each of the two new kinds.
- **The field matrix is covered cell by cell.** Every field an order event must
  not carry, and every field it must, has its own vector, base quantities
  included. A forbidden field that the schema only takes together with another
  (a native quantity and its base quantity, a requested quantity with its
  multiplier, a commission with its currency) comes with all of them, so the
  vector is refused for the event's column alone.
- **The revision index fingerprints the sequences.** A changed sequence file
  under an unchanged revision now fails the revision rule, as a changed vector
  file does.
- **Capability shape vectors.** The vector file lists all sixteen combinations
  of the four optional capability flags with the verdict both sides give.
- **The strategy signal contract.** `strategy_signal_fact_v1.schema.json`, a
  golden signal and `strategy-signal-fact-v1.vectors.json` publish the payload
  the runner signs. Revision 1 is the payload as it was; revision 2 adds optional
  decision fields: the signal's identity and event (decided, withdrawn or
  closed), its action and its target as a quantity or a notional, the old
  position a reversal closes, the arrival price, a reason code with up to
  sixteen numeric reason fields, a validity end, the signal it supersedes and
  the venue's minimum quantity and notional at the decision. A decision field
  without a value is left out, never written as null, so a signal without them
  signs the revision 1 bytes. Revision 3 changes no bytes a runner signs: the
  schema's list of signed fields now names the decision fields too, and states
  that every member but `signature` is signed. Revision 2 listed only the fields
  of revision 1, so a consumer verifying from that list would refuse a valid
  decided signal.
- **A strategy can price its own stops: `risk.trade.sl_tp_mode: strategy`.** One
  stop covers the whole position, and the strategy may add stops for parts of it,
  each at its own price for the quantity its own entries filled. A stop may be
  tightened, loosened only with a stated reason, and never placed further from the
  average entry than `max_loss_pct`. A price the market has already passed takes
  the quantity out at the market. The mode needs a perpetual connector that can
  hold a stop order, and on testnet and live an exchange where a close with its
  stops resting was measured (see Changed). See
  [strategy-priced stops](https://custos.alephain.com/toolkit/strategy-priced-stops).
  - A resting stop is moved by placing the new one before cancelling the old one,
    and only where that was shown to be safe. **Today that is `binance_perpetual`
    with a margin account in one-way mode, in a backtest and on testnet. On live a
    request to move a resting stop is refused, and the stop stays where it was
    first placed.** The testnet entry was measured on 2026-12-22 on Binance's USD-M
    futures demo exchange, where testnet deployments trade; nothing has been
    measured on the production exchange yet. On
    testnet a move also needs the runner's state root, so the offline lane refuses
    it too.
  - A backtest has to declare itself with `declare_run_environment` before it
    starts, or no stop moves in it either.
- **Stops are recognised after a restart.** On testnet and live the runner gives
  each deployment instance a directory under its state root, and the toolkit keeps
  a file of the positions, stops and prices there. At the next start each
  instrument is compared with it. If everything is as recorded the strategy goes on;
  a difference quarantines the instrument: its stops stay, what they do not cover
  gets another stop, and the strategy decides nothing until the position is closed.
  A part stop that filled while the runner was down is such a difference. How to
  recognise and end a quarantine is in the operator guide,
  [strategy-priced stops in operation](https://custos.alephain.com/operator-guide/strategy-priced-stops).
  - A run without a state root, the offline lane included, has no such file. A
    position or a stop it finds at a testnet start is quarantined for that run.
  - Only `binance_perpetual` is known to fail its start when it could not read the
    account. At another exchange a position that closed while the runner was down
    stays quarantined for the rest of that deployment instance.
  - Whether a real Binance account returns the order id of a conditional stop
    unchanged after a restart has not been verified. If it does not, positions are
    quarantined.
- **A strategy says why it takes no decisions.** `block_reasons` names each reason
  and its instrument: an operator's pause, refused orders, a quarantine, or a
  file that cannot be written.
- **`arx-runner revocation-list check` judges a revocation list before it is mounted.** It
  runs in the runner's image, with the code a start uses, and writes nothing. One JSON line
  and the exit code say whether the host puts the list in place (0), puts it in place and
  calls a person because it names this image (3), or keeps the mounted one (4). See the
  [CLI reference](https://custos.alephain.com/reference/cli).

### Changed

- **Live opens for Binance perpetual deployments.** Every live deployment was refused at
  readiness before. One on `binance_perpetual` can now become ready, where the runtime is
  approved for live, its orders wait for a signed opening release and the runner keeps its
  state. Every other connector stays closed on live.
- **A new generation of a released Binance perpetual deployment is refused**, on testnet and
  live, with `live_takeover_refused:new_generation_unsupported`. As with every final refusal,
  the generation that runs is stopped under its shutdown policy first. Close the position and
  deploy a new instance to change the strategy, its parameters or the toolkit.
- **A `binance_perpetual` ledger names its account by its UID.** Balances, transfers and the
  valuation of a deployment that names `binance_uid` carry it as the sub-account. Until now
  they carried none.
- **Breaking: live needs seven signed inputs, checked again before every start.** The
  runner reads the promotion of version 2 with both acceptances, and the signed revocation
  list with its bundle, which come only from the environment. The other five inputs have
  environment variables too. `--production-state-root` is required with them. The version 1
  promotion is no longer read, and its schema is removed; none was ever issued. What to
  expect:
  - An approval that does not hold no longer ends the start. Live is closed, and sandbox and
    testnet run. A runner that serves live alone reports unready.
  - A new live deployment, a new generation, and the recovery after a restart of the runner
    are refused when the approval or the list has expired, is unreadable or names this
    runtime. The deployment is quarantined with `live_admission_refused:<code>` and is not
    tried again. **So restarting a runner without valid files leaves its live deployments
    down.** Check the files before every planned restart.
  - A live deployment that runs goes on through all of this. After a crash the runner
    restarts it unless its runtime was revoked. The exception is a new generation that is
    refused: the running one is stopped first, by its shutdown policy.
  - The list lasts 72 hours, so the host has to replace it daily. Mount the directory of the
    list, not the single file.
  - `toolkit-identity check` also requires `--runtime-revocation-list`,
    `--runtime-revocation-bundle` and `--production-state-root`.
  - The capability has to promise what was approved, next to declaring the approved image.
  See [production preparation](https://custos.alephain.com/operator-guide/production-preparation#runtime-approval).
- **Breaking: the maximum drawdown stops new positions until somebody resets the peak.** In a
  strategy built on the toolkit, `risk.global.max_drawdown` let entries out again as soon as the
  equity recovered, and a restart began with a new peak, no loss of the day and no losing
  streak, which lifted the limit too. Now neither a recovery nor a new day nor a restart does.
  Open positions are managed as before. On testnet and live the peak, the day's result, the
  losses in a row, a pause and the stop are kept in `risk-state.json` in the deployment's
  directory; a file that is damaged or cannot be written keeps new positions out. What to
  expect:
  - **The default is 10%.** A strategy that sets nothing stops there as well.
  - **Backtests change.** After the maximum drawdown a backtest stays out of the market to its
    end. `strategy.drawdown_stop` says after the run whether, when and at what equity.
  - `reset_drawdown_peak(operator=..., reason=...)` ends the stop, for a command a person gives
    to the runner. With `capital_mode: fixed_capital` it is refused.
  See [stops, profits and risk limits](https://custos.alephain.com/toolkit/stops-and-limits).
- **Breaking: a missing stop is placed again within seconds, and only entries wait for it.** A
  stop that was refused, cancelled from outside or never answered was placed again on the next
  bar, up to an hour later on hourly bars. A refusal also paused the strategy for the
  instrument, its exits too, until somebody resumed it. Now it is placed again at once, after
  2, 10 and 30 seconds and then every minute. Until it is there the strategy opens nothing new
  on any instrument. Exits go on, and the hold ends by itself.
- **Breaking: a stop is placed again where the position had it.** In `exchange` mode it was
  computed anew with the ATR of the moment, which undid a move to break-even, and without an
  ATR, as after a restart while indicators warm up, none was placed. Now it goes where the last
  one was. An ATR stop without an ATR goes to the `max_loss_pct` bound.
- **Breaking: a stop whose price the market has passed closes the position.** The exchange
  refuses such a stop, and it was placed and refused again on every bar while the position ran
  on. What no other stop covers is now closed at the market, reduce-only. Set
  `risk.trade.stop_loss.close_if_passed: false` to turn this off. A stop at the default
  `max_loss_pct`, written nowhere, closes nothing.
- **Breaking: a lost take-profit is placed again in `exchange` mode.** One that the exchange
  refused or that was cancelled never came back, and one that rested over a restart was not
  followed. Now it is placed at the price it had, once a minute, until five refusals in a row. A
  scaled take-profit, and one on a spot account, is not placed again.
- **Breaking: in `tick` and `hybrid` mode a take-profit is taken where the configuration says.**
  `hybrid` is the default mode. `risk.trade.take_profit.method: none` and `atr` both closed the
  position at a gain of 4%, and so did a misspelt method, while the start logged `atr(6.0x)`.
  `none` now takes no profit, `atr` takes it at the multiplier times the ATR of the entry, and a
  method that does not exist refuses the start. **Check your configuration before upgrading:
  the take-profit of a running strategy moves.** With `none` a winning position is closed only
  by your exit signal or a stop. With `atr` the distance is no longer 4%, and can be smaller or
  larger. A configuration that sets neither a method nor `atr.multiplier` stays at 4%, and the
  start now says so. `exchange` mode already did what was written and does not change. A
  backtest on bars alone never took this profit; one with ticks changes as live does.
- **Breaking: a reversal is two orders.** When a toolkit strategy signals an entry against its
  open position, that position is closed first with a reduce-only market order, and the entry
  goes out as soon as the close has filled, not at the next bar. One order used to do both. When
  the old stop fired before it, the order opened the old position's size on top of its own.
  The old stop was also cancelled before the order was sent, so a refused reversal left the
  old position without a stop, and a resting limit reversal did for up to one bar. Now the old
  stop rests until the position is closed. Every release from 0.3.0 to 0.8.0 is affected. What
  to expect:
  - With `order_type: limit`, which is the default, the close trades at the market and pays the
    taker fee. Backtests of strategies that reverse directly with limit entries change.
  - If the entry is refused after the close, by a risk limit or a hold on new orders, the
    account stays flat. A close that fills in part or takes longer than 30 seconds drops the
    entry too.
  - Strategies that exit first and enter on a later signal are not affected, and
    `sl_tp_mode: strategy` refuses such an entry as before. See
    [the strategy toolkit](https://custos.alephain.com/toolkit/overview).
- **Breaking: a signed testnet or live deployment on Binance names its account.** Set
  `nautilus_config.venue.binance_uid` to the account's UID, as a decimal string; for a
  sub-account, its own UID. Before the engine starts, the runner asks Binance which account
  the key belongs to and refuses the deployment when it is another one. A deployment without
  the UID, or one whose account cannot be read, does not start. Sandbox and the offline lane
  are not affected. **Before you upgrade, close the positions of every Binance deployment that
  names no UID and stop it.** The upgraded runner refuses it for good, and a position it still
  has is then watched by nothing. See
  [the Binance connector](https://custos.alephain.com/engines/binance) and
  [upgrade paths](https://custos.alephain.com/release-governance/upgrade-paths).
- **The log says when a deployment is given up.** A start after a restart or a crash that keeps
  failing is tried for about four minutes. Each retry now says when the last attempt is due and
  that nothing watches the deployment's positions after it. The end is an error of its own,
  `deployment_given_up_positions_unwatched`.
- **A Binance deployment reports its first equity together with its start.** The two are
  committed at once, so a deployment is never shown as started without an equity.
- **Breaking: on Binance, `testnet` trades on Binance Demo Trading.** Orders, prices,
  account events and the runner's account reads all go to the Demo hosts, for spot
  and futures. Until now futures orders and prices went to the older futures testnet
  while the runner checked them against the Demo account, and spot used the spot
  testnet. A spot deployment needs a new API key, made on the Demo Trading site: a
  spot testnet key is not valid there.
- **Binance orders go out over REST on testnet and live.** The adapter's WebSocket
  order channel is off. On futures it has no Demo host and would send Demo orders to
  the older testnet; live uses the same path, so that a testnet run exercises the
  path live orders take.
- **Spot prices on testnet come from the JSON stream.** The adapter's default spot
  stream has a single host, the production one, and needs an Ed25519 key. Live keeps
  that default.
- **Breaking for strategy repositories: a strategy release is published from the
  default branch.** `publish-strategy-release.yml` stops before it builds anything
  when the run was started from another branch or from a tag. Merge the strategy
  first, then start the release workflow on the default branch.
- **Breaking: the state root is checked before a strategy starts on testnet or
  live.** This holds for every strategy built on the new toolkit, whatever its stop
  mode. Each level of
  `<state root>/state/protective-checkpoints/<deployment instance id>` and every
  directory above the state root has to be a real directory, owned by the runner's
  user or root and writable by nobody else; a sticky directory owned by root is
  accepted above it. One that breaks a rule quarantines the instance at once with
  `protective_checkpoint_directory_unsafe`. One that is missing or cannot be read is
  tried again.
- **Breaking: a stop that did not close the position is not recorded as applied.**
  - If the node ends while a `flatten` stop is closing the position, that stop and
    every later stop, pause or archive of the instance fails with
    `engine_stop_incomplete` and reason `flatten_unfinished`, until the instance has
    run again or the runner was restarted. The position may be without a stop. The
    offline lane now reports such a stop as unhealthy and tries it again; its
    deployments have no way to ask for `flatten`, so their stops preserve positions.
  - A `flatten` stop asks whether a close may go out, in the form the strategy would
    send it, before it cancels a protective order. If not, it fails at once with
    reason `flatten_not_admitted` and leaves the protective orders. Before, they were
    cancelled first and the position was left with neither. A stop that guards the
    position is asked about first even where it cannot be shown to only reduce, and a
    close on its way is waited for: no second close is asked for while it may still
    fill.
  - On the signed lane a stop, pause, archive or replacement is a newer signed
    command, and the running node goes on cancelling its orders and closing or
    keeping its position under it, as long as the node holds its process lease and
    the newer command keeps the deployment spec. On a futures account it then sends
    only cancels and reduce-only orders; on a spot account also plain closes that fit
    in what is left of the position. A node never released before the newer command
    may only cancel, and its `flatten` is carried out as `preserve`. Where the close
    would have to be a plain order on a futures account, as after the exchange
    refused a reduce-only close of this position, `flatten` cancels no protective
    order and fails with `flatten_not_admitted` (`superseded_plain_order`): close the
    position at the exchange. New order refusals say why: `opening_gate_superseded`,
    `superseded_plain_order`, `superseded_risk_increasing` and, in any state,
    `order_modification_pending` for an amendment while another is unanswered. See
    [emergency recovery](https://custos.alephain.com/operator-guide/emergency-playbook).
  - **Breaking: a `preserve` stop waits for stops to cover what it keeps**, where the
    strategy rests stops at the exchange (`strategy`, `hybrid`, `exchange` with a
    `fixed` or `atr` stop-loss, `native_trailing` within the exchange's trailing
    range). Meanwhile the strategy places what is missing and the runner cancels
    take-profits that leave no room for a stop. Not covered within the confirmation
    time, the stop fails with `position_unprotected` and is tried again. If the node
    ends before a stop has been confirmed -- while it waits, or later, before the stop
    is tried again -- every later stop, pause or archive fails the same way until
    the instance has run again, or a `flatten` of the same run is confirmed with
    nothing held; a runner restart is no way to clear it. The offline
    lane reports such a stop unhealthy with the outcome `position_unprotected`, and no
    longer reports a stop that failed as stopped because its node is gone. A holding
    the strategy finds too small for any order to sell gets no stop and is not waited
    for, where the runner, at its own price and against the venue's minimums, finds it
    too small as well; otherwise it is waited for and
    `nt_shutdown_preserve_dust_not_confirmed` says so. The stop does
    not wait where the instance can send no order at all (never released, or waiting
    for its release), and logs `nt_shutdown_preserve_unprotected` at ERROR. A strategy
    that promises no stop at the exchange is not waited for and gets a WARNING,
    `nt_shutdown_preserve_protection_unchecked`.
  - While a shutdown keeps a position, the strategy places missing stops in every stop
    mode that rests them at the exchange, on every bar, on the runner's poll and on a
    timer of each instrument, at most every ten seconds per instrument and backing off
    to five minutes while its own order gate keeps refusing them, back to ten seconds
    once one leaves or the exchange accepts one. A stop whose submission failed before
    the engine held it is placed again, also where the engine could not be asked just
    then and is asked again later; one the engine holds is not sent twice. A flatten given up
    covers the position again at once in all these modes, not only in
    `sl_tp_mode: strategy`.
  - In `exchange`, `hybrid` and `native_trailing` the cover of a position is counted
    from the stops the exchange holds now, not from what was once sent.
  - A refusal of a reduce-only close by the exchange counts only for the position the
    refused order was built for. A refusal of the close of an earlier position, or one
    that arrives once the position is gone, no longer earns the next position a plain
    close; `reduce_only_refusal_not_attributed` is logged instead.
  - **Breaking: on testnet and live `sl_tp_mode: strategy` is deployed only where a
    reduce-only close with its stops resting was measured.** Today that is
    `binance_perpetual`, margin account, one-way mode, testnet. Anywhere else the
    deployment is refused with `strategy_venue_capability_not_registered` before the
    node is built, and what rests at the exchange is left alone. `exchange`, `hybrid`
    and `native_trailing` start as before and log `venue_close_with_stops_unmeasured`
    at WARNING on a futures account where nothing was measured.
  - After a stop that failed the strategy takes no decision any more, until it is
    deployed again.
  - A stop of a run that had not come up yet confirms neither a flat account nor a
    preserved one. It ends the run, logs `nt_shutdown_policy_not_carried_out` and
    signs no valuation. A run that was never ready is stopped as under `preserve`
    where no close could go out.
  - A stop also judges orders the exchange has not answered yet, and measures an
    order that filled in part by what is left of it.
- **`resume()` lifts an operator's pause and the pauses after refused orders, not a
  quarantine or the pause for a file that cannot be written.** It also works on a strategy
  that is running, which the engine refused before.
- **The base configuration describes the risk fields as they are checked.**
  `sl_tp_mode` lists `strategy`, `max_loss_pct` is described as above 0 and at most
  1, `max_daily_loss` and `max_drawdown` as 0 to 1, and `consecutive_loss_pause` from
  0 with no upper end. The checks and the defaults are as they were.
- **The documentation describes the live toolkit and engine check.** The
  [strategy toolkit](https://custos.alephain.com/toolkit/overview) page says
  which toolkit a strategy runs on and what live, testnet and sandbox do when a
  release was built against another toolkit or engine;
  [execution admission](https://custos.alephain.com/concepts/live-execution-gate)
  lists the check with its four refusal reasons;
  [upgrade paths](https://custos.alephain.com/release-governance/upgrade-paths)
  gives the order of a live runner upgrade: check the target image, close the
  positions of any instance that would be refused, republish and promote it, and
  only then upgrade; and the [CLI reference](https://custos.alephain.com/reference/cli)
  documents `toolkit-identity check` and its material file format.
- **A live Binance USDT-perpetual start is admitted on Binance's own reading of
  the key, not only on the scope the operator declared.** The runner reads
  `GET /sapi/v1/account/apiRestrictions` from the live host, signed with the
  key, when a command starts an engine on `binance_perpetual` in live mode,
  before a new generation stops the one it replaces, before an engine lost with
  the previous process is started again, and before an engine that crashed is
  restarted. A command redelivered to an engine already running reads nothing,
  and retries within one start do not read again. The judgement is closed:
  reading and futures trading are the only permissions that may be on, the IP
  restriction must be on, every other known field must be present and off, and a
  field the runner does not know passes only when it is plainly `false`.
  - A refused key is final: an enabled permission, `-2014` or `-2015`, or
    `-1022` (a secret that does not match the key). The command is refused at
    once with the reason code `venue_credential_rejected:<code>`, and a crashed
    engine is quarantined instead of restarted.
  - A reading that could not be taken is retried: `-1021`, 429, 418, another
    HTTP error, a transport failure, no answer within 30 seconds, an answer with
    none of the known fields, or a check that answers outside its contract. The
    command is retried as any unavailable dependency is. A crashed engine retries
    the reading with the same five attempts, 10, 30, 60 and 120 seconds apart,
    without spending its engine restart budget, and is quarantined after the
    last. Its lease is renewed for each wait before the wait. A newer command
    recorded at any point of a crash restart ends that supervision quietly
    instead of stopping the runner: the store reports every write of the restart
    that finds a newer desired command as superseded.
  - A replacement generation refused for good stops the generation it was to
    replace before the refusal is signed, whatever refused it: a key violation
    on the same key or on a new one, a live start with no reading, readings that
    failed on every delivery, or any other refusal before or inside the
    lifecycle that left the earlier engine running.
  - Every refusal the runner signs as `stopped` for a command it did not apply
    waits for the engine first: a refused or exhausted command whatever
    lifecycle state it asked for (a stop, pause or archive whose deliveries ran
    out included), a command that conflicts with the one received for its
    generation, a command whose deliveries ran out at intake after an earlier
    delivery had recorded it, and a command refused by startup recovery. The
    instance's supervision ends, any node of the instance is stopped, and the
    refusal is signed only once the engine reports no node of the instance (an
    engine that does not report its node: once its stop returned). A refusal the
    store could not commit stops nothing and its delivery is retried; that
    includes a command whose deliveries ran out before it was ever recorded. A
    refusal of an older generation than the desired one (`stale`) concerns a
    generation already replaced and stops nothing. The engine lifecycle's own
    quarantine (a start whose restart budget ran out, a crash with a final
    reason) also signs `stopped` without this step. It follows a stop that
    returned, or a start that never deployed; before it signs, an engine that
    reports its node is asked, and a quarantine that finds the instance still
    holding the node signs nothing and is retried (`engine_stop_incomplete`,
    reason `node_still_held`).
  - The stop before such a refusal is bounded (180 seconds) and keeps the
    delivery alive while it runs; a node left
    to a background reap counts as a stop that failed. A stop that fails is not
    signed over and never ends the runner. Before the fifth delivery the stop is
    tried again with the next one (error event
    `replaced_generation_stop_failed`). From the fifth, the delivery is
    acknowledged and nothing is signed: the refusal is kept in the runner state
    (`runner_refusal_pending_stop`) and a background task keeps stopping the
    node, five minutes apart (from ten seconds for a refusal by startup
    recovery, which has no delivery), each failure logged as the error event
    `replaced_generation_stop_stuck`, and signs the refusal once no node runs.
    Redelivering it instead would hold every later command for the runner behind
    it. A newer command for the instance takes over and the kept refusal is left
    unsigned (`refusal_pending_stop_handed_over`), once that command can stand in
    for it: one that is the desired command, or a refusal the store would commit;
    a command that never became desired leaves the kept refusal in place. A
    restart ends the node. Before intake the runner tries to sign a kept
    conflict. If signing fails, the instance stays down and one background
    task retries using the stored command and delivery identity. Redelivery
    keeps that task or restores it before acknowledging. A failed acknowledgement
    after a durable write also leaves the background task in place.
    Any other kept refusal is cleared
    (`refusal_pending_stop_cleared_on_restart`), and its command is recovered
    again. A refusal whose node stopped but which cannot be signed for the
    instance yet is kept the same way and signed by the background task, instead
    of being acknowledged silently.
  - While a failure that may still pass is retried, the earlier generation keeps
    running and is supervised, but a crash of it is not restarted, because the
    supervision then reads the new command. A conflict is the exception: the
    desired command is still the running one, so its supervision restarts a
    crash, and also a node that ends after a stop that timed out; the next
    attempt stops it again before anything is signed. The window lasts five deliveries,
    with 220 seconds of back-off between them in all; each delivery's own
    processing comes on top (a reading takes up to 30 seconds), so 220 seconds is
    not a wall-clock bound. A command kept for a capability that does not bind
    it yet waits for a restart instead; while a node of its instance runs this is
    logged as the error event `runner_command_deferred_while_node_runs`.
  - A runner state directory written before this release is upgraded in place on
    first start: the new table is created and the store keeps its identity. A
    directory this release has written is refused by an earlier release
    (`platform_storage_schema_differs`). To go back, first make sure the table
    `runner_refusal_pending_stop` is empty: start this release once more, which
    signs a kept conflict and clears every other kept refusal before it takes
    any command, and resolve any conflict it reports as
    `refusal_pending_conflict_unsigned_after_restart`. With the runner stopped
    and `SELECT count(*) FROM runner_refusal_pending_stop` returning 0 in the
    database named by `--runner-fact-outbox`, run
    `DROP TABLE runner_refusal_pending_stop`; the table's triggers go with it.
    Dropping a kept conflict instead would let the earlier release start the
    generation the conflict was refusing.
  - The engine reports which generation holds its node on every path once the
    deployment's authority is recorded, the platform process lease included, so
    a failed replacement never puts the
    earlier generation's supervision on the newer generation's node. The command
    runtime also remembers which replacement stopped the earlier generation, and
    does not put that generation's supervision back once it has, whatever the
    engine can say: a node left by the failed replacement runs unsupervised and
    is reported as the error event `replacement_node_unsupervised`.
  - A pause, an archive and the stop of the generation a replacement replaces are
    bounded like the stop before a refusal (180 seconds, no wait for a node left
    to a background reap). So are the stops that clean up a start that failed,
    was refused or was cancelled, and they now stop by instance whether or not
    the deploy returned a handle: a host that still holds a node refuses the
    next deploy without one. A stop that does not finish is logged as the error
    event `engine_stop_incomplete` (instance, generation, command kind `stop`, `pause`,
    `archive`, `replacement` or `start_cleanup`, reason `node_still_reaping`,
    `stop_timeout`, `cleanup_stop_failed` or `node_still_held`, delivery count, or the recovery attempt
    for a startup recovery) and the command is retried. A start whose cleanup
    does not finish records no restart, deploys nothing again and quarantines
    nothing; from the fifth delivery the command is kept and stopped in the
    background, so it no longer holds the runner's control channel, and its
    refusal is signed only once the node is gone. A crash restart whose cleanup
    does not finish ends the supervision with the error event
    `engine_supervision_ended_with_node_running`. A host exception during start
    cleanup now follows this same path. The node may still be running without
    supervision. The 180-second timeout applies separately to each bounded
    stop, and one delivery can require several stops.
  - A signed stop now bounds each wait for the host's stop result to 180 seconds
    by default. On timeout it reports `stop_timeout` and retries without
    committing an applied stop or a terminal valuation. A retry in that process
    joins the same signed Nautilus stop or consumes the result that arrived
    between deliveries. A different command cannot reuse the result. A refusal
    waits for the stop and any late reap even if the node is not visible yet.
    If the host instead reports a pending
    reap, the runner records it and acknowledges delivery without waiting for
    that reap. A stopped refusal after exhaustion is not a terminal valuation.
    Plain stops that stay unbounded: the stop after a ready engine was found
    missing on a redelivery or a startup recovery (after a restart there is no
    node; on a redelivery the node may still be there, which is left for
    later), and the stop after a terminal event (the node has ended).
  - At startup a damaged pending refusal now keeps its own instance down
    when a stored command copy corroborates the instance, tenant and runner.
    The runner reports `refusal_pending_stop_unreadable` and preserves the
    record. Missing or conflicting ownership evidence or an unreadable table
    still stops startup.
  - Still open after the first live run: the ready-lost stop on a redelivery
    may wait for a reap. At
    shutdown, a background stop in progress can put a supervision back after
    the supervisions were cancelled (after); a supervision is put back on a node
    that is already being stopped (after); a commit that finds the outcome
    already recorded returns before it removes the kept refusal, with no path
    found to reach it (after).
  - Binance spot is not judged yet, so a live spot start is refused with
    `venue_credential_rejected:binance_spot_key_restrictions_unjudged`. OKX and
    SoDEX keep the declared scope alone. A runner composed without the reading
    refuses every live start.
  - The declared `trade_no_withdraw` scope is still required as a second check.
    Testnet has no such endpoint, so a testnet start is logged as not read and
    keeps only the declared scope. Only HMAC keys are read; the field names
    follow Binance's published documentation and are still to be confirmed
    against a real key.
- **Every connection to a venue leaves from the same address.** The independent
  Binance ledger and the permission reading now go through
  `CUSTOS_VENUE_PROXY_URL` whatever `NO_PROXY` says, and urllib's own handling
  of `NO_PROXY` no longer sends them direct.
  - **Breaking:** an `https://` venue proxy is refused at startup, in every
    mode, because urllib sends its tunnel request to the proxy in plaintext.
    Name an `http://` proxy instead.
  - **Breaking:** a runner that may start live refuses to start while
    `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` or `NO_PROXY` is set, in any letter
    case, since the engine's clients may follow them while the runner's own
    reads do not. On such a runner the control plane and strategy artifact
    downloads can only be reached directly: a host that needs a proxy to reach
    the control plane cannot run live. OKX and SoDEX, which do not route through
    the venue proxy, cannot use any proxy there at all.
- **A replacement generation stops the one it replaces.** The runner state store
  reported no applied generation for a command whose own generation had not been
  applied yet, so a new generation never stopped the running one: its deploy was
  refused as already deployed until the replacement was quarantined, with the
  earlier engine still running. The store now reports the instance's applied
  generation whichever command it belongs to.
- The parity matrix names ARX, not an internal service, as the owner of a fact
  after ingest.
- **A release image carries the authorized toolkit release candidate, not a
  toolkit built from the checkout.** The release refuses to build while either
  toolkit package differs from the source of the registered toolkit release
  candidate, so any toolkit change needs a new candidate published and promoted
  first. The candidate's version, source commit and manifest digest are read
  from its receipt once the receipt bytes are checked, and the registered record
  must repeat all three. `make dist-release` builds the runner from `HEAD` with
  its toolkit requirements pinned to that candidate (the sdist carries the same
  pins), pulls the candidate's two wheels by its receipt and checks them against
  the receipt digests. The image hashes the toolkit wheels it installs, refuses
  to build unless they are the candidate's bytes, and writes
  `/usr/local/share/custos/toolkit-identity.json` (read-only) with those
  digests; an image built from source has no such file. A release build passes
  the build argument `CUSTOS_RELEASE_BUILD=1`, which makes a missing authority
  file fail the build instead of producing an image without an identity. Before
  signing, the release reads that file from the pushed image on both platforms.
  The runner release signs only the runner wheel: the toolkit wheels keep the
  signature of the workflow that published the candidate. Local targets
  `docker-build-release-local` and `test-docker-release` build and check such an
  image without publishing it.
- **Live runs a strategy only on the toolkit and engine it was built against.**
  Before a strategy artifact is activated, so before any of its code is imported
  or constructed, the runner compares what the strategy release records (the
  toolkit manifest digest, the adapter wheel digest and the engine version) with
  what the runner image runs (its toolkit identity file, read only if it is a
  regular file and checked against the installed toolkit versions, and the
  installed engine). On live anything but a match refuses the deployment with
  `runtime_toolkit_differs_from_build`, `runtime_engine_differs_from_build`,
  `runtime_toolkit_source_build` or `build_toolkit_unreadable`; the refusal is
  final, spends no restart, and is reported with that reason even when the
  strategy could not have been imported on this image. The engine host makes the
  same comparison again before it builds a node. On testnet and sandbox the
  deployment proceeds, with a local warning and one signed runtime log
  (component `custos.runtime`, message `runtime_toolkit_differs`) per
  deployment; a log that fails to sign is signed again at the next valuation and
  once more when the node stops, as the same event; one still unsigned when the
  node is released is recorded in a local ERROR
  `runtime_toolkit_differs_unsigned_at_stop` and dropped. A sandbox development
  snapshot is compared by the toolkit and engine versions its wheel pins in the
  running environment; pins that name no single version are unreadable. Because
  the engine is compared too, a runner image with a new engine needs every live
  strategy republished with that engine first.
- **`arx-runner toolkit-identity check`** runs in a target runner image before a
  live upgrade. Given each live instance's release BOM and its digest, it
  applies the same comparison and prints one JSON line per instance and an
  overall result, with diagnostics on standard error; it also requires a runtime
  promotion receipt for the target image digest. It reads only the files it is
  given and exits non-zero when any instance would be refused or the image is
  not admitted. Passing it means the toolkit and engine check passes, not that
  every other start condition does.

### Fixed

- **A restart the runner did not live to finish is counted.** A deployment whose start ended
  the runner's process each time never ran out of restarts. It is now counted once for each
  process.
- **A restart no longer leaves a day out of the ledger.** The runner keeps the end of the last
  ledger period it reported and goes on from there. Days on which no runner ran, or on which
  the exchange could not be read, are reported as one longer period, split at the end of a
  month. A span of more than 85 days is left out as before, with the error
  `runner_fact_period_gap_not_fabricated`. A new generation starts its own ledger, as before.
- **Futures income on `binance_perpetual` is read by time, not by page number.** Binance's
  documentation of the income history no longer names the page parameter the runner used.
  The runner now walks the period forward by time. When an answer is full it asks once more
  for everything up to the first row of that answer, and stops the collection with an error
  if a row had been left out. A period with fewer than 1,000 rows costs one request, as
  before.
- **A spot position can be closed while its stop rests.** A resting stop sets its coins aside at
  a spot exchange, so a strategy's exit, a partial exit, the close before a reversal and the
  runner's containment found nothing free and sold nothing. `emergency_close()` cancelled the
  stop first and still sold nothing, which left the position without a stop until the next bar.
  Now the stop comes down, the coins are sold once the exchange has confirmed the cancel and
  the account shows them free, and what was not sold gets its stop back at the same price
  without waiting for a bar. This includes 0.8.0. **The position is without a stop at the
  exchange for as long as a cancel and a market order take.** A stop moved to break-even on a
  spot account waits for the old one to be gone in the same way. Perpetuals are not affected.
- **An entry is not sent a second time while the exchange has not answered the first.**
  A strategy built on the toolkit that entered while flat sent the same entry again on
  every signal until the exchange answered: two orders when the answer came after one
  further bar, four after three. The runner's total limit was all that ended it, and not
  reliably: after about 25 seconds without an answer the engine assumes that an order was
  rejected, which gives its room in the limit back whatever the exchange did with it. The
  first fill was then not recognised, and depending on the stop mode its stop came at the
  next bar or, in `tick`, never. The strategy now waits for the answer, and the runner
  holds new orders back when the engine assumes one (see below). Every release from 0.3.0
  to 0.8.0 is affected. Until the upgrade, watch for an entry the exchange has not
  answered, and stop the strategy and check its orders at the exchange when there is one.
- **A Binance perpetual starts only at the leverage it was deployed with.** When Binance
  refuses the leverage the engine sets, the engine logs a warning and goes on, and the
  account keeps the leverage it had. The runner now reads the leverage of every pair back
  after the engine has connected and before the strategy starts, on testnet and live, in
  both lanes. Another leverage ends the start with `leverage_mismatch` before any order,
  and a signed deployment is quarantined. A leverage that cannot be read ends it with
  `leverage_unread`, and the start is tried again within the restart limit. Both are
  reported as a signed runtime log of the component `custos.leverage`. This was tested
  against a simulated exchange, not yet against Binance.
- **An entry keeps its protection when the stop fires before the exchange answers it.**
  An add that was unanswered while the stop closed the position used to fill without a
  stop. The same held for an entry still resting when a tick exit or a refused close
  cleared the strategy's orders.
- **A start follows the entry an earlier run left resting, if it is its own.** Entry orders
  now carry a mark in their id that is made from the deployment; the id is a lowercase UUID
  as before. A marked one is followed: its fill is protected as it happens, and the next
  entry withdraws it first. One in the toolkit's form without the mark, from an earlier
  version or another deployment, is not followed and not cancelled, and the strategy sends
  no entry on that instrument until it is gone (`unowned_at_start`). Any other order, such as
  one placed by hand, is left alone. **Before upgrading,** cancel resting entry orders at the
  exchange, and upgrade all deployments of an account together.
- **An order the strategy does not follow no longer adds to its position unprotected.** When
  one fills, the whole position is protected at once instead of at the next bar, and the
  runner reports `unfollowed_fill`.
- **On a cash account a flat strategy no longer cancels a sale placed by hand.** The sweep of
  leftover orders took it for its own stop.
- **On a cash account the move to break-even waits while new orders are held back.** The old
  stop was cancelled first, and the new one could then be refused. The move is made once the
  hold ends.
- **A refused cancel of the strategy's own entry is sent again.** The runner retries it as
  containment does, after 2, 4, 8, 16 and 32 seconds. When it gives up, when an order has
  no answer for 30 seconds, or when the engine assumed an outcome, the runner refuses every
  order that adds exposure with `custos_runner_new_exposure_held`, writes
  `order_needs_attention` to the signed runtime log at ERROR and reports `degraded` in the
  heartbeat. Exits, stops and cancels still go out. On Binance the runner asks the exchange
  what became of an order whose outcome the engine assumed. See
  [troubleshooting](https://custos.alephain.com/operator-guide/troubleshooting).
- **A renewed or revoked runner safety policy is accepted.** Every revision after the
  first names the one before it, and the runner required the keys of that reference in
  an order that Crucible does not write. It refused each such revision, a revocation
  and a lower limit included, and kept the policy it had until that expired. The
  signature, the digest and the exact set of keys are checked as before.
- **A runner that missed a policy revision takes the current one.** It refused any
  revision that did not follow the recorded one directly, so a runner that was away
  during two changes could not start again. A later revision is now recorded, and the log
  names the revision it had before. A revision at odds with the recorded one (another
  policy under the same number, a reused policy id, another settlement currency, or
  a direct successor that names another predecessor) is refused and stops every
  order that adds risk in that trading mode, until a later revision is recorded. Orders
  that reduce risk stay allowed.
- **New exposure is allowed again after a fill went over a cap.** A fill that went over the
  per-order or the total cap, by however little, stopped every new position of the runner
  in that trading mode for good: closing the position, restarting and a new policy all
  left it so. All releases from 0.3.0 to 0.8.0 are affected. It now ends by itself, for the
  per-order cap when that order's position is closed or back within the cap, for the total
  when positions and waiting orders are. Until then closing and reducing go on, and a
  restart keeps it. Every running deployment of the mode signs a runtime log fact of the
  component `custos.new_exposure` at the start and at the end.
  - Such a fill no longer freezes the breaker of its deployment as well. Only an operator
    lifts that freeze, and it said that the fill could not be accounted for, which it was.
  - A runner that is stopped this way continues after the upgrade with its records as they
    are. A breaker frozen by an earlier release stays frozen: check the position, then run
    `arx-runner breaker clear`.
  - The breaker itself is as it was: it still closes and freezes a deployment whose own
    positions are worth more than the total cap at the current price.
- **A policy message that can never be accepted no longer blocks the ones behind it.**
  The runner put an out-of-date or conflicting policy back on the control stream, which
  delivers one message at a time, so a stop or an undeploy waited behind it. An
  out-of-date policy is now acknowledged and a conflicting one is closed. Only a failure
  to store the policy on the host is tried again.
- **A strategy hears that a `flatten` stop was given up.** The stop cancels the
  protective orders before it closes, and one that timed out or failed left the strategy
  as one that is being flattened. A strategy in a stop mode that rests stops at the
  exchange now covers what is still held again, at once; what still rests is kept if the
  node ends later.
- **A close counts every order that may still close the same position.** Whether a plain
  close only reduces is judged against every open order the engine holds on the closing
  side, also one restored from the exchange after a restart, one a native close has just
  built, and one with a smaller amendment not answered yet. An order sized in quote
  currency, more than one position on the instrument, or a native close that cannot be
  found afterwards leaves the room unproven, and the close is then treated as one that
  could add risk. Before, such a close could pass beside closes that already claimed the
  position and open the other side.
- **An amendment counts at the larger of its two outcomes until its answer is known.** The
  engine's amendment reports name no request, so a report ends the wait only where it can
  belong to no other request; until then, and until the order ends where that cannot be
  shown, the order counts at the larger quantity and cannot be amended again. This holds
  also for an amendment that turns a close into an order that adds risk: its notional is
  reserved, and it still claims the larger quantity against the position.
- **A stop withdraws plain orders that could reverse the position, and keeps stops
  first.** A stop and containment judge the orders at work by the same rule as the order
  gate, a stop before a take-profit, and cancel what does not fit.
- **A node is disposed of however its run ends.** Only a stop did so; a run that ended
  by itself was dropped without it. A run that ended during a stop, or a stop whose caller
  was cancelled, could also keep the account taken until the runner was restarted.
- **An order the strategy turns down is not counted as sent.** The runner's order gate
  told the caller that it went and kept the notional it had reserved. It now passes the
  answer on, returns the reservation and logs `runner_order_declined_by_strategy`.
- **A stop or containment also cancels an entry the exchange has not answered yet.** It
  looked at resting orders only, so such an entry could fill after the node was gone.
  A cancel that overtakes its order is sent again once the exchange accepted the order.
- **A failing `on_trade_closed` hook is logged as the strategy's own failure**, and the
  close it follows counts as settled.
- **Shutdown checks both publication queues.** A strategy signal left without
  a broker acknowledgement now gets the same bounded retry rounds as a runner
  fact batch. If either queue still has work, the warning reports both counts.
  Unacknowledged rows stay on disk for the next start.

- **A fill that crosses a cancel is still signed.** The runner let go of an order
  the moment the venue reported it canceled or expired, so a fill that arrived
  after that report was dropped without a trace, together with its execution and
  settlement facts. The cancel acknowledgement and a fill can cross on the wire,
  and NautilusTrader accepts a fill on an order it already holds as canceled. A
  canceled or expired order now stays attributed to its instance for 24 hours,
  durably and across a restart; a rejected order is still let go at once.
  Attribution older than the window is removed when another order is released and
  when the runner starts. A fill for an order the instance does not own is logged
  as `runner_fact_fill_for_unowned_order_dropped` instead of being dropped
  silently. The runner state database gains one table, created in place, so an
  existing database does not need to be recreated. Attribution an earlier version
  already removed before the upgrade cannot be recovered.
- **A voided fill is reported.** When the engine voids part or all of a fill on
  an order the instance owns, the runner logs
  `runner_fact_fill_voided_not_corrected` with the client order id, the voided
  trade id, the correction id, the cumulative voided quantity and whether the
  order was reopened. No correction fact is signed yet, so the settlement and
  reconciliation facts already sent for that fill still count the voided
  quantity; the warning makes the gap visible until a correction fact exists. A
  void on an order the instance does not own is still dropped.
- **The runtime-log redactor no longer prints the secrets it holds, and a failed
  start redacts the OKX passphrase.** A redactor built with exact credential
  values used to show them in its repr, so `repr()`, `str()` or an f-string of the
  object would have printed them; it now reports only how many values it holds,
  and refuses to be pickled or copied. `dataclasses.asdict` cannot be refused and
  would still return the values; the class documents that it must not be used.
  No code path rendered such an object, so nothing was printed before this
  change. When an engine start fails, the error text in the local
  `engine_start_attempt_failed` log line was redacted with the API key and
  secret only; the OKX passphrase is now redacted as well. The redactor still
  ignores values shorter than 8 characters, so a passphrase that short is not
  replaced.

## [0.8.0] - 2026-10-18

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.8.0`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`publish-strategy-release.yml@v0.8.0`; a runner or deployment service that trusts
releases published through it lists that tag as the workflow identity. The engine
is `2.0.0rc5+sodex.3`, and the strategy toolkit that matches it is `0.1.0rc10`,
built from the same engine. A strategy repository moves to both together: a
strategy release built on `0.1.0rc9` names `2.0.0rc5+sodex.2` and is refused. The
runner state database is unchanged.

Minor, not patch, with two **Breaking** changes. The V1 strategy contracts change
the engine constant in place, which moves `StrategyArtifactRefV1` and
`StrategyArtifactPreImportVerificationReceiptV1` to contract revision 2 and
refuses every strategy release built on the previous engine. A SoDEX strategy
whose `risk.trade.sl_tp_mode` is anything other than `tick` no longer starts.
Rebuild and publish strategy releases on toolkit `0.1.0rc10`, set `sl_tp_mode` to
`tick` for SoDEX, then move runners to 0.8.0. The RunnerFact batch contract moves
to revision 3; the values it now refuses are ones the consumer already refused,
and consumers sync it with no receipt.

### Added

- **Conformance vectors for consumers.** `docs/authority/conformance/` publishes
  `runner-fact-batch-v1.vectors.json` and `strategy-canonical-json-v1.vectors.json`,
  each with a `.sha256` sidecar. Every vector carries the exact bytes of one
  message as a JSON string and the outcome a consumer must reach: accepted with
  the payload digest, envelope digest and signing preimage, or refused with an
  error class. They cover whole-second and fractional instants, former
  six- and nine-digit instant spellings, a NETTING slot reopened by another
  order, a reused `position_id`, exponent, trailing-zero and binary-float
  `realized_pnl` values, a null required member, an unknown member, string
  escapes and the largest signed 64-bit sequence. The vectors are rendered by
  the runner's own fact paths and `scripts/generate_contract_conformance.py
  --check` regenerates them byte for byte; they are signed with a published
  test-only key.
- **`scripts/contract_vendor.py`** vendors another repository's contract assets
  at a contract revision and checks the vendored bytes offline, without naming
  any commit.
- **Stop reports say what a stop left behind.** When the offline lane stops,
  it logs one `offline_shutdown_summary` event and adds a `stop_summary` field
  to each deployment's last `deployment_status`. Each carries the outcome
  (`stopped`, `stop_timed_out`, `stop_failed` or `still_held`), the orders
  still open counted by reason (`residual_orders`, `null` when the engine
  cannot tell) and the dust left on the account (`dust`). Existing readers are
  unaffected; the exit codes do not change.
- **Engine status and telemetry snapshots list dust.** `EngineStatus` and the
  offline telemetry snapshot gain a `dust` list, empty by default. Each entry
  names the instrument, the asset, the quantity and whether it was read from
  the position or the account balance, the minimum it is below
  (`size_increment` or `min_quantity`) and why (`quantity` or `notional`), and
  the price when one is known.

### Changed

- **Breaking: a SoDEX strategy refuses to start in a mode that rests a stop on
  the venue.** SoDEX, spot and perpetual, accepts market and limit orders only,
  so a stop the `exchange`, `hybrid` or `native_trailing` mode places was refused
  every time it was repaired, and the strategy kept entering without one. With
  connector `sodex` or `sodex_perpetual`, any `risk.trade.sl_tp_mode` other than
  `tick` now fails configuration with a `[STARTUP]` error that names `tick` and
  says what it means: tick mode has no stop loss, only take-profit and the
  trailing exit on ticks. Connectors that are not listed are not refused. The
  `base_config.yaml` description of tick mode now says the same.
- **On a cash account the toolkit's closes and protective orders carry no
  `reduce_only`.** Spot venues refuse a reduce-only order outright, so on SoDEX
  and Binance spot every exit, the containment close and every protective order
  was refused. One function now decides an order's form from the account type,
  and all eight places that send a close or a protective order use it: on a cash
  account the order goes out plain and through `submit_order`, on a margin
  account nothing changes, and when the account cannot be read the order keeps
  `reduce_only` and a warning is logged. A static test fails on any literal
  `reduce_only=True` or `False` in the adapter. Where the toolkit used the flag
  to recognise its own exits and stops, it now asks its order tracker, or
  whether a cash account's sell order is this strategy's, so a plain exit is not
  mistaken for an entry.
- **Spot positions are priced from trades and quotes.** A spot pair that had no
  trade for days had no price, which made the runner's valuation fail. The
  pricing subscription now takes quotes as well as trades on spot (perpetuals
  keep the mark price). Tick monitoring consumes only the stream `tick_type`
  selects, and none when tick monitoring is disabled: a `tick_type: quote`
  strategy, or one with tick monitoring off, is no longer driven by trades it
  happened to receive through the pricing subscription.

- **Breaking: the engine is NautilusTrader `2.0.0rc5+sodex.3`.** The runner
  image, the `custos-strategy-toolkit-nautilus` distribution and the
  publisher's build environment install the fork release
  `guild-v2.0.0rc5+sodex.3`, pinned by the sha256 of each platform wheel. What
  changed in the engine (fork commit `a375b1e5bd`): the SoDEX adapter reads
  the venue's order history as a log of revisions and reconciles
  each order at its latest one, so orders cancelled weeks earlier no longer
  come back as accepted at startup with their funds booked as locked, and the
  cancels sent at shutdown are no longer refused for orders the venue no longer
  holds. The V1 strategy contracts change the `engine_version` constant in
  place: a strategy manifest, artifact ref or pre-import receipt that still
  names `2.0.0rc5+sodex.2` is refused, so a strategy release built on the
  previous engine must be rebuilt and published again. Because the constant is
  part of their wire shape, `StrategyArtifactRefV1` and
  `StrategyArtifactPreImportVerificationReceiptV1` move to contract revision 2.
  The deployment service's strategy release resolution contract is pinned at
  revision 2, the revision whose golden names the new engine; consumers sync
  revision 2 of both contracts and no receipt is written. The strategy release
  publisher builds against strategy toolkit `0.1.0rc10`, the release candidate
  built on the new engine.
- **Contract schemas carry a contract revision.** The RunnerFact batch,
  `StrategyArtifactRefV1`, `StrategyArtifactPreImportVerificationReceiptV1` and
  `RuntimeCandidateAcceptanceV1` schemas gain two top-level annotation keywords,
  `x-contract-id` and `x-contract-revision` (all at revision 1). The revision is
  raised only when the wire shape or the meaning of a field changes; a change to
  descriptive text keeps it. JSON Schema validators ignore both keywords, so no
  document's validity changes. The schemas, the RunnerFact and strategy asset
  indexes and their sidecars change; historical receipts are unchanged.
- **The RunnerFact batch schema refuses a signed zero (contract revision 2).**
  Every signed decimal pattern accepted `"-0"`, which the runner never writes
  (it renders zero as `"0"`) and which a consumer reading a decimal type cannot
  keep. The pattern now excludes it, so the RunnerFact batch contract moves to
  revision 2, and the conformance vectors gain `decimal-negative-zero`, refused
  as a non-canonical decimal. A consumer syncs revision 2; no receipt is written.
- **The RunnerFact batch schema states the consumer's acceptance domain
  (contract revision 3).** Each identifier the consumer bounds now carries its
  `maxLength` (64, 128, 256 or 512) and a pattern that refuses control
  characters, and every decimal pattern stops at 28 fractional digits and 29
  digits. JSON Schema counts characters and cannot compare a mantissa with
  2**96 - 1, so the exact bounds stay in the fact builders; the two vectors the
  schema admits but the consumer refuses say so with `"schema_outcome":
  "accept"`. The terminal valuation's open-position instrument keeps its
  non-empty rule. The vectors gain the identifier byte and character bounds and
  three control characters, six decimal spellings the runner never writes
  (trailing zero, exponent, signed zero, leading plus, 29 fractional digits and
  a JSON number) in an execution fill price, an equity amount and a position
  snapshot mark price, the edges of the decimal type, and the two required
  nullable members (`client_order_id`, `causation_id`) left out; the error
  classes gain `decimal_out_of_range`. Consumers sync revision 3; no receipt is
  written.
- **The runner refuses to sign identifiers and decimals its consumer refuses.**
  The consumer rejects an identifier (venue, venue trade, order and position
  ids, client order id, instrument, order type and category, balance asset, fee
  id and kind, watermark, reconciliation period) that is blank, longer than its
  bound in UTF-8 bytes (64, 128, 256 or 512 by field), or carries a control
  character, and it holds decimals in a type with a 96-bit mantissa and at most
  28 fractional digits. A fact carrying such a value was signed and then
  refused at ingest together with its whole batch. Every wire identifier and
  every wire decimal is now checked against those bounds before signing; until
  now only cash flows were. A value derived from a conversion rate with more
  than 28 fractional digits (1 / 60000 has 32) is now refused when it reaches a
  fact instead of being signed; arithmetic off the wire is unchanged.
- **Consumers pin contract revisions instead of exchanging receipts.**
  `docs/authority/contract-revisions-v1.json` lists each contract other
  repositories vendor with its revision, wire fingerprint, assets and vectors.
  The strategy contract generator no longer requires the two consumers'
  acceptance receipts or names their commits, and no longer writes the strategy
  handoff receipt; that receipt and the two vendored consumer receipts stay as
  historical evidence and are checked only for shape. A wire change now raises
  the contract revision and ships updated vectors, with no new receipt.
- **The contracts Custos consumes are pinned by revision too.** The deployment
  service's strategy release resolution, runner safety policy, runner machine
  request, runner NATS transport authority and runner deployment command assets
  are synced by `scripts/contract_vendor.py` at revision 1 and recorded in
  `docs/authority/vendor/contract-pins-v1.json`; `make check-authority` and the
  release workflow check them offline. This vendors the producer's current
  bytes: the safety policy schema now lists the `VUSDC`, `VBTC` and `VETH`
  settlement currencies, and the NATS transport authority golden grants the
  strategy-signal publish subject. The runner command and machine-request
  consumer indexes and receipts, and the receipts vendored from the deployment
  service, stay as historical evidence checked only for shape; they no longer
  pin current source or vendored bytes, so editing a consumer source file no
  longer fails the authority gate. `scripts/generate_runner_machine_request_consumer_assets.py`
  is removed.
- **Containment and stops back off when the venue refuses a cancel.** Until
  now a refused cancel was sent again on every pass of containment or a stop,
  with no pause and no limit. On a venue that no longer held the orders this
  became a stream of requests that never ended, and NautilusTrader's warning
  for each repeated cancel made the container log grow quadratically, to many
  gigabytes in hours. Each refusal is now read before the order is asked
  about again:
  - an order already waiting for its cancel is never cancelled again; if no
    answer comes within 15 seconds the venue is asked for the order;
  - an order the venue does not know is no longer cancelled; the venue is
    asked for it at once and 10 and 20 seconds later, and 40 seconds after
    the last answer it is left to reconciliation. On testnet and live the
    engine now also checks open orders against the venue every 10 seconds
    and acts on an order missing three times in a row;
  - a rate limit pauses every safety request on that account (cancels,
    closes and queries) for 60 seconds, doubling up to 600, and never falls
    back to cancelling everything;
  - a connection failure pauses the account for 5 seconds, doubling up to
    120, and the order is given up after 10 retries;
  - any other refusal retries that order after 2 seconds, doubling up to 60,
    and gives up after 5 retries.
  A flatten stop cancels its orders one at a time instead of all at once, so
  each keeps its own back-off, and the back-off survives the stop being tried
  again. Only SoDEX refusal texts are classified; on Binance and OKX every
  refusal is handled as "any other refusal". On SoDEX the safety path also
  keeps to 10 requests at once and then one a second per account. An order
  given up on still counts as unconfirmed: containment does not report it
  confirmed and the stop reports it in `residual_orders`.
- **A stop runs once, and the guard waits for it.** A second stop of the same
  deployment waits for the one already running, and a caller that gives up
  waiting no longer cancels the stop. The offline lane's exposure guard logs
  `offline_exposure_stop_in_progress` (formerly
  `offline_exposure_stop_unconfirmed`) while a stop it started is still
  running, and retries a stop that ended with the deployment still held after
  15, 30, 60, 120 and then every 300 seconds, logging
  `offline_exposure_stop_failed` with the attempt number. A failed stop no
  longer makes the whole lane exit.
- **Dust no longer trips the breaker or keeps containment from confirming.**
  A holding below the smallest order its pair accepts (under the minimum
  order quantity, or worth less than the minimum notional when a price is
  known) cannot be sold or closed. Containment and a flatten stop now treat it
  as flat: they send no close for it and do not wait for it. Without a price,
  it is left out of the equity and exposure the breaker, readiness check and
  engine status use, so it no longer leaves the status unreliable and trips
  the breaker. Any other unpriced holding still fails closed, and a nonzero
  unpriced balance now names the conversion it lacks,
  `asset_conversion_unavailable:<asset>/<currency>`. Signed valuations do not
  change: while unpriced dust is held they are withheld, and the runner signs
  a `portfolio_dust_unpriced` runtime log fact each time the dust changes. On
  OKX, where one minimum order can be worth tens of dollars, dust is valued
  like any other holding. `position_count` now counts the positions the
  engine holds, dust included, instead of reporting 0 whenever the status is
  unreliable.
- **Containment and a preserve stop judge an order by what it does to the
  position.** An open order is kept as risk-reducing when it reduces the
  strategy's own position, whether or not it carries `reduce_only`; before,
  only the flag counted, so a spot exit order without it was cancelled as if
  it added risk. An order that cannot be judged is treated as adding risk.
- **Signed facts take an order's direction and role from the same judgement.**
  An order the runner's order gate judged as reducing the strategy's position
  is signed as `direction: flat`, with the role `protective_stop` for stop,
  take-profit and trailing order types and `position_reduction` otherwise.
  Other orders are signed as `long` or `short` entries. Before, a sell without
  `reduce_only`, such as a spot exit, was signed as a short entry. When the
  order gate holds no judgement for the order or cannot be asked, the runner
  falls back to the `reduce_only` flag and signs an
  `order_role_inference_unavailable` runtime log fact. The RunnerFact
  contract does not change.

### Fixed

- **The RunnerFact batch schema names the subject a runner publishes on.** Its
  `x-custos-invariants.subject` read
  `crucible.runner_fact.{trading_mode}.{tenant_id}.{runner_id}.{deployment_instance_id}`,
  a superseded shape the runner never publishes on and the deployment service
  refuses. It now reads `crucible.runner.fact.v1.{tenant_id}.{runner_id}.{trading_mode}`,
  the subject `RunnerFactAuthority.subject` builds. The schema, its sidecar and
  the RunnerFact asset index change; no wire field changes.
- **The documentation site names the same RunnerFact subject.** The consumer
  guide and the NATS subject reference, in English and Simplified Chinese,
  still showed the superseded subject; they now show
  `crucible.runner.fact.v1.{tenant_id}.{runner_id}.{trading_mode}` and say that
  the deployment instance travels in the signed batch header. The disclosure
  gate's exemption for the subject literal follows the new spelling, and its
  self-test now refuses the superseded one.
- **Independent venue ledger reads name the runner in their User-Agent.** The
  SoDEX and OKX ledger transport sent no User-Agent, so urllib's default
  `Python-urllib/<version>` went out and the SoDEX gateway answered 403, even on
  its public endpoints: start-up reconciliation failed with
  `venue ledger request failed` on testnet and would on live. Every read now
  sends `custos/<installed custos-runner version>`, kept when a caller adds
  headers and replaced only when a caller names its own User-Agent. The
  Binance ledger, which hard-coded `custos-runner/0.3`, sends the same value.
- **Orders denied before they reach the venue are settled.** An `OrderDenied`
  was not handled by the toolkit at all: an entry's capital stayed reserved, a
  denied close left the in-flight gate shut, and a denied stop did not pause new
  risk. The toolkit now handles it like a rejection of the same order: an entry
  returns its reservation, a close reopens the gate after a short cooldown and
  counts towards the halt, a stop is removed and pauses new risk, a
  take-profit level is released for retry. A local denial does not arm the
  escape hatch or cancel every open order.
- **SoDEX rate limits and transport failures are server errors.** The adapter's
  `venue returned HTTP 429 …`, `HTTP 500` and `transport failed` texts fell to
  the logic tier, which cancelled every open order on an already throttled
  account. They now back off as server errors.
- **A cancel by order id is audited with that id.** The `cancel_requested` line
  recorded `order_id=None` when the runner cancelled by client order id; it now
  records the id and looks the instrument up in the cache.
- **Each pricing and tick stream is subscribed once and unsubscribed on stop.**
  A strategy whose tick monitoring and pricing wanted the same stream subscribed
  it twice, and nothing was unsubscribed when it stopped.
- **The orphan sweep recognises a cash account's plain exits and stops.** The
  sweep only looked at reduce-only orders, so once spot exits went out plain an
  orphaned exit would never have been cancelled. It now also treats this
  strategy's sell orders on a cash account as closing orders; other strategies'
  orders, buy orders, and accounts it cannot read are handled as before.
- **A spot exit sells what the account can sell and leaves the starting dust.**
  NautilusTrader's position can read larger than the base balance when the fee
  is taken in base, so a full exit asked for more than was held and was refused.
  On start the toolkit records the part of each pair's free base balance below
  one step and logs `spot_reserved_remainder`. Bar exits, tick exits and
  containment then sell at most the free balance less that remainder, floored
  to the step, and an exit that would fall below the pair's minimum quantity or
  notional is not sent and says why. A recovered position that is dust gets no
  stop, no tick monitoring and no exit, and logs `dust_left_alone`. The dust
  rule and the sellable quantity live in `custos_toolkit.position.dust`, shared
  with the runner, with boundary vectors both sides test against.
- **An exit that carries an amount sells that amount.** A partial exit signal's
  `amount` was ignored and the whole position was sold. The amount is now read
  as a quote-currency notional, converted at the bar's close, floored to the
  pair's step and capped at the position; an exit without an amount still
  closes the position.

## [0.7.0] - 2026-10-05

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.7.0`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`@v0.7.0`; a runner or deployment service that trusts releases published through
it lists that tag as the workflow identity. The engine (`2.0.0rc5+sodex.2`) and
the matching strategy toolkit (`0.1.0rc9`) are those of 0.6.2; strategy
repositories do not need to move. The runner state database is unchanged.

Minor, not patch, with two **Breaking** changes: the capability manifest gains a
required `runtime` object, with new contract assets, and a capability receipt
published by an earlier release no longer starts a runner. A runner run from the
container image needs `CUSTOS_RUNTIME_IMAGE_DIGEST` to declare that image. A
deployment service that consumes the capability manifest must take this
release's contract assets; once it requires the `runtime` object, a runner on an
earlier release can no longer publish its capability. Move runners to 0.7.0,
publish the capability again, then restart.

### Changed

- **Breaking:** a runner capability declares the runtime it runs, as a required
  `runtime` object in the capability manifest: `distribution`, `image_digest`,
  `source_revision`, `engine` and `engine_version`. `publish-capability` writes
  it from what the publishing process observes and refuses a manifest that
  already carries a different one. The signed lane starts only when its capability
  receipt declares the runtime running now, so a receipt published by an earlier
  release no longer starts a runner: publish the capability again, then restart.
  After changing the image or the engine, publish again before restarting.
- **Breaking:** a runner running from the container image must be given the
  image's multi-platform index digest in `CUSTOS_RUNTIME_IMAGE_DIGEST`
  (`sha256:` and 64 lowercase hexadecimal digits). The runner reads the image's
  source revision and the installed NautilusTrader version itself, and refuses to
  publish or start when the variable is set but the image was not built from a
  commit. Without the variable, as when running from source, the runtime is
  declared `development` with no digest and no revision; its facts never qualify
  a runtime. The variable is not the live admission digest: live still requires
  `--runtime-image-digest` with its promotion receipt, and the capability must
  declare that same image.
- Publishing a capability and starting the signed lane need the NautilusTrader
  engine installed, since the runtime names the engine version.

### Fixed

- A strategy that closes and reopens a position on the same instrument under a
  netting account now signs each closed lifecycle under its own `position_id`.
  NautilusTrader keeps one position id per instrument and strategy under netting
  and reuses it on every reopen, and the runner derived `position_id` from that
  id alone, so every later close of the instrument repeated the first close's
  identity and the deployment service refused to settle it. The identity now
  also covers the order that opened the lifecycle and the instant it opened. The
  wire shape of `position_closed` is unchanged; a replayed close still derives
  the same fact. The RunnerFact batch schema now states this contract in the
  description of `position_id`: it identifies exactly one position lifecycle.
- **Every signed time is written in one RFC 3339 form.** Times in runtime log
  facts, capital-basis observations and deployment lifecycle facts were written
  with a fixed nine-digit fraction (`.632000000Z`) or with six digits
  (`.632000Z`), while the deployment service writes the same instant as
  `.632Z`: no fraction for a whole second, otherwise the shortest of three, six
  or nine digits that keeps every non-zero digit. They now use that form, as
  every other signed fact already did. The same rendering applies when the
  runner checks the digest of a NATS transport credential; a credential whose
  times fell on a whole millisecond was refused with
  `runner NATS authority digest mismatch` and is now accepted. Wire values stay
  valid RFC 3339 and parse to the same instant.
- **A strategy signal's `input_digest` commits to the `occurred_at` it is signed
  with.** The digest input used the event time with a fixed nine-digit fraction,
  while the signed `occurred_at` carries the form above at microsecond
  precision. Both are now the same string. As a result, **the same signal has a
  different `input_digest` than under 0.6**; a consumer that compares digests
  across the upgrade must not treat that as a changed signal. Signal identity
  (`fact_id`, `trace_id`) and every other field are unchanged.

### Known limitations

- The description of `position_closed.position_id` in the RunnerFact batch
  schema says the derivation applies under a netting account. The runner derives
  `position_id` the same way under every account type, and the derivation also
  covers the deployment's fact stream scope. The description will be corrected
  in a later release.
- `position_id` is unique only while the engine position id, the order that
  opened the lifecycle and the instant it opened, at microsecond precision, are
  unique together. If a partial fill of one order opens a lifecycle, another order
  closes it, and the rest of the first order opens the next lifecycle within the
  same microsecond, both lifecycles carry the same `position_id`. The deployment
  service then refuses the second close as a reused identity: nothing is settled
  twice, but settlement of that instance stops. Many venues stamp fills only to
  the millisecond, so the window is narrow but not zero. A later release adds the
  opening fill's trade id to the derivation, which changes `position_id` values
  again.
- A passing build, health probe or sandbox run does not establish production
  readiness.

## [0.6.2] - 2026-10-03

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.6.2`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`@v0.6.2`; a runner or deployment service that trusts releases published through
it lists that tag as the workflow identity. The engine (`2.0.0rc5+sodex.2`), the
matching strategy toolkit (`0.1.0rc9`) and the contract assets are those of
0.6.1; deployment services and strategy repositories do not need to move. The
runner state database is unchanged.

A stop that holds a position now confirms its terminal valuation when the read
is otherwise reliable. What a confirmed valuation promises is the type of what
the read takes in: no input arrives as a binary float. On a margin account the
equity includes unrealized PnL that NautilusTrader computes in binary floating
point and rounds to the settlement currency, and in a simulated account the
balance carries realized PnL computed the same way; no bound on that rounding
is promised. See [Decimal money arithmetic](https://custos.alephain.com/trust-model/exact-money-arithmetic).

### Fixed

- **A stop that still holds a position can confirm its terminal valuation.**
  The stop-boundary read refuses inputs that arrive as binary floats, and it also
  fetched each position's opening average, which NautilusTrader reports only as a
  float. Every stop that held a position, on a margin or a cash account, was
  therefore signed `valuation_unconfirmed` with `valuation_unreliable`. The
  terminal valuation carries equity and, per position, quantity, mark price and
  currency; the boundary read now reads only those and leaves the cost basis out.
  Periodic reads, including the valuation checkpoint, still carry the average.
  An input the boundary does read that arrives as a float is still refused.

## [0.6.1] - 2026-10-03

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.6.1`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`@v0.6.1`; a runner or deployment service that trusts releases published through
it lists that tag as the workflow identity. The engine (`2.0.0rc5+sodex.2`), the
matching strategy toolkit (`0.1.0rc9`) and the contract assets are those of
0.6.0; deployment services and strategy repositories do not need to move.

The runner state database gains one table, created at the first start. Its
schema version is unchanged, and a 0.6.0 runner still opens a database that has
it.

### Changed

- **An unbound kept stop is logged once, not at every restart.** A stop, pause
  or archive kept for an instance the capability does not bind can stay kept
  for good, for example when the instance was stopped before it was ever bound.
  `durable_command_recovery_skipped` is now logged for it at the first restart
  that finds it unbound, and again only for a newer generation or a changed
  reason; a small table in the runner state database remembers which. A kept
  start that is unbound is still logged at every restart. The command is kept
  and reported as before.

### Fixed

- **A restart recovery that meets an unavailable dependency is retried.** A
  kept command recovered after a restart has no delivery that could be
  redelivered, so a start that failed for a reason that may pass (an artifact
  registry dropping one blob request, a release service not answering yet) was
  logged once and left until the next restart. It is now retried on the
  schedule a delivered command gets, logging
  `durable_command_recovery_retry_scheduled` with the reason code, the error
  message of the runner's own dependency error and the types of its causes. A
  start still failing after the last attempt is refused and reported as
  `retry_exhausted`; a stop, pause or archive still failing stays kept. A newer
  command for the instance cancels a recovery waiting to retry.

## [0.6.0] - 2026-10-02

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.6.0`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`@v0.6.0`; a runner or deployment service that trusts releases published through
it lists that tag as the workflow identity. The engine (`2.0.0rc5+sodex.2`) and
the matching strategy toolkit (`0.1.0rc9`) are unchanged; strategy repositories
do not need to move.

Minor, not patch: RunnerFact V1 gains a fact kind, and lifecycle outcomes for a
start that could not be carried out change their reported state. A deployment
service that consumes RunnerFact must take this release's contract assets
before it issues a runner a capability that declares terminal valuation, and
must accept `stopped` on the outcomes described under Changed.

### Added

- **A signed stop carries the instance's terminal valuation.** RunnerFact V1
  gains `RunnerInstanceTerminalValuationFact.v1`, a settlement fact committed in
  the same batch as, and directly after, the lifecycle fact of an applied stop.
  It is either `confirmed`, with equity, open positions and the oldest price time
  read at the stop boundary (after the node's run ended and before it was
  disposed), or `valuation_unconfirmed`, with the valuation nulled and one
  `reason_code` chosen by a fixed precedence. A month close the stream still owed
  is committed first, and the instance's fact stream is sealed afterwards: only
  its archive may follow. Before this, an instance stopped mid-month received no
  settlement close, and the last periodic equity snapshot missed whatever changed
  before the stop.
- **The fact is opt-in through the capability.** The runner produces it only
  when its capability receipt declares the settlement flag
  `terminal_valuation: "v1"` together with the new kind; a capability without it
  keeps committing the lifecycle fact alone, and a receipt issued before the flag
  still loads. A manifest that declares the kind without the flag, or the flag
  without the kind, is refused.
- **Contract assets.** The RunnerFact batch schema, the capability manifest and
  its receipt golden, the parity matrix, the asset index and a new
  `runner-fact-terminal-boundary-golden-v1.json` change or are added. The
  single-batch golden keeps its shape and fact content, but its header digest
  and signature and the signing preimage change with the capability manifest; a
  consumer that pins these assets takes them together with this release.
  Historical receipts are unchanged.
- **The strategy toolkit gains `strategy_registration_scope()`**, a registry
  private to the code it wraps. The runner loads every verified artifact inside
  its own scope, so two artifacts that register the same strategy name from
  different sources, such as a new version of a strategy, load one after the
  other in one process instead of the second being quarantined. Within one
  artifact, one name registered from two sources is still refused. Outside a
  scope (backtesting, the offline lane) nothing changes.
- **A local image can be built on a reviewed engine wheel.**
  `make docker-build-local-v030` accepts `LOCAL_NAUTILUS_WHEEL`, with its
  SHA-256 and engine source revision, checks the wheel's digest, name and version
  before installing it over the locked runtime, and labels the image with both.
  It is for local development only; the release lock and the published image are
  unchanged.

### Changed

- **A start the runner cannot carry out is refused and reported, not
  quarantined.** A runner process runs one instance at a time. A start for a
  second instance is now refused before its artifact is loaded, with
  `runtime_capacity_rejected:runner_engine_occupied`, and signed as a
  `retry_exhausted` lifecycle outcome; the running instance is untouched. A start
  that arrives while the running instance is being stopped, including while its
  node is still being reaped, is retried and goes ahead once the node is
  released.
- **A command the runner cannot yet sign for is kept and acknowledged.** The
  capability receipt is read once at startup; a command for an instance it does
  not cover used to be loaded anyway, and its refusal, which could not be signed,
  was negatively acknowledged again and again, holding every later command
  (including a stop) behind it. The command is now acknowledged, kept as the
  desired state and logged as `runner_command_awaiting_capability_binding`;
  nothing is loaded or started. Acknowledgement now has three outcomes: applied,
  refused, and kept awaiting a binding.
- **Terminal lifecycle outcomes report `lifecycle_state: "stopped"`.** Every
  terminal outcome the lifecycle supervisor commits, including a refused or
  failed start, reports the state the runner observes after it stopped the
  engine or never started it, rather than the state the command asked for.
- **Stop timeouts change meaning.** A run that ignores the graceful stop is
  cancelled; one that also outlasts the cancellation may still be running, so
  nothing is committed: the stop is recorded as awaiting its reap and the
  delivery is acknowledged rather than retried into exhaustion. When the node is
  reaped the stop commits with `stop_timeout`. An applied stop therefore always
  means the node is no longer running, and one stop command ends once.

### Fixed

- **A restart reports what it cannot start.** A runner restarting with several
  instances to recover used to recover them concurrently, racing for the one
  engine node, and a final failure was only logged locally while the control
  plane kept seeing the instance as running. Recovery now runs one instance at a
  time, the instance that was running first; a final refusal (an artifact or
  authority rejection, a quarantined activation, an occupied runner) is
  committed as `retry_exhausted` and signed.
- **A kept stop, pause or archive is reported once a restart covers its
  instance.** After a restart whose capability covers the instance, the kept
  command is applied and its signed lifecycle outcome reported exactly once. A
  kept command that a newer command for the same instance has replaced is not
  reported, and recovering it never stops the newer generation.
- **A stop whose node outlived the process is signed as a process exit.** A
  stop still awaiting its reap when the process ended is settled after the
  restart with `process_exit_before_confirmation`. The same reason, with
  `stop_effective_at` null, now applies to a stop that finds no node for an
  instance last applied running in an earlier process and never started in this
  one: that node ended with the earlier process, at a moment nobody observed. A
  stop after a pause, or after a node that ended inside this process, keeps
  `engine_not_running_at_stop`.

## [0.5.2] - 2026-09-29

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.5.2`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`@v0.5.2`; a runner or deployment service that trusts releases published through
it lists that tag as the workflow identity.

### Fixed

- **A spot deployment is no longer stopped on its first fill.** A spot venue
  publishes no mark price, and SoDEX spot publishes no order book either, so
  the runner had no price for a spot position or balance: on 0.5.1 a SoDEX spot
  deployment's first fill tripped the fallback breaker within seconds, and the
  runner flattened the position and stopped the deployment. The portfolio
  snapshot, the cash account's balance conversion and the order valuation now
  take the mark, then the mid, then the last trade; with none of the three the
  snapshot still fails closed and the order is still refused.
- **The strategy toolkit subscribes a spot pair's trades rather than its mark
  price.** A perpetual keeps its mark price. SoDEX spot answered the mark
  subscription with an error every five seconds, and the last trade the runner
  now values at is only there when the trades are subscribed.

## [0.5.1] - 2026-09-29

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.5.1`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`@v0.5.1`; a runner or deployment service that trusts releases published through
it lists that tag as the workflow identity. It is the first published release on
the 0.5 line: the `v0.5.0` tag exists, but its release run stopped at the runtime
contract gate and published no image, no signature and no release notes. The
engine, the toolkit match (`0.1.0rc9`) and the contracts are those described
under 0.5.0.

### Fixed

- The support policy lists the 0.5 line (first release 2026-09-29, EOL
  2027-09-29). The release gate refuses a released line without a support
  window, and the table had no row for it.

## [0.5.0] - 2026-09-29

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.5.0`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`@v0.5.0`; a runner or deployment service that trusts releases published through
it lists that tag as the workflow identity. The strategy toolkit that matches it is
`0.1.0rc9`, built from the same engine; a strategy repository moves to both
together, since a release built on `0.1.0rc8` names the previous engine and is
refused.

### Changed

- **The engine is NautilusTrader `2.0.0rc5+sodex.2`.** The runner image, the
  `custos-strategy-toolkit-nautilus` distribution and the publisher's build
  environment install the fork release `guild-v2.0.0rc5+sodex.2`, pinned by the
  sha256 of each platform wheel. The V1 strategy contracts change the
  `engine_version` constant in place; a strategy release, a consumer receipt
  or a golden that still names `2.0.0rc5+sodex.1` is refused. What changed in
  the engine: SoDEX historical bars carry the venue's real timestamps and the
  forming bar is dropped, so a strategy's warmup request on SoDEX no longer
  comes back empty; amendments go through the venue's replace route; the
  execution client proves at startup that the wallet lists the key it signs
  with; commission is charged at the account's own rates.
- **RunnerFact V1 venue ledger snapshots carry cash flows and wallet scope.**
  The contract changes in place; a consumer must take the new schema and golden
  together with this release.
  - A chunk has a fifth section, `cash_flows`: internal and sub-account
    transfers, transfers to and from another user of the venue, deposits and
    withdrawals. Amounts and fees are never negative; `kind` gives the
    direction. A withdrawal carries its receiving `destination` when the venue
    reports one.
  - Every balance names its `wallet_type` and `sub_account`; the manifest
    carries the snapshot's `sub_account` and a `cash_flows_count`.
  - `completeness` gains `cash_flows_complete`, reported separately from the
    other four flags. Collectors report cash flows as empty and incomplete
    until transfer history is collected.
  - Valuation reads one declared wallet; evidence that supplies valuation
    balances without naming their wallet is refused.
  - A `cash_flow_id` is at most 256 UTF-8 bytes with no control characters,
    and a cash-flow `amount` or `fee` must fit a 96-bit mantissa with at most
    28 fractional digits. Zero is always written as `0`, never `-0`.

## [0.4.2] - 2026-09-27

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.4.2`
and as source; there is no PyPI package. Call the reusable publishing workflow at
`@v0.4.2`; a runner or deployment service that trusts releases published through
it lists that tag as the workflow identity.

### Fixed

- The publisher accepts GitHub's immutable OIDC subjects, in which each name
  carries its numeric id (`repo:owner@1/name@2:ref:refs/heads/main`). A
  repository with immutable subjects enabled could not publish: its release
  stopped at assembly. A refused subject is now quoted in the error.

## [0.4.1] - 2026-09-27

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.4.1`
and as source; there is no PyPI package. It fixes the strategy release publisher,
which the first release built from a strategy template could not get through.
Call the reusable workflow at `@v0.4.1`; a runner or deployment service that
trusts releases published through it lists that tag as the workflow identity.

### Fixed

- The publisher no longer takes a template strategy's section titles, such as
  `parameters._section`, for parameters; a config that declares no parameters
  is refused.
- The publisher's build environment installs `msgspec`, which every release
  declares as a dependency and template strategies import; strict typing of a
  template strategy failed without it.

## [0.4.0] - 2026-09-27

It ships as the signed container image `ghcr.io/the-alephain-guild/custos:v0.4.0`
and as source; there is no PyPI package. Its headline is that strategy releases
no longer come from one producer: any strategy repository can publish signed
releases through Custos's reusable publishing workflow, and runners trust the
producers their operator lists. Two changes need action from a consumer, each
marked **Breaking** below: list the development producers a runner accepts, and
rebuild releases whose manifest lacks `trading_scope`.

### Added

- **Strategy release publisher.** The package `custos-strategy-publisher`
  (`packages/custos-strategy-publisher`, command `custos-strategy-release`)
  builds a strategy's release twice and refuses a difference, type-checks it
  strictly against the pinned toolkit and engine, signs it keylessly through
  Sigstore's public instance and publishes it to the producer's own GitHub
  Container Registry package. It derives every name a release carries from the
  strategy template's layout, `strategies/<category>/<name>`.
- **Reusable publishing workflow.** `.github/workflows/publish-strategy-release.yml`
  (`workflow_call`) publishes for the repository that calls it. Its jobs hold
  only what each needs: reading the signing identity, building without write
  access, and signing and publishing. The signing certificate names this
  workflow at the tag it was called with and the calling repository; a runner
  trusts a producer by that pair.
- `release-policy issue` accepts more than one producer: repeat `--issuer`,
  `--workflow-identity` and `--source-repository` together, once per producer.
- `start --development-producer-repository OWNER/REPOSITORY` (repeatable, or
  `CUSTOS_DEVELOPMENT_PRODUCER_REPOSITORIES`) lists the repositories whose
  sandbox-only development sources the runner accepts.

- The offline lane publishes local telemetry for the operator's own tools:
  a snapshot of each running deployment's status, open positions and open
  orders every 10 seconds on
  `arx.<tenant>.telemetry.<runner-label>.<spec-id>.snapshot`, and each fill and
  closed position on `.fill` and `.position_closed`. It is unsigned and best
  effort, it is not RunnerFact evidence, and nothing in the lane reads it.
- The offline lane's observed stream keeps at most 10,000 messages per subject;
  `nats bootstrap --profile standalone` brings an existing stream up to the bound.

### Fixed

- The offline lane stops on SIGTERM and SIGINT. It used to ignore SIGTERM until
  its supervisor killed it, and a stop it did notice left every deployment
  running until the process died, so a strategy's own stop handler -- which
  cancels the orders it left resting -- never ran. Each running deployment is now
  stopped through the engine within 75 seconds, its status is published as
  `stopped`, and the process exits non-zero when a deployment could not be
  confirmed stopped. Give the container a stop grace period above 75 seconds.

### Changed

- Releases ship on GitHub only. The release workflow no longer has a PyPI
  job, and the post-publish check `make verify-release` verifies the signed
  image alone.
- **Breaking:** a signed-lane runner no longer accepts development sources from
  a producer named in its code. List each accepted repository with
  `--development-producer-repository`; with none listed, development
  deployments are refused. The release contract (`StrategyReleaseBomV1`, the
  signed statement and the detached attestation) is now owned by Custos, with
  every producer publishing under it; schema identifiers are unchanged.
- **Breaking:** `StrategyManifestV1` requires `trading_scope` --
  `{"connector": ..., "pairs": [...], "leverage": ...}` -- the connector, pairs
  and leverage the release was validated to trade. A release whose manifest has
  no `trading_scope` is refused; rebuild and republish it.
- A signed deployment runs only on the trading scope its strategy declares. The
  runner compares the strategy's connector, claimed instruments and leverage
  with the deployment's before the engine starts, and quarantines a mismatch at
  once with `strategy_trading_scope_mismatch`. A signed strategy config may not
  carry its own `trading` section.

### Known limitations

- The make targets `docker-build-local-v030` and `verify-local-v030` keep their
  names; they build and check `custos-runner:v0.4.0`.
- OKX and SoDEX do not route through the venue proxy yet; a deployment on them is
  refused while a proxy is configured. SOCKS proxies are not supported.
- Docker image bytes are not reproducible bit for bit.
- A passing build, health probe or sandbox run does not establish production
  readiness.

## [0.3.0] - 2026-09-25

The first published release. It ships as the signed container image
`ghcr.io/the-alephain-guild/custos:v0.3.0`, verified by digest against the full
runtime gate before the stable tag was applied, and as source. There is no PyPI
package. The entries below this one describe source revisions that were never
published as artifacts; an earlier, unpublished 0.3.0 entry dated 2026-07-12 is
replaced by this one.

### Added

- A NautilusTrader 2.0 runtime (`nautilus-trader==2.0.0rc5+sodex.1`) hosted on
  `LiveNode`, with the connectors `binance`, `binance_perpetual`, `okx`,
  `okx_perpetual`, `sodex` and `sodex_perpetual`. Live trading additionally
  requires signed promotion evidence; see [release status](https://custos.alephain.com/release-governance/release-status).
- The signed lane: desired state is accepted only as signed commands verified
  byte for byte, and the desired and applied state, leases and outcomes are kept
  in the local runner database so a restart resumes where it stopped.
- Signed RunnerFact V1 reporting through a durable outbox: fills, equity and
  position snapshots, heartbeats, lifecycle, runtime logs, and reconciliation
  evidence (venue ledger snapshots, valuation checkpoints, period close).
- Local safety that keeps working while the control plane is unreachable: the
  fallback breaker and the signed runner safety policy's `max_total_notional`
  ceiling, enforced where orders leave the strategy.
- The offline lane for sandbox and testnet strategy verification:
  `arx-runner deployment validate`, `publish` and `schema`,
  `arx-runner nats bootstrap --profile standalone` and
  `arx-runner identity standalone`. Live is refused on this lane.
- `arx-runner credential`, `nats-transport`, `publish-capability` and
  `release-policy` for machine identity, transport and capability authority.
- `CUSTOS_VENUE_PROXY_URL` sends Binance market data, execution and ledger
  traffic through an `http://` or `https://` forward proxy. The address is read
  from the environment and logged only as scheme, host and port.

### Changed

- **Breaking:** an offline deployment spec must declare `"spec_version": 2`. A
  runner refuses any other version and names the version it accepts;
  `arx-runner deployment schema` prints the schema it validates with.
- **Breaking:** the offline spec no longer carries `connector`, `pairs`,
  `leverage` or `strategy_config`. They come from the `trading` section of the
  strategy's `config.yaml`, which must set `trading.leverage` explicitly.
- **Breaking:** the simulation engine is `--engine sandbox-sim`; the earlier
  `noop` spelling never shipped.
- After a restart the runner becomes ready, reports and accepts commands first,
  and recovers each deployment in the background. A newer command, including a
  stop, cancels an in-flight recovery; a deployment that exhausts its restart
  budget is quarantined without ending the runner.
- A heartbeat reports `online` only once the deployment's engine is ready and
  its state reliable; a deployment still starting reports `degraded`.
- The base install supports Python 3.11; the NautilusTrader runtime requires
  Python 3.12.

### Fixed

- Sandbox Binance spot uses the public JSON market data feed, which needs no
  credentials.
- Warmup history requests start on a whole microsecond instead of emitting a
  precision warning.
- Many execution, risk and reconciliation corrections made while hardening the
  runtime, including preserved breaker and restart state across restarts,
  confirmed containment on stop, reservation release by unfilled quantity, and
  independent cash and perpetual valuation for reconciliation.

### Security

- The image runs as a non-root user. Its stable tag names the same digest that
  passed the runtime gate, signed keyless with cosign; see
  [signed release verification](https://custos.alephain.com/trust-model/signed-release-chain).

### Known limitations

- OKX and SoDEX do not route through the venue proxy yet; a deployment on them is
  refused while a proxy is configured. SOCKS proxies are not supported.
- Docker image bytes are not reproducible bit for bit.
- A passing build, health probe or sandbox run does not establish production
  readiness.

## [0.2.0] - 2026-07-11

The 0.2.0 release combines a clean-break CLI redesign with the
distribution-and-contract-versioning work. Existing 0.1.x operators
must run through [`docs/upgrade-path.md`](docs/upgrade-path.md) — the state
namespace has moved from `~/.custos/` to `~/.arx/` and the legacy
`SopsAgeVault` multi-credential-in-one-JSON sops file has been replaced by
per-key `.enc` files under `~/.arx/vault/`.

### Added

- `[project.scripts].arx-runner` — single console-script entry
  (`arx-runner enroll` / `arx-runner vault put | verify | list` /
  `arx-runner start`) dispatching through `custos.cli.subcommands:main`.
- Multi-stage `Dockerfile` — Python 3.12-slim `builder` + slim `runtime`,
  non-root `USER 1000:1000`, `VOLUME ["/home/custos/.arx"]` for persistent
  state, OCI provenance labels (`org.opencontainers.image.*`). Published as
  `ghcr.io/the-alephain-guild/custos:v0.2.0`.
- Sigstore keyless wheel signing — `.github/workflows/scripts/sign-wheel.sh`
  emits `<wheel>.sigstore` bundles verifiable against the tag-driven
  cert-identity via `sigstore verify identity`.
- Cosign keyless docker-image signing — `.github/workflows/release.yml`
  `sign-docker` job attaches an OIDC signature to the pushed image.
- 8-job release workflow — build-wheel → sign-wheel → build-docker →
  sign-docker → publish-pypi → publish-ghcr → verify-release →
  release-notes. Triggered by `v[0-9]+.[0-9]+.[0-9]+` stable tags only;
  RC tags run on a separate pre-release workflow.
- `docs/lts-commitment.md` — LTS window (EOL ≥ 12 months per minor line),
  security patch SLA (30 days), release cadence (quarterly best-effort),
  key-rotation protocol, deprecation grace window.
- `docs/upgrade-path.md` — 0.x → 1.0 promote checklist and minor-line
  upgrade template.
- `docs/reproducible-build.md` — `SOURCE_DATE_EPOCH` + `uv.lock` freeze,
  double-build bytes-identical verification.
- `docs/gateway-contract/v1/` — JSON Schemas for the four CustosGateway
  payloads (`enrollment`, `deployment_status`, `telemetry_snapshot`,
  `heartbeat`) with a golden-snapshot backward-compat gate.
- `docs/ops/05-deployment.md` §Docker Runtime Volume Mount — append-only
  section documenting `docker run -v ~/.arx:/home/custos/.arx …` and the
  fail-loud message when the volume is missing.
- `CONTRIBUTING.md` + `SECURITY.md` — public-repo façade (test runner,
  PR flow, vulnerability disclosure, Apache-2.0 as-is disclaimer).
- `[project.optional-dependencies].lts` — release-engineering toolchain
  (`sigstore>=3.0,<4.0` + `pytest-docker>=3`).
- `[tool.hatch.build.hooks.custom]` + `hatch_build.py` — reproducible-
  build defence-in-depth hook honouring `SOURCE_DATE_EPOCH`.
- Pytest markers `docker` / `ci_only` / `slow` — registered for the
  distribution-level gates so unregistered marks no longer emit warnings.

### Changed (BREAKING)

- State namespace `~/.custos/` → `~/.arx/`. `~/.custos/enrollment.json`
  and `~/.custos/state/` must be moved before the first `arx-runner
  start` on 0.2.0; the daemon does NOT auto-migrate.
- Vault storage model: the multi-credential-in-one-JSON `SopsAgeVault`
  file is replaced by per-key `.enc` files under `~/.arx/vault/`.
  Existing operators must `sops --decrypt` their old vault manually and
  re-add each key via `arx-runner vault put`.

### Removed (BREAKING)

- Legacy `python -m custos` entry point — now `sys.exit(2)` with a
  pointer to `arx-runner start`.
- Legacy `custos` console script — removed to avoid long-term dual-CLI
  drift; `arx-runner` is the single entry.
- `SopsAgeVault` class and its supporting code paths (the shared vault
  base and audit events are preserved; only the sops-file model is retired).
- `--sops-file` and `--age-key-file` CLI flags.

### Fixed

- No externally reported bugs — 0.2.0 is the first tagged release since
  the initial extraction; the `Fixed` section will populate from 0.2.1
  onwards.

### Security

- No CVEs published against 0.1.x. Vulnerability disclosure now goes
  through GitHub Security Advisories (see `SECURITY.md`) with a 30-day
  best-effort patch SLA (see `docs/lts-commitment.md`).

[Unreleased]: https://github.com/the-alephain-guild/custos/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/the-alephain-guild/custos/releases/tag/v0.3.0
[0.2.0]: https://github.com/the-alephain-guild/custos/releases/tag/v0.2.0
