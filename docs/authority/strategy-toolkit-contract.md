# Strategy toolkit and execution contract

**Status:** authoritative for Custos execution ABI and artifact verification.

## Ownership

Custos owns the strategy execution ABI, toolkit implementation, pre-sign
`StrategyArtifactRefV1`, the local fail-closed verifier, and the release
contract every producer publishes: canonical `StrategyReleaseBomV1`, the signed
`StrategyReleaseStatementV1`, and detached `ArtifactAttestationRefV1`. A
producer owns its strategy source and publishes releases under that contract;
Philosophers-Stone is one producer among those a trust policy lists. Crucible
owns `ArtifactEvidenceV1`, acceptance receipts, StrategyRelease, artifact
selection, DeploymentSpec, effective configuration, and business risk policy.

Which producers are trusted is decided by whoever operates Crucible and the
runner, in their trust policies: Crucible's strategy attestation policy and the
runner's signed release trust policy each list the accepted source repositories
and signing workflow identities, and the runner lists the repositories whose
non-promotable development sources it accepts in sandbox and testnet. No code names a producer. Schema
identifiers keep their existing names, including those that carry a
producer's name, so published evidence stays valid.

The legacy Philosophers-Stone `build-image.sh` to Crucible Python publication
and deployment path remains an independent compatibility lane. It cannot
produce a v1.team receipt or act as a fallback for this contract.

## Runtime and configuration

For platform execution, `deployment_instance_id` is the runtime address. `deployment_spec_id`,
`deployment_spec_digest`, and `generation` are provenance and ordering inputs.
Catalog aliases never authorize or address execution. The fixed entry-point
group is `alephain.strategy_runtime.v1`.

`LocalStrategyExecutionContextV1` is a separate contract-only context for an
independent local run. It carries a local run UUID, account scope, manifest and
effective-config digests, configuration revision, authorization epoch and process
generation. It has no platform deployment fields or generation alias. This
context is provenance, not permission to execute.

The existing `StrategyRuntimeAdapterV1` retains its platform context parameter.
`LocalStrategyRuntimeAdapterV1` uses the local context; both keep the same two
generic parameters and call shape. A dual-capable implementation may accept
`StrategyRuntimeExecutionContextV1`, but the union does not require an existing
platform-only adapter to claim local compatibility.

`StrategyLocalContextSupportV1` describes explicit compatibility with the local
context schema by fixed schema ID and canonical-schema SHA-256. Its declaration
must be bound to the strategy artifact's verified runtime members. Schema and
model availability do not prove artifact compatibility or live readiness; until
that material verification is connected, the runtime loader rejects local and
unknown contexts before importing strategy code. Existing platform context and
artifact schemas retain their current shapes.

The adapter receives final effective config from a verified signed Crucible
command. Custos parses JSON numbers as `Decimal`, rejects duplicates and
non-finite numbers, recursively freezes containers, and recomputes
`effective_config_digest`. Adapters cannot merge defaults or mutate config.

`sha256-canonical-json-v1` uses UTF-8, recursively sorted object keys, preserved
array order, finite Decimal numbers, and no insignificant whitespace.

## Artifact boundary

`StrategyManifestV1` is artifact-local compatibility metadata.
`StrategyArtifactRefV1` (`schema_version: 1`) describes only exact executable
and manifest bytes, runtime artifacts, SBOM, and contract schema available
before signing. It has no bundle coordinate/digest,
certificate/transparency proof, trust-policy identity, release, deployment,
approval, or selection state.

Custos does not define canonical `StrategyReleaseBomV1`. It consumes the strict
PS BOM object and requires a lossless in-memory member projection with
base/contracts, Nautilus, and strategy wheels plus manifest, SBOM, contract
schema, normalized source tree, and every runtime artifact. An attestation
bundle is detached and is never a BOM or ArtifactRef member.

The signed command binds runtime identity, spec provenance, generation,
StrategyRelease id, full BOM object/digest, pre-sign ArtifactRef, accepted
ArtifactEvidence, and effective config digest. No separately serialized member
table may become a second authority.

The PS in-toto/DSSE statement signs producer claims over fixed BOM, artifact and
manifest subjects. After the bundle is immutable, `ArtifactAttestationRefV1`
binds its coordinate/digest. Crucible then verifies the bundle with local policy
and produces post-bundle evidence; that composite evidence digest is not and
cannot be claimed as a subject of the same bundle.

