# Nautilus host V1

## Responsibility

`src/custos/engines/nautilus/host.py` adapts a verified Custos deployment to a
NautilusTrader `TradingNode`. It owns engine process construction, venue client
configuration, readiness observation, stop/reconfigure behavior and engine
telemetry. It does not own deployment authorization, StrategyRelease state,
artifact verification, credential scope policy or command acknowledgement.

## Sole execution chain

```text
Crucible signed DeploymentSpec command
  -> CommandIntakeCoordinator (exact bytes + durable desired state)
  -> authenticated StrategyReleaseArtifactResolverV1
  -> StrategyArtifactRuntimeV1 (BOM/attestation/member verification)
  -> immutable activation + NautilusRuntimeEntryPointLoaderV1
  -> ActivatedEngineArtifactV1
  -> EngineLifecycleSupervisor
  -> NtTradingNodeHost
  -> durable applied lifecycle + RunnerFact enqueue
  -> inbound command ACK
```

No source-path, artifact-path, registry-name, `code_hash`, `create_strategy`
factory or unsigned command branch exists.

## Engine ABI

```python
async def deploy(
    spec: dict,
    credential: dict,
    artifact: ActivatedEngineArtifactV1,
) -> str: ...
```

`spec` is the typed local view of Crucible's `execution_config`. `artifact`
contains the already-built strategy and immutable activation ID. The host adds
that strategy object to the node; it never imports strategy code itself.

## Fail-closed gates

Before engine start the runner requires all of the following. Gates 1-8 are
checked once the artifact is activated, by `EngineLifecycleSupervisor` and the host.
Gate 9 is judged earlier, by the command runtime before the artifact is activated,
and again by the host as defence in depth:

1. artifact runtime capability is READY;
2. signed command mode equals the local execution view;
3. the engine supports the signed connector **in the signed mode**;
4. testnet/live credentials are `trade_no_withdraw`;
5. live host capability is explicit;
6. live has signed Crucible promotion evidence;
7. the immutable production runtime receipt has enabled live execution;
8. the strategy's declared trading scope -- connector, claimed instruments and
   leverage -- equals the signed deployment's, and the signed strategy config
   carries no `trading` section. A mismatch is a terminal refusal: the instance is
   quarantined at once under `strategy_trading_scope_mismatch`,
   `strategy_trading_scope_undeclared` or `signed_strategy_config_overrides_trading`
   without spending the restart budget.
9. on live, the strategy was built against the toolkit and engine this runner
   image runs. The toolkit and engine the release records (for a release, the
   BOM's toolkit manifest digest, adapter wheel digest and engine version; for a
   sandbox development snapshot, the exact pins in its wheel metadata) are judged
   against the image's toolkit identity file, read as a stable regular file and
   cross-checked with the installed toolkit versions, and the installed engine
   version. `RunnerCommandRuntimeCoordinator._resolve_activate_apply` judges it
   after `prepare` has verified the release material and before `activate`
   imports and constructs the strategy, so a refused strategy runs none of its
   code. Anything but a match is a terminal refusal through
   `EngineLifecycleSupervisor.refuse_before_activation`: the instance is
   quarantined at once under `runtime_toolkit_differs_from_build`,
   `runtime_engine_differs_from_build`, `runtime_toolkit_source_build` or
   `build_toolkit_unreadable` without spending the restart budget, and a
   recovered instance refused here, before its readiness probe, keeps the
   restart count it had. `NtTradingNodeHost._judge_toolkit` applies the same
   `judge` to the activated artifact before a node is built and refuses the same
   mismatch with the same reason, for any deployment that reaches the host
   another way. Testnet and sandbox are not refused: the host writes a local
   `runtime_toolkit_differs` warning and signs one `custos.runtime` runtime log
   per deployment, asked again on the next valuation until it commits and once
   more when the node stops; if it is still unsigned when the node is released,
   a local ERROR `runtime_toolkit_differs_unsigned_at_stop` records its summary
   and attempt before it is dropped (a process that ends without a stop can
   still lose it). A signing still in flight when the node stops can complete
   after that ERROR, so the ERROR alone does not prove the log was lost.
   `SandboxSimulationHost` loads no strategy code and does not judge.
   `arx-runner toolkit-identity check` applies the same judgement to release
   material before a live runner upgrade.

The default live enable gate is false. It becomes true only in the composition
root that consumes the final exact-image receipt; it is not a compatibility or
operator bypass flag.

## Strategy run declarations

A strategy cannot see which run it is in. Before the node has it, the host tells a
toolkit strategy three things, by method name
(`src/custos/engines/nautilus/strategy_run_declaration.py`). A strategy without
`declare_run_environment` is of another kind: it is asked nothing, nothing is made
or logged for it, and it gets none of what follows.

| Told | When | To whom |
|------|------|---------|
| the run environment, equal to the trading mode | before anything is built | every mode |
| the directory of its protective checkpoint | the same moment | testnet and live, with a state root |
| that the start-up reconciliation saw the venue | as `on_start` begins | reconciliation on, and a venue the toolkit registers as failing the start on a failed query |

- **The checkpoint directory** is
  `<state root>/state/protective-checkpoints/<deployment instance id>/`. The state root
  is the daemon's `--production-state-root`. The id must be written as a canonical UUID.
  Every level is checked by the toolkit's own rules: a real directory, owned by this
  user or root, writable by nobody else, under parents that are the same (a root-owned
  sticky parent excepted). A missing one under the state root is made with mode `0700`;
  the state root itself is not made. At every deployment each level is synced into its
  parent, also one that was there: an earlier attempt may have made it and failed before
  that. The sandbox keeps no position over a restart and gets none. It is separate from
  the runner's state database: the toolkit writes its file from inside the strategy's
  callbacks and under its own lock, and that database admits its registered tables only.
- **A directory found unfit** is refused for good, under
  `protective_checkpoint_directory_unsafe`, and not put right: a level that is a link or
  no directory, belongs to somebody else, or can be written to by others. Every level that
  can be looked at is judged, also above one that is not there: a path below a link to
  nothing is unfit. **One that could
  not be looked at or made** is tried again like any dependency that is not available. So
  is one the system answers an error for, one access to is denied, and one that is not
  there, such as a state root on a volume not mounted yet. None of these says that the
  directory breaks a rule, and a refusal for good would leave the instance down for what
  may pass. If it does not pass, the command runs out of attempts as for any dependency.
- **This holds for every toolkit strategy** on testnet and live, whatever its stop mode:
  the host does not read the mode, though only `sl_tp_mode: strategy` uses the directory.
  A state root whose parent directories others can write to stops all of them.
- **Without a state root** testnet and live declare the environment only and log
  `protective_checkpoint_directory_not_declared`. The toolkit then takes whatever it
  finds at a start strictly: an instrument with a position or with stops of its own is
  quarantined for that run and covered, and takes no new risk.
- **The reconciliation** is confirmed from inside the call of `on_start`, because
  NautilusTrader starts the trader only after its start-up reconciliation returned
  without an error, and ends the run otherwise. Nothing earlier shows that it was over.
  An adapter that answers a failed query with an empty report would pass that step, so
  only registered venues are confirmed; today that is `binance_perpetual`. An instrument
  found flat at any other venue stays quarantined if the checkpoint had a position.
  Ending that by an operator's word is a method of the strategy
  (`confirm_instrument_flat`); no command of the runner reaches a running node with it.
- **An unreleased toolkit build** that takes a run environment and no checkpoint
  directory prices stops it could not tell after a restart. Testnet and live refuse it
  under `strategy_toolkit_without_checkpoints`, before an account, a node or a
  directory is taken.

The checkpoint belongs to its deployment instance. It does not move with a handoff; a
new instance starts from the flat boundary that contract requires. The platform's
Papertrade opening and the local host declare the environment only, a local run as
`live`, and refuse the unreleased build alike.

One process writes a checkpoint directory. The toolkit locks it when the strategy
starts and lets go when the strategy is disposed of, so the host disposes of every node
whose run is over, also one that ended or failed without a stop. The instance's next
run in the same process then finds the directory free. The lock is let go in the
toolkit's `on_dispose`: a strategy that overrides it must call `super().on_dispose()`,
or its instance cannot be started again before the runner is restarted.

## Signed opening preparation