Trust roots and expected issuer/workflow/policy come from signed immutable local
Custos release configuration. Artifact metadata may reference, but cannot
select, trust roots. Verification and safe extraction precede import.

Verification is fail closed across the certificate chain, Fulcio identity and
validity, SCT, DSSE PAE/signature, Rekor entry/body/SET, inclusion proof and
checkpoint. No skip flag, Python or `cosign` subprocess, sidecar, HTTP verifier,
or structurally plausible bundle fallback is a production verification path.

This is the first production contract. There is one active V1 parser, dataclass,
schema, golden set, asset index, and authority entry. Superseded pre-production
shapes are deleted rather than accepted as aliases or fallbacks. Git history
and immutable OCI digests retain audit evidence; runtime code does not.

## Strategy registration scope

A strategy package registers itself by name when it is imported
(`register_strategy`), and the adapter builds it by name (`create_strategy`).
Outside any scope the registry is one per process and refuses a second
registration of a name from a different source; backtesting and the offline lane
use it that way, unchanged.

`custos_toolkit_nautilus.adapter.strategy_registration_scope()` makes
registration and lookup private to the code it wraps: inside it,
`register_strategy`, `unregister_strategy`, `create_strategy`,
`get_strategy_info`, `list_strategies` and `is_registered` act on a registry
that starts empty and is discarded when the scope ends, whether normally or by
an exception, and never reaches the process registry. Discovery does not run
inside a scope, and scopes do not nest.

The runner loads every verified artifact inside its own scope: the import, the
adapter's `build_config` and `build_strategy`, and every later rebuild of the
strategy for an engine restart. Two artifacts whose packages register the same
name from different sources therefore load one after the other in one process.
Within one artifact, one name registered from two sources is still refused, and
that load failure quarantines the activation as an artifact defect.

## Strategy-priced stops

`risk.trade.sl_tp_mode: strategy` is the mode for a strategy that computes its own stop
prices and wants them resting at the venue. In the other modes the toolkit derives the
stop from the configuration. The mode places stops only: there is no take profit, no
trailing, no break-even and no exit on ticks.

### Configuration

| Setting | In this mode |
|---|---|
| `trading.connector` | A perpetual connector that can hold a stop order. Spot, `sodex_perpetual` and `papertrade` are refused when the strategy is built. On testnet and live the venue must also be registered as below, or the run declaration is refused |
| `risk.trade.stop_loss.trailing.enabled`, `risk.trade.stop_loss.break_even.enabled` | Must be `false`; `true` is refused when the configuration is read |
| `risk.tick_monitoring.enabled` | Has no effect. The base configuration has it on, so it is not refused |
| `risk.trade.max_loss_pct` | How far from the average entry a stop may be, as a ratio above 0 and at most 1 |
| `risk.trade.take_profit` | Not used |
| the rest of `risk.trade.stop_loss` | Not used for a stop. `size_type: fixed_risk` still sizes an entry from it, and not from the price the strategy gives its stop |

An entry on the other side is refused in this mode while a position is open; the strategy
exits first. In every other mode the toolkit closes the position with a reduce-only market
order and sends the entry when that close has filled. One order never does both.

### Slots

A stop belongs to a slot. The position-wide slot, `position`, covers the whole position and
grows and shrinks with it. A strategy may add part slots: an entry signal whose metadata
has `protective_slot` set to a name (1 to 8 lowercase ASCII letters or digits) opens or
enlarges the part of that name. A part covers what its own entries filled, at a price of
its own, which is meant to be tighter than the position-wide one so that it triggers
first. A part is covered twice, by its own stop and by the position-wide one, so a part
whose stop is missing still has the position-wide stop behind it. All of them only reduce.

- The first price of a slot is what `protective_stop_price(ctx, slot, average_entry)`
  returns when the slot's first entry fills. `None`, the default, takes the outer bound.
- Later moves go through `protect(ctx, stop_price, slot=..., loosen_reason=...)`. It
  returns a `StopDecision` that says what came of it: `place`, `replace`, `queued`,
  `unchanged` or `refused`, with the price and the reason.