Every newer verified desired command atomically records an instance opening gate
in the existing RunnerFact SQLite database. Running commands start at
`awaiting_release`; paused, stopped and archived commands revoke the gate. The
record binds tenant, mode, runner, instance, immutable spec id/digest, generation
and exact command fingerprint. Replaying an old command does not recreate a
missing gate, and a restart does not grant trading permission.

The canonical daemon always supplies this platform gate. A host configured with
any signed observation or boundary component refuses missing observation context
or a missing platform gate before adding the strategy to its node. Strategy
configuration cannot select an unsigned lane or synthesize a release. Independent
local and offline execution retain their own existing authority and guards; a
failed signed setup never falls back to either.

The gate is installed before strategy execution and blocks single/list submit,
modify, native close (including reduce-only and the native default), and every
other order-creating method. Existing algorithm/emulation bypass rejection stays
in force. Cancellation remains available only while the bound durable desired
identity is current; it holds a SQLite `BEGIN IMMEDIATE` control action so a
new stop/pause desired command waits for that cancellation, then fences later
actions by the old generation. Refusal recording occurs after that transaction
is released, so its signed fact can write the same outbox. Native synchronous
callbacks reenter the same thread's control transaction and revalidate their own
authority. Their refusal callbacks are queued until the outermost transaction
has committed or rolled back and closed; they are then signed before the outer
gate call returns. A different thread never inherits that connection. The daemon
composes one shared outbox; independently constructing another outbox for the same
path is not a supported callback composition.

This foundation has no `released` state, successful release command consumer,
acknowledgement producer or opening API. It intentionally keeps all signed
instances closed, including instances recovered from an older database. It does
not establish complete account inventory or a persistent signed-daemon process
fence. Existing local-runtime process fencing is unchanged. A reliable platform
process fence, stop/pause precedence, complete account inventory, exact signed
release identity and the atomic acknowledgement/outbox transaction are mandatory
before any subsequent implementation may open this gate.

Do not roll this foundation onto a trading instance. Drain and reconcile it at
the venue before a coordinated upgrade, preserving its evidence and state.
Reduce-only/native containment cannot close inherited positions while this gate
is shut; use the venue's authorized operator procedures if intervention is needed.
There is no grandfathered permission, strategy setting or command-line bypass.
Local tests establish the refusal boundary only; venue logs, restart failure
windows, exact-image acceptance and production rollout require separate evidence.

## Venue capability is per mode

Read-only opening diagnostics are separately defined in
[`opening-inventory-observation.md`](opening-inventory-observation.md). Their
typed SoDEX observations retain partial and unknown coverage, and cannot release
the signed opening gate or replace actual venue acceptance.

`supports_venue(venue, mode)` answers from one allow-list per trading mode, not
from a single set. Listing a connector for a mode is a claim that this runner can
take it all the way to that mode, and the modes do not cost the same: sandbox and
testnet need a data feed and an execution config, while live additionally needs
signed promotion evidence, live credential handling and real-venue evidence. A
single set would make listing a connector at all a claim that it can run live.

Every listed connector resolves to a venue module that builds its NT client
configs. The allow-list is plain strings with no venue code behind it, so the two
are held against each other mechanically rather than by convention: each mode's
set must equal the union of what the venue modules declare for that mode, and
each listed pairing must actually build. A venue module refuses the modes it does
not deliver on its own, so widening the allow-list alone cannot open an execution
path.

Currently declared: Binance, OKX and SoDEX, spot and perpetuals, in all three modes. A
declaration builds the clients of a mode; whether live is enabled is decided by the gates
above.

The same connector answers three further questions, each from one place: the venue
named in signed RunnerFacts (and therefore scoping every fill event id), the
independent ledger its reconciliation evidence is read from, and the venue's cap on
a client order id. A venue that has no ledger source or no measured cap says so
rather than borrowing another venue's.

## Runtime identity and safety

`deployment_instance_id` keys active nodes, lifecycle authority, RunnerFact
contexts, watchdog state, breaker state and stop/restart operations.
`deployment_spec_id`, digest and generation are fencing provenance only.

Runner notional reservations, signed cap policy, fallback breaker and zombie
watchdog remain engine-neutral modules. They consume `ExecutionEngineProtocol`
Tier-2 methods and must be composed around the new command runtime coordinator;
they never restore the removed DeploymentReconciler path.

### An order the strategy turns down itself

The order gate sits in front of the strategy's own `submit_order` and
`submit_order_list`. A toolkit strategy answers `False` there for an order it will not
send. For a list, `False` says that none of its orders went out; a strategy of any kind
that sent some of them must not answer `False`, because the gate takes back the
reservations of the whole list, also of the ones at the venue. The gate passes the answer
on: the caller is told, the reservations taken for it are
released and the room a close claimed on the position is free again. For an order sent on
only after its reservation was committed, the caller was answered before; there the
reservation alone is returned. A durable claim of a local run stays unknown until the
venue journal settles it. This is logged as `runner_order_declined_by_strategy`. It is no
refusal of the runner's and produces no signed record of one.

## 成交归属与独立场所账本（K-09）

签名通道分别记录实例的执行事实和账户的场所证据。二者可能包含不同的成交。

- `src/custos/core/runner_fact_producer.py:449–456,791–805` 对携带非空客户端订单号且不属于当前追踪集合的 `OrderFilled` 记录 `runner_fact_fill_for_unowned_order_dropped`，随后返回。这次回调不会写入该实例的 `execution_fill`、`fill` 或 `fee`。此处没有发出停机命令。不能由这条本地警告推断整台执行节点的状态，也不能认定订单来自人工操作。进程离线时可能没有收到回调。已释放订单的归属保留期结束后，迟到成交也可能产生相同警告。此结论仅限上述非空订单号分支。
- 独立账本按配置的品种和时间窗口采集账户历史。Binance 永续在 `src/custos/engines/nautilus/binance_ledger.py:235–244,343–395,580–628` 处理成交与手续费。SoDEX 现货在 `sodex_ledger.py:247–282` 处理对应记录。两处都保留场所成交号与订单号，均不要求先命中实例的订单集合。成交行本身没有标识下单人。
- 同一生产循环在 `runner_fact_producer.py:1470–1505,1628–1646` 将独立账本分块与周期关闭事实交给签名队列。清单的 `source` 为 `venue_api`，它说明采集来源。签名证明节点提交了这份快照，不能据此补记一笔策略成交。成交历史完整也不意味着资金流水完整。

本机复验见 `tests/test_unowned_venue_fill_reconciliation.py`。两种合成场所响应均包含订单 8001、成交 9001。实例回调只留下警告。采集后从临时 SQLite 读回并逐批验签，清单、分块、估值检查点与周期关闭使用同一快照编号。分块保留成交及手续费，`cash_flows_complete` 仍为 false。未连接场所，未证明真实账户历史完整、消息送达或停机成功。停机时的终止估值另按下一节核实。

## Stop boundary

**A shutdown policy is carried out only by a run that was up**: one that reached
NautilusTrader's Running state, which it enters in the step in which its start-up
reconciliation has returned and its trader has started. Before that its cache is empty
because nothing was read. A stop of a run that is still connecting or reconciling, or whose
start failed, ends the run and releases the node all the same, logs
`nt_shutdown_policy_not_carried_out` and confirms neither a flat account nor a preserved
one. Whatever an earlier run left at the venue, a position or a resting entry, stays there.
The account is not valued, and what is left is reported as unknown. A signed stop is then
applied as one that found no node: it carries no valuation, for the cause
`engine_not_running_at_stop` (or `process_exit_before_confirmation`, where an earlier
attempt of the command had not come to an end), whatever the policy was. The host knows of a
run being up because it looked at it while it was; one it never saw there counts as one that
was not. The platform's Papertrade has evidence of its own for what its account holds and is
not judged by this.

**A stop, and containment, judge every order that may still trade**: those that rest at the
venue, those it has not answered yet and those the emulator holds. What only reduces the
position is kept, what could add risk is withdrawn, and neither policy is confirmed while
an order of the second kind is unanswered. The unanswered close of a stop or of containment
is waited for and not withdrawn. An order at work is measured by what is left of it to
fill; whether an order may be sent or amended is judged by its whole quantity. A `preserve`
stop looks at the orders only: it is confirmed over a position that has no stop as well.