- What the position gains is covered by one more stop at the slot's price; the one that
  rests is not replaced for it. What an exit of the strategy's takes comes off the
  position-wide slot, and off a part only when the parts together would cover more than
  is left. The toolkit does not make a resting stop smaller.
- A stop the venue refuses is placed again on a later bar, at least 30 seconds after.
  Three refusals in a row for one slot pause new risk.

### Price rules

- **The outer bound.** No stop is looser than the slot's average entry times
  `1 - max_loss_pct` for a long, `1 + max_loss_pct` for a short. The average is that of
  the slot's own entries. The bound is rounded to the tick on its tighter side. A looser
  price is placed at the bound, and the decision says `held_to_bound`.
- **Tighten only.** Once a stop rests, a request may tighten it. Loosening needs
  `loosen_reason`, is logged with it and still ends at the bound.
- **After an add.** If an add moves the bound inside the resting stop, the added quantity
  is covered at the bound, and where the venue is registered for replacement the whole slot
  is moved there.
- **Already passed.** A stop price the market has passed cannot rest. The quantity it was
  to cover leaves at the market at once. So it does when the venue refuses the stop for
  that reason. The market is judged by the newest fill or bar close the strategy has seen.

### Moving a stop

A stop is moved by placing the new one first and cancelling the old one once the venue has
accepted the new one. That is only safe where the venue takes a second reduce-only stop
beside the first and lets neither open the other side. Venues where this was shown are
registered in the toolkit, by connector, account kind, position mode and run environment.