A `flatten` policy withdraws every resting order, protective ones included, before it
closes. If it times out, fails or is cancelled while the node runs, the host calls
the strategy's `shutdown_incomplete()`, if it has one, which covers again what is still
held, and raises the failure unchanged. The stop placed there passes the order gate like
any order that only reduces, a frozen breaker included, and only while the gate would let
any order out: with the signed opening gate not released, cancels pass and neither the
close nor that stop does. A later stop flattens anew.

**On the signed lane the close has to be admitted before protection is withdrawn.** A shut
opening gate lets cancels pass and no order. So while anything is held, the host asks
before every protective order it withdraws, and before the close, whether the gate would let
a close out at that moment: the gate released, and the instance's signed command still
the one the node was started for. Asking reads only; it neither opens the gate nor
reserves anything. If the answer is no:

- no further protective order is withdrawn, and the stop fails at once with
  `EngineFlattenNotAdmitted`, logged as `nt_shutdown_flatten_not_admitted`. The node runs
  on, frozen by the shutdown it was told of. A signed command that waits for the stop
  reports `engine_stop_incomplete` with reason `flatten_not_admitted`;
- the position stays open. It is closed by a stop asked for once the gate admits it, or by
  hand at the venue;
- while the gate waits for its release, cancels pass it. Orders that could add risk are
  withdrawn all the same, and with nothing held but resting orders the stop goes on as it
  does with the gate open.

**A signed stop, pause, archive or replacement is itself a newer command, and it shuts the
gate of the running node.** The node's orders and its cancels are both refused then:

- under a `flatten` policy with something held, the command fails at once in the way above,
  for as long as something is held;
- with an order that could add risk still at work, it cannot be withdrawn. The command fails
  once its confirmation time has run out, under either policy and with nothing held as well.
  The order may still fill, and no stop can be placed for what it opens;
- under `preserve` with nothing but protective orders at work, the command passes and they
  stay. So does a `flatten` with neither a position nor an order.

Closing the position by hand, and cancelling the instance's orders at the venue, is what lets
the command pass.

If the gate shuts after some protective orders were withdrawn, the strategy is asked to
cover the position again and the gate refuses that too. **The position is then without the
withdrawn stops until the gate opens**; the strategy asks again on every bar. The log and
the error say how the position is left: `position_protected` is whether stops for all of it
rested at the venue at that moment, read from the orders there, so that a stop tried again
and the first one after a restart say it too. `protection_withdrawn` says only whether this
stop withdrew any protective order itself.

**A run that was never ready is not held to its `flatten`.** The gate is released to a run
that was ready only, so the stop that cleans up after a failed start would be refused for
good. Where such a run holds a position and no close would go out, it is stopped as under
`preserve`, its stops left at the venue, and `nt_shutdown_flatten_left_as_preserve` is
logged. A lane without that gate flattens it as it always did.

A strategy told of a flatten that was given up goes on as one that preserves its positions,
in every stop mode: if its node ends after that, as when the runner's process does, its
`on_stop` leaves the protective orders at the venue. One without `shutdown_incomplete()` is
told `prepare_shutdown("preserve")`. A strategy that has neither decides for itself what its
`on_stop` cancels. The platform's Papertrade stops by a path of its own and is not asked.

A gate that is not released refuses the protective orders of a running strategy as well.
After a restart, until the release, a quarantined position that lacks a stop stays without
it, and the strategy asks again on every bar.

If the node's run ends before the flatten is confirmed, nothing can be sent any more: not
the close, and not the stops that were withdrawn for it. **The position may then rest at
the venue without protection.** The host stops waiting at once, does not call
`shutdown_incomplete()`, logs `nt_shutdown_flatten_cut_short` and raises
`EngineFlattenUnfinished`. A run that ended with no position, no open order and none in
flight counts as flat, also where the stop saw it only after its time had run out. What
guards the position is the instance's next run: a toolkit
strategy in `sl_tp_mode: strategy` covers it at its start. Until a later run was ready, or
was up and has been stopped in its turn as its policy says:

- a stop finds no node to stop, or one that never came up, and reports `stopped_gracefully`
  false;
- a signed stop, pause or archive is not applied, however often it is tried. It fails with
  `engine_stop_incomplete` and reason `flatten_unfinished`, and once its attempts run out
  it is refused as exhausted. A command that runs the instance is not held back;
- the offline lane reports its stop unhealthy and tries it again, and its shutdown ends with
  the outcome `flatten_unfinished` and a failing exit code.

This is kept in memory. After a restart of the runner a stop of the instance is applied
again as one whose process ended before it was confirmed, which does not say that the
position was closed. Somebody who closed it at the venue by hand gets the instance stopped
that way, or by running it once more.

From the moment a stop takes the node until it has released it or given it back, the node
is that stop's alone. A run that ends meanwhile, by itself, by a failure or cancelled,
is disposed of once, by the stop, with the platform lease and the account; the instance
cannot be deployed before that. A run that ends with no stop under way is disposed of by
the host, and nothing was declared to its strategy: a toolkit strategy in `sl_tp_mode:
strategy` on testnet or live keeps its protective stops at the venue then, and withdraws
them only for a declared `flatten`. The other stop modes still withdraw theirs.

A signed stop runs the shutdown policy, asks the node to stop and waits for its
run to end. The account is read once after the run has ended and before the node
is disposed: nothing trades after the run ends, and disposal empties the captured
portfolio. That read, with the source time of every price it used, is the stop's
boundary valuation; a read that is unreliable, takes a price without a source
time, or receives a binary float is not one.

The read takes only what the terminal valuation carries: equity and, per open
position, quantity, mark price and currency. It leaves the cost basis out, because
NautilusTrader reports a position's opening average only as a binary float; the
periodic reads that need the average still take it. "Receives a binary float"
means an input of this read arrived as a Python `float`; it is refused, not
converted. Other inputs are unwrapped from the engine's types (`as_decimal()`,
`.value`, then their decimal string); the read does not check a closed list of
types or the canonical form of a string, which the fact wire enforces. The check
is on what crosses into the read, not on the engine's own arithmetic: on a margin
account the engine computes unrealized PnL, and in its simulated account realized
PnL, in binary floating point before rounding it to the settlement currency. For a
single position the result was observed to differ from the exactly computed value
by at most one unit of the settlement currency's smallest denomination at ordinary
sizes, and by more as notional and fill count grow (largest observed on USDT at 8
decimal places: 10 units at a notional of about 10^8 with 3 fills, 21 with 30
fills, 114 at about 10^9). These are sample maxima, not a bound, and account
equity adds the error of every position.

A run that ignores the graceful stop is cancelled. A run that outlasts the
cancellation as well may still be running, so nothing is committed: the stop is
recorded as awaiting its reap, the delivery is acknowledged, and the outcome is
committed once the run ends, or after a restart, without the shutdown policy
running again. `applied` for a stop therefore always means the node is no longer
running, and a stop ends once: applied and retry-exhausted exclude each other.

A runner that declares `settlement.terminal_valuation = "v1"` commits the stop
together with `RunnerInstanceTerminalValuationFact.v1` in one batch, after any
settlement month close it owed, and seals the instance stream; afterwards only
the instance's archive may be enqueued.

## Credential boundary

Credential material is decrypted only through
`VaultRunnerCredentialResolverV1`. The vault record must bind the signed scope
digest, and real-venue credentials must be `trade_no_withdraw`. Secrets are
used to construct the venue client, never written to state, logs, commands or
RunnerFacts.

## Import isolation

`NautilusRuntimeEntryPointLoaderV1` proves the adapter module originated under
the immutable activation root and rejects a module cached from another
activation. The entry point must implement `StrategyRuntimeAdapterV1`; there is
no class-discovery or legacy factory fallback.

## Toolkit sync discipline

The Custos toolkit packages are the sole execution authority for the v1.team
runner. A research checkout cannot supply a missing toolkit at runtime.

The former Crucible Docker preservation window covered
`deploy/nautilus/Dockerfile` and `deploy/hummingbot/Dockerfile.image`.
The proposed `crucible-runtime-migration` described that earlier arrangement.
Philosophers-Stone retired its Python image lane and its shared research copy
on 2026-09-28. Neither path supplies a fallback or evidence for a team release.