**`binance_perpetual` with a margin account in one-way mode is registered in two run
environments today:** the backtest with reduce-only enforced, and testnet. The testnet entry
rests on a measurement against Binance's USD-M futures demo venue, over REST, which is where
and how Custos's testnet mode trades. **Live is not registered**,
because nothing has been measured against the production venue. Everywhere else, live
included, a request that would move a resting stop is refused with
`replacing a resting stop is not available on this venue`, and the stop stays at the price
it was placed at. A strategy must read the returned decision and must not
take a request for a stop that moved. First stops, the cover of an add and exits do not
depend on this. Live is also where the mode is not deployed yet at all, for a reason of its
own ([below](#where-a-strategy-priced-stop-mode-may-run)).

Where a move goes ahead, a new stop not accepted within 30 seconds is given up and the old
one stays. While a move is under way the latest further request waits for it.

### Where a strategy-priced stop mode may run

A runner that stops a margin account under a newer signed command lets only cancels and
reduce-only orders out, and its close leaves while the strategy's reduce-only stops still
rest. So the mode needs a venue that accepts a reduce-only close while stops rest that
together cover more than the position. A second table,
`protective_replacement.REDUCE_ONLY_CLOSE_WITH_STOPS_RESTING`, lists where this was
measured, by connector, account kind, position mode, run environment and reduce-only
enforcement (`VenueKey`); it says nothing about moving a stop, which the first table
decides. A row is added only once the probe passed in that run environment, account mode
and order path.

**Registered today: `binance_perpetual`, margin account, one-way mode, testnet**, measured
on Binance's USD-M futures demo venue: with two reduce-only stops resting for 0.048
against a position of 0.032, a reduce-only market close of 0.032 was accepted and closed
the position.
Live is not registered.

- `declare_run_environment` checks it. Declared for testnet or live with
  `sl_tp_mode: strategy`, the key is the configured connector, a margin account (the
  configuration already holds the mode to a perpetual connector, so the cache is not
  read), `hedging` from `oms_type`, and the declared environment. Where it is not listed
  the declaration raises `VenueCapabilityNotRegistered`, whose message names the key, and
  is not kept. A Custos runner declares before it builds the node and refuses the
  deployment with `strategy_venue_capability_not_registered`: nothing has been sent and
  what rests at the venue stays as it is.
- `exchange`, `hybrid` and `native_trailing` start wherever they started before. At the
  start-up validation, on a testnet or live margin account (a futures connector) not
  listed, the strategy logs `venue_close_with_stops_unmeasured` at WARNING, with the key
  and the mode. When a live strategy declares exchange protection, a rejected close
  leaves tracked stops and working reduce-only stop orders in place, even on repeated
  refusals. The next exit might never arrive. Non-protective orders can still be cancelled
  to make room. Backoff and the rejection breaker remain active. A refused close does
  not prove the position is flat. An explicit shutdown with `flatten` follows the
  host's separate withdrawal and repair procedure.
- Outside live trading, a second refusal of a distinct reduce-only close for the same
  position can cancel all orders of the instrument to make room for a retry. The repair
  timer restores missing protection. A generic rejection, a replay or a late response
  from an earlier position cannot authorize that withdrawal.
- A backtest, the sandbox, a cash account and a run nothing declared are not looked up.

### What is kept over a restart

After a restart the engine learns from the venue only what is still open. On testnet and
live the runner therefore names a directory, and the toolkit keeps one file in it,
`protective-slots.json`, with a section for every traded instrument: the position with its
average entry as counted from the fills, each slot with its quantity, average, bound and
stop price, every stop that may still be at the venue, a move under way, and the numbering
of the order ids. Prices and quantities are decimal strings. It holds no credential.

- The file is written after every event that changed something: an order or position event,
  a bar, a timer, a call of `protect`. Before a stop is sent or cancelled, that is written
  first. Each write replaces the file as a whole and is synced to disk.
- **If it cannot be written**, new risk is paused for the whole strategy until a write
  succeeds, which every later event tries. Meanwhile a stop that nothing else covers is
  sent all the same. A move is not started and no stop is cancelled, except to close a
  position: a declared `flatten`, `emergency_close`, and the clean-up after the venue
  reported the position closed.
- **If it cannot be read** at a start, it is left as it was found, nothing is written in
  that run, new risk is paused and every instrument with a position or a protective order
  is quarantined.
- One process writes a directory. A second is refused at its start.

In a backtest and in the sandbox no file is kept.

### Judging a restart

At a start every instrument is compared with its section before anything is sent.

- Everything as recorded: the slots are taken back with their prices and averages, and a
  move that was under way is finished.
- The position is gone, and the start-up reconciliation is known to have seen the venue:
  the position closed meanwhile, and the stops left over are cancelled.
- Anything else quarantines the instrument. A difference in the position's side, quantity
  or average is one; so is a stop that is gone, has filled in part or was changed, a
  protective order the file does not know, a position with no record, and a position
  reported gone where nothing confirms the report.

That includes ordinary events: a part stop that filled while the runner was down
quarantines the instrument. An order that ended meanwhile leaves no trace at the start, so
the toolkit cannot tell why it is gone. Whether a real Binance account returns a
conditional stop's client order id unchanged after a restart has not been verified. If it
does not, positions are quarantined and not misjudged.

The strategy's own `on_strategy_start` runs before this comparison. Whatever it asks of the
venue is refused until the comparison is done, except the cancel of an order that could add
risk. NautilusTrader's own `close_position`, `close_all_positions` and `market_exit` do not
pass this check; what they send only reduces.

### A quarantined instrument

- No stop of the instrument is moved or cancelled, and none of its orders is changed. An
  order that could add risk may be cancelled.
- What of the position no stop covers gets one more stop, looked at on every bar and every
  fill. Its price is that of the tightest position-wide stop that rests. With none, it is
  the outer bound of the position's average made one tick tighter, or the position-wide
  stop price on record for that position if that is tighter. If the market has passed the
  price, that quantity leaves at the market.
- The strategy takes no decision on any instrument while the quarantine lasts, neither an
  entry nor an exit. Stops are still looked after on every bar.
- `close_all_positions_with_fallback`, which containment uses, `emergency_close` and a
  declared `flatten` still close it.

A quarantine survives a restart. It ends only with the position: when the venue reports the
position closed while the strategy runs, or at a start that finds no position, no
protective order and a confirmed reconciliation. The strategy's own leftover stops are then
cancelled. Any other order that only reduces, one the strategy placed itself outside its
slots included, keeps the quarantine until somebody removes it. There is no way to end it
and keep the position, and `resume()` does not end it.

Only `binance_perpetual` counts as a confirmed reconciliation. At another venue
`confirm_instrument_flat(instrument_id)` ends the quarantine of a flat instrument, and no
command of the runner calls it.

Without a directory, a position or a stop found at a testnet or live start is quarantined
for that run, and the next start judges anew.

A stop price on record is taken for the position it was recorded for, or for a later one on
the same side if nothing says that the first one closed: a position closed by its stop and
reopened by hand on the same side, both while the runner was down, is guarded at the old
price. If the market has passed that price, the position is closed at once.

### When a run ends

| How it ends | The stops |
|---|---|
| Stop under `preserve` | Stay. Orders that could add risk are cancelled. What a stop is missing is placed while the runner waits for cover ([protection while a run stops](#protection-while-a-run-stops)) |
| Stop under `flatten` | Cancelled, then the position is closed. If the flatten is given up while the node runs, `shutdown_incomplete()` covers what is still held, in every mode that rests a stop at the venue |
| The strategy's start failed | Stay, unless `flatten` was declared |
| The node ended by itself, or was cancelled | Stay on testnet and live. In a backtest and the sandbox every order is cancelled |

From `prepare_shutdown` on, the strategy takes no decision, also after a stop that failed.
What the host does around it, and what a shut order gate means for the stops, is in the
[Nautilus host contract](nautilus-host-contract.md#stop-boundary).

### What a strategy owes this

- Put start and stop logic into `on_strategy_start` and `on_strategy_stop`. A subclass that
  overrides `on_start` or `on_stop` must call the base method, which judges and keeps the
  stops.
- `on_dispose`: must call `super().on_dispose()`. It alone lets go of the directory once
  the run is over; without it the instance cannot start again in that process.
- `on_reset`: need not call the base; a start drops what the last run left.
- `prepare_shutdown`, `shutdown_incomplete` and the `on_order_*` and `on_position_*`
  callbacks: call the base method.
- `submit_order`, `submit_order_list`, `modify_order`, `modify_orders` and every `cancel_*`:
  the checks above are made there. Call the base method and pass on what it returns.
  `False` from a submit means that nothing was sent.
- An exception raised after a stop was changed in the same event quarantines the
  instrument.
- Stops placed with `submit_order` are not the slots' own and keep a quarantine from
  ending. Use slots.

### Where runs differ

| | Backtest | Sandbox | Testnet | Live |
|---|---|---|---|---|
| Declared by | whoever runs it: `declare_run_environment("backtest", use_reduce_only=...)` before the start | the runner | the runner | the runner |
| The mode may run | every connector the mode accepts | every connector the mode accepts | `binance_perpetual`, margin account, one-way mode | nowhere yet |
| Moving a stop | `binance_perpetual`, margin account, one-way mode, reduce-only enforced | refused | `binance_perpetual`, margin account, one-way mode, with a state root | refused |
| File kept | no | no | yes, with a state root | yes, with a state root |
| Stops found at a start | taken back by their order ids | taken back by their order ids | judged by the file | judged by the file |

A backtest that declares nothing moves no stop, so its results are those of stops that stay
where they were first placed. The simulated venue also resizes resting reduce-only orders
to the remaining position after a fill, so a part's stop may close more than its part
there; the strategy logs it.

## Protection while a run stops

This holds for every stop mode. A runner that stops a node under `preserve` waits, before it
confirms the stop, until what the strategy keeps is covered by stops resting at the venue,
where the strategy promises such stops
([Nautilus host contract](nautilus-host-contract.md#preserve)). Three methods tell it what
to expect and let it ask for repairs. None of them, nor `needs_protection()` below, changes a
decision of the strategy.

| Method | Answers |
|---|---|
| `rests_exchange_protection()` | Whether every position this configuration opens gets a stop resting at the venue. `tick`: no. `strategy` and `hybrid`: yes, a slot without a price of its own and the hybrid safety stop being placed at the `max_loss_pct` bound. `exchange`: yes with `stop_loss.method` `fixed` or `atr`, no with any other method, which places no stop. `native_trailing`: yes while `trailing_pct` is from 0.001 to 0.10, the range the venue takes; outside it no trailing stop is built. The core strategy class answers no |
| `repair_protection()` | Places, for every instrument, what the stops at the venue do not cover, while a shutdown preserves the positions: after `prepare_shutdown("preserve")`, or once `shutdown_incomplete()` gave up a flatten. It does nothing during a flatten, outside a shutdown, in a configuration that promises no stop, and for an instrument with no position or one its stops cover. One instrument's failure is logged (`shutdown_protection_repair_failed`) and the others are repaired all the same |
| `plans_plain_close(instrument_id)` | Whether `close_all_positions_with_fallback(instrument_id)`, asked now, would send a close without `reduce_only`: on a cash account, or as the one plain attempt that a refusal of the reduce-only form earned. It decides as that close decides and changes nothing. With no open position it answers no |
| `needs_protection(instrument_id)` | Whether the strategy places a venue stop for what it holds on the instrument. No only for a holding too small for any order to sell, priced at the newest bar: the judgement its repairs and self-heal make, which place no stop for it. Yes for an instrument it does not trade, holds nothing on or holds more than once on, and wherever that cannot be told. The runner does not wait for the cover of an instrument answered no where, at its own price and against the venue's minimums, it finds the holding too small as well; otherwise it waits as for any other |

A position counts as covered where stops the venue accepted on the closing side, not pending
a cancel or an amendment, sized in base currency, and reduce-only or of the position's own
strategy, rest for all of it; a partly filled stop counts by what is left. A position too
small to sell needs nothing, and more than one open position on an instrument is not
covered. This is the runner's own test.

### Repairs while a shutdown preserves a position

A repair is one pass of the mode's own self-heal over one instrument. While a shutdown
preserves the position it starts from a bar (in every mode now, not only in
`sl_tp_mode: strategy`), from the runner's poll through `repair_protection()`, and from a
timer of the instrument's own (`shutdown-repair-<instrument id>`). Each instrument keeps two
times:

- **When the next repair may submit.** Every protective order of the instrument submitted
  while the shutdown preserves it moves this ten seconds ahead, before it is submitted, so
  a repair started from inside that submission already finds it ahead. One repair may
  submit one order per missing stop, and what it submits is one attempt however the clock
  moves between its orders; a submission outside a repair is an attempt of its own. A stop
  the venue refuses does not bring the time nearer. Attempts the strategy's submit refuses
  before anything leaves back off: ten seconds three times, then 20, 40, 80, 160 and 300
  seconds, and 300 after that, from the fourth such attempt on logged as
  `shutdown_protection_refused_locally`. The back-off starts again at ten seconds once an
  order leaves, the stops cover the position, or a flatten is given up. An order that
  leaves brings the time back to ten seconds after it, and the instrument's timer with it,
  also where an earlier order of the same repair was refused and pushed the time out; that
  it may never be answered does not keep the rest of the position waiting. A venue that
  accepts a protective order brings the time back to ten seconds after the last attempt,
  and the instrument's timer with it. Only `False` from `submit_order` is seen of a
  refusal, not its reason, so a refusal for another reason does not shorten the wait.
- **When the instrument is looked at next.** After every repair, whatever it did, while the
  position is not covered, its timer is set for the later of that time and ten seconds from
  now. A timer already set is left as it is, so polling does not push it back. A cover that
  cannot be read counts as not covered (`shutdown_protection_unreadable`); a repair that
  fails in the timer is logged as `shutdown_protection_timer_failed` and sets the next one.

Once the stops cover the position no timer is set. While the shutdown preserves it, a fill,
a closed position, or an order of the instrument that is updated, cancelled, expired,
rejected or denied sets the timer one second ahead, or at the time the
next repair may submit if that is later; the event submits nothing itself. In
`sl_tp_mode: strategy` a slot stop's or guard's cooldown is no later than the time the next
repair may submit; the other modes do not wait for their 60-second rebuild interval. Nothing
is repaired during a flatten, and no timer is left once the strategy stopped.

`shutdown_incomplete()` starts both times over for every instrument and repairs at once, in every mode that rests a stop at the venue: the runner has just cancelled
the stops for its flatten. What is still missing afterwards is repaired as above.

The self-heal of `exchange`, `hybrid` and `native_trailing` counts the cover from the cache,
by the stops the strategy tracks as protection: a stop that is done or whose cancel is under
way counts nothing, one with an amendment not yet answered counts what the cache still
holds for it, which the venue still holds, and any other its open quantity. A stop the cache
does not hold yet counts what it was sent for. A stop whose submission raised is told apart
by the cache, since NautilusTrader caches an order before it sends it: one the cache does
not hold never left, is undone like a refusal and placed again by a later repair; one the
cache holds may have left, stays tracked, is counted from the cache and is not sent again.
Where the cache cannot be read just then, the stop may have left: it stays tracked and is
not sent again at once, and the next count that can read the cache judges it again -- not
held, it is let go and placed again; held, it counts as any other.
A failure here is logged by the exception's type, not its text.

### A refusal of the reduce-only form belongs to one position

A venue's refusal of a reduce-only close earns one plain close attempt for the position it
was refused for, and no other. The tracker of each instrument keeps when the position it
holds began, on the strategy's clock: set when a position is first seen, when its
`ts_opened` changes (a flip, or a netting position closed and opened again, which keeps its
id), and at a restart's recovery. An add changes nothing. A refusal is recorded only where
exactly one position is open, the refused order can be read from the cache, and it was
built (`ts_init`) after that position began. Otherwise
`reduce_only_refusal_not_attributed` is logged at WARNING and the next close keeps the
reduce-only form; if the venue refuses that one, the refusal belongs to the position held.
A refusal recorded for an earlier position is not evidence for the one held now. The one
plain attempt stays spent until the position is confirmed closed.

## Python and inventory

The `custos-strategy-toolkit` base/contracts distribution supports Python
>=3.11. The separate `custos-strategy-toolkit-nautilus` distribution requires
Python >=3.12,<3.13, exact matching base version, and `nautilus-trader==2.0.0rc5+sodex.3`;
Python 3.11 resolution must fail rather than omit NT.

`docs/authority/strategy-toolkit-inventory-v1.json` classifies every current
deterministic input below legacy `shared/` and `vendor/`. There are 241 inputs:
36 platform-neutral, 55 Nautilus-specific, and 150 private-vendor files. Earlier
Plan prose counted 459 general filesystem entries; that is not the deterministic
extraction set.

Plan 18 T4 maps those inputs one-to-one into `custos_toolkit`,
`custos_toolkit_nautilus.adapter`, and the private
`custos_toolkit_nautilus._vendor.pandas_ta` namespace. The legacy implementation
tree is removed; its package marker is implementation-free. Extraction may not
publish top-level `shared`/`pandas_ta`, mutate `sys.path`, fake a distribution,
or leave two writable canonical copies. Runtime verifier activation remains T5.

Plan 18 T3 moves the exact reviewed execution-contract source bytes to
`packages/custos-strategy-toolkit/src/custos_toolkit/contracts/strategy_execution.py`.
The canonical V1 receipt declares that source path and pins the coordinated
Custos, Philosophers-Stone, and Crucible handoff bytes. No second source or
re-export shim is retained.

Run `make strategy-contract-assets` to regenerate the sole canonical V1
ArtifactRef schema, pre-sign golden, verification receipt assets, contract
receipt, and immutable digest index. The digest index contains only producer
assets and never consumer receipt/readiness state; that mutable handoff state
lives exclusively in the separate contract receipt, avoiding circular relocks.
The command rejects predecessor tracks rather than preserving them.
`make check-toolkit-extraction` reconstructs every T4 target
from the pinned T3 Git blob, and
`strategy-toolkit-parity-golden-v1.json` independently freezes pre-move fixed-input
signal/order-intent and private-vendor indicator behavior.

`make toolkit-typecheck` reports two distinct results: Custos-owned contracts and
package shell must pass strict mypy, while inventory-extracted implementation is
checked against the machine-readable exact debt baseline in
`strategy-toolkit-typing-baseline-v1.json`. The current 75 platform-neutral and
289 Nautilus-adapter errors are acknowledged debt, not a strict PASS. Plan 18
Task 4b must reduce that baseline to zero before the distributions or 18b may be
called strict or production-ready. Private third-party vendor code stays outside
mypy and remains guarded by exact digests plus fixed-input parity.

The current authority record is
`custos-strategy-contract-v1-producer-receipt.json`. It remains
`CANONICAL_V1_PENDING_CONSUMER_RECEIPTS`, with handoff/runtime/production false.
Crucible's owner-produced Plan 88 contract receipt is pinned by exact commit and
vendored-byte hash. The PS consumer receipt remains absent; Custos must not fabricate
it, and the coordinated handoff stays closed until PS consumes the same exact V1
bytes and the final relock is complete.
