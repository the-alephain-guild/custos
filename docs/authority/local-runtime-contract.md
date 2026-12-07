# Local runtime contract V1

Status: accepted contract-only foundation for implementation after independent Astra review; not a live-admission grant. The platform command contract and the sandbox/testnet offline lane retain their existing trust rules until this contract's implementation is separately accepted.

## Authority and identity

Control source (`local` or `platform`) is orthogonal to trading mode (`sandbox`, `testnet`, `live`). A local run has a local UUID and never invents a platform tenant, deployment specification, enrolled identity or capability receipt. A platform adapter retains the actual platform provenance when it supplies the common execution kernel.

The target entry matrix also distinguishes the legacy unsigned input from an
operator-authorized run. Legacy unsigned input is limited to sandbox and
testnet. Signed deployment input supports all three modes under platform
admission. An operator-authorized entry supports sandbox, testnet and live as
each connector and mode is independently qualified. Sandbox rejects trading
credentials. Testnet uses a separate endpoint, account and credential scope.
Live requires the protected operator and service identities and a permit for
the actual account. These rows define admission requirements for implementation.
They do not enable a connector or change any currently enforced gate.

The first local live connector is Papertrade. Account identity is the venue account, not a credential identifier: connector, trading mode, chain ID, Exchange proxy and wallet form one scope. Account identity is derived from the loaded adapter deployment, not caller declarations. The first Papertrade live release accepts only chain 999 and Exchange proxy 0x6cd5661646289fb6e65ea5c032310fded797d0a2, matching the actual signing and journal domains. Unsupported mode, chain, Exchange or overridden endpoint deployment is refused before locking or creating storage. Addresses are validated 20-byte EVM addresses normalized to lowercase. The manifest must equal this derived identity; it cannot select a second scope for the same actual adapter target. The configured native engine AccountId is presentation/routing identity and cannot distinguish two controllers of the same wallet. Session keys, API keys and local file names are excluded from account identity.

## Local run manifest and permit

The strict versioned manifest binds:

- local run UUID, monotonically increasing configuration revision and explicit control source;
- strategy artifact and configuration digests, entry point and declared instruments;
- normalized account identity and a reference to the encrypted trading credential;
- engine version, toolkit identity, requested leverage and settlement currency;
- maximum order and total notional, maximum loss, stale-data and stop policies;
- stop position policy and confirmation deadline, never an implicit success on timeout.

A separate operator authorization command signs an immutable local permit using a local management signing identity. It binds the exact manifest digest, operator identity, permit UUID, issue and expiry times and the expected authorization epoch. The daemon verifies the signature against a provisioned local trust root; it cannot authorize itself. The management signing material is not the venue trading session key. Production requires a separately controlled offline signer or an isolated operator identity: the daemon and loaded strategy cannot read or decrypt the management private material, invoke its signer, or replace the provisioned public trust root. In a container, do not mount signing material or its decryption identities; mount the trusted public root read-only, drop mount/admin capabilities, and run as a non-root identity. Bare-host production needs an equivalent independent service identity and file ownership boundary. Sharing an operator UID, writable trust root or management decryption identity is development-only and must not pass production preflight. Test attempted signing, material access and root replacement from the real daemon identity, not a mocked permission check. Untrusted manifests never select the trusted root or signing identity.

`arx-runner local authorize` is the bare-host operator command. Invoke it
with the protected interpreter and `-I -B`. The fixed administrator policy
binds the operator UID, management public key, private key path and control
registry UUID. The command checks the actual operator UID before opening
the key. The key is an unencrypted PKCS#8 Ed25519 PEM, owned by the operator
with no group or other access. The key must match the policy public key.
Pass the protected run manifest, expected authorization epoch, expiry and
exit deadline. `--not-before-utc` defaults to the issuance time. UTC values
use six fractional digits and a trailing `Z`. The command emits one exact
canonical signed envelope on stdout. Install those bytes unchanged where
the Host can read them. Signing takes no execution lease or venue action.

Permits use explicit UTC instants. Expired, future-invalid, wrong-account, wrong-authorization-epoch, reused-after-supersession or digest-conflicting permits refuse new activation before importing strategy code. Renewal and configuration changes require explicit operator authorization. Expiry blocks new risk; a valid, independently checked reduction/stop path remains available to the extent the venue still accepts the trading credential. No promise of executable exits survives an expired or revoked venue session.

Mutable source directories are not local live artifacts. Material is prepared and verified before activation; the existing toolkit/engine identity judge is reused after its normal review and integration. Local verification is not platform release approval or promotion evidence.

The runtime toolkit observer can return an identity and the SHA-256 of the exact
file bytes used for that same observation. It performs one stable regular-file
read, then validates and hashes that byte snapshot. An untrusted observation
supplies no bindable digest; the existing identity-only API retains its behavior.
This observation does not prove installed wheel contents, management-key
isolation, filesystem ownership, permit validity or activation readiness. The
local host must independently enforce those boundaries before strategy import.

Local material preflight matches the run manifest to the prepared wheel reference,
release BOM digest, verified entry point and same-read toolkit identity digest.
Both recorded toolkit versions must equal the observed version, and the existing
release build identity judge checks the toolkit digest, adapter wheel and engine.
Preflight requires the strategy's declared Papertrade instruments and leverage to
match the run. It rejects trading scope overrides and returns only the frozen
effective configuration with the exact input bytes hashed and the artifact schema
checked. Numeric schema comparisons use exact fractions with a bounded decimal
exponent to limit expansion. Schema resolution has no network retrieval.
Preflight neither grants a permit nor
imports strategy code. The host must provision and verify the runtime identity
source independently of the caller and enforce both permit and account ownership.

The loopback simulation uses a dedicated state directory and the normal local
operator permit. `arx-runner local simulation-init` creates its registry and
`arx-runner local start` accepts only a numeric loopback HTTP origin, with no
proxy in the process environment. The foreground CLI handles SIGTERM and SIGINT
by asking the Host to freeze opening orders and confirm its exit. The paper
trading route maps a strategy entry signal to the fixed signed quote lot and
uses GTC. The Host selects the mandatory hedged execution representation in the
verified adapter's configuration so the Native venue position ID survives the
fill. This does not change the signed inputs, strategy wheel, or its
instrument, strategy parameters, or venue leverage. A strategy or Host close
must match the complete size of one specific Papertrade position.

The Host refreshes the existing budget supervisor independently of strategy
readiness once trading is ready. It drains on a loss latch, a stop request, a
strategy stop, or exhaustion of the authorized signing and confirmation window.
Stop completion requires fresh reconciled Native evidence and no remaining
owned exposure or in-flight intent. Unconfirmed shutdown retains the existing
ownership record. Recovery opens the original journal and state at their
registered bounds and leaves opening disabled. The account lease remains held
until the Native task has actually stopped, including during coroutine
cancellation. These endpoints are for simulation and do not qualify the
production identity, transport, or vault.

`arx-runner local production-preflight` is a separate foreground startup path
for read-only validation. Run it with the protected production interpreter as
`<runtime>/bin/python -I -B <runtime>/bin/arx-runner local production-preflight` and supply
the protected manifest, permit, strategy wheel, strategy manifest, release BOM
and effective configuration. On macOS it reads the fixed root-owned policy at
`/private/etc/custos/plan43/runtime.json`. The policy pins the dedicated
non-login service UID, the separate operator and public key, the control
registry UUID, the SOPS executable and age vault paths, and the runtime wheel
and toolkit identities. The service must receive a permission denial when it
opens the designated management key path. Deployment acceptance must also
exercise a failed management signing attempt and trust-root replacement under
that actual identity.

The fixed production state directory on macOS is
`/private/var/db/custos/plan43`. Provision its private `control` directory
once as the service identity, then pin the generated registry UUID in the
administrator policy and signed permit. Startup requires the existing
registry and the pinned UUID. It refuses missing or substituted state.
The simulation commands refuse this directory, its descendants and macOS
case aliases before opening or initializing simulation state. They also
refuse a simulation control directory whose resolved path points into
production storage.
Preflight holds the account lock while verifying the candidate authorization
epoch, registered store paths and the SQLite continuity floor. It can report
that a previous run requires recovery, without claiming an execution lease or
validating recovery of the Native journal. Recovery is ineligible for fresh
opening. After the asynchronous read completes, preflight rechecks that the
held file still names the registered lock and that preparation still matches
the registry and original stores.

The command verifies the installed runtime and the signed inputs. It decrypts
the scoped age vault entry to derive its public Papertrade session address and
then creates a disposable Native observation journal. The Native node has no
signer or strategy. For initial admission, the public flat account material,
including the session list and available and reserved funds, must match the
Native material digest. Each source must satisfy the signed maximum age. The
balance must cover the signed order margin and the registered session must
outlast the exit window. The command reports `execution_enabled: false` and
returns an error status when the account preconditions fail. Treat its result
as point-in-time evidence. A live startup must establish its own fresh
account evidence and acquire the registered account lease.

`arx-runner local production-status --run-manifest <path>` reports a point-in-time
sample from the protected local registry. Invoke it as the service identity
with the protected interpreter and `-I -B`. It opens SQLite in read-only mode,
checks the named lock against the registered inode and briefly probes it with a
nonblocking shared lock. The command creates no account guard or execution
lease. The output names the requested and registered run IDs, the registered
phase, authorization epoch, process generation and the observed lock state.
An occupied lock can reflect preparation or shutdown. A free lock and an
unretired registration indicate recovery is required. A retired registration
records the prior run's retirement. Venue exposure and strategy readiness
require their own observations. The status command does not access credentials
or open a venue connection.

`arx-runner local production-start` takes the same protected material inputs.
It uses the production registry, profile, vault and compiled Papertrade
endpoints. The account lock covers permit preparation, the public wallet read
and the final authorization check before store activation. A fresh run or
replacement needs a flat account, enough unreserved collateral for the signed
order margin and a registered session that outlasts the exit window.

The exclusive execution lease binds the actual Native journal and SQLite
state. The foreground Host admits dispatch only after the held journal reports
fresh, healthy, reconciled account evidence, trading coverage through that
account block and the expected session address and expiry. A fresh opening
also requires the public flat account material to match the held Native
material, including reservations. Strategy submit, close, modify and cancel
calls are blocked while admission is pending. If startup cannot be confirmed,
the Host stops and preserves the recovery record.

Recovery retains the registered state and journal. Native startup reconciliation
can restore a fill before the strategy receives callbacks. Before attempting
to flatten, the Host checks unsettled dispatch records against the held Native
journal and the canonical cache. It applies a single terminal fill only when
the original route, intent, position and quantities agree with reconciled
account evidence. It uses the same stable venue trade identity as the live
callback, so a later duplicate does not change economic exposure. A proven
no-fill outcome uses the existing no-execution settlement. Ambiguous outcomes
remain outstanding.

Recovery verifies the current
session and held reconciliation while keeping the Native increase blocker
frozen. Close and cancel remain subject to the existing ownership, journal and
venue checks. SIGINT and SIGTERM request a drain in the foreground Host.
Production procedures require separate service isolation and bounded real
venue acceptance before running this command on a funded account.

`arx-runner local prepare` runs this preflight using local manifest, wheel, BOM,
effective configuration and toolkit identity input files. It verifies material
in a disposable private directory and reports the exact digests. A successful
result has status `materials_prepared`. This command accepts a toolkit identity
path for material inspection only. Starting a run requires the separately
provisioned runtime identity, operator permit, account lease and Host supervision.

The Nautilus strategy toolkit maps Papertrade's configured native symbols, such
as `BTC-USD-PERP`, directly to the `PAPERTRADE` venue for both pair contexts and
external-order claims. Foreign pair aliases are refused rather than translated.
Papertrade is a derivative connector, but its strategy pricing subscribes only
reference quotes; those observations are not venue trades or native mark-price
events. Optional tick monitoring must explicitly choose quote ticks. Modes that
require conditional venue stops are refused at config construction. This toolkit
mapping does not enable the host's live venue capability or prove strategy sizing,
loss exits, recovery, artifact compatibility or production readiness.

Native bulk historical bars complete the toolkit warmup gate only after the
engine has updated registered indicators. The callback never sends those bars
through live signal decisions or updates indicators a second time. Empty or
uninitialized history does not mark readiness, and completion failures stop the
strategy. Intermediate snapshot checkpoints are refused on this bulk path:
their historical indicator values are unavailable after the engine has already
processed the complete batch. Refusal preserves the checkpoint requirement;
comparing every checkpoint with the final indicator value would not validate it.

The internal `custos.local` authorization adapter now defines immutable version-1
run manifests and Ed25519 permits. Manifests bind the existing exact
StrategyArtifactRefV1, release BOM and toolkit identity digests, effective config
digest, entry point, native instruments, vault alias, account, data/stop policy
and explicit USD limits. Amounts are canonical positive decimal strings; leverage
is a strict integer. Order notional equals margin times leverage, and account
exposure must fit the declared capital and leverage. Validation uses an isolated
Decimal context. The loss amount is a risk freeze/exit trigger, not a bound on
the final execution loss. Manifest validation does not establish venue minimums,
funding, material integrity or installed-engine capability.

A permit binds the manifest digest, run, account scope, canonical control registry
UUID, target authorization epoch, operator and management-key fingerprint.
Issued/not-before/expiry and the required `exit_until_utc` instants are explicit
canonical UTC text with six fractional digits. The exit instant must be no
earlier than expiry. Both bounds must project to strictly positive UTC seconds
in the native AtomicTime nanosecond range. The Ed25519 signing frame is
`alephain.custos.local-run-permit.v1` followed by a NUL byte and the canonical
permit JSON. `permit_digest` is the SHA-256 of the complete canonical signed
envelope, including the signature; preparation, verification and recovery use
that same identity. Both documents reject duplicate keys, unknown fields and
noncanonical bytes. The signing function only consumes an explicitly supplied
key object and does not load or generate management credentials.

`VerifiedLocalRunAuthorization.execution_window` projects the signed expiry and
exit instant into an immutable pair of exclusive native bounds. Integer
timedelta division floors each bound independently, without float conversion or
adding the manifest's stop confirmation timeout. Different microseconds in one
second may produce equal bounds. Native intent admission still requires the
actual signed deadline strictly before the selected bound and enough remaining
venue-session lifetime; signature validity alone proves neither. Activation
verification still requires the current instant strictly before expiry. This
projection does not implement an expired-permit activation path or a separate
observation/exit service. Such a service must independently verify the same
signature and durable owner, then authorize only checked reductions; it must
not use an `allow_expired` flag to reactivate strategy decisions.

Verification consumes kernel-provisioned public keys and operator mappings, the
actual adapter account, current registry UUID and the complete prepared claim.
It compares the checkpoint's run, local source, account scope, registry UUID,
target epoch and permit digest, then retains that exact checkpoint for the same
guard's claim. It never grants ownership, imports strategy code or starts a
client. The signed target epoch is distinct from the expected current epoch
used by registry CAS; process generation is not signed. The same valid permit
may therefore authorize recovery with a new process generation. Real daemon
key/root isolation, material binding, lifecycle readiness and the native final
send gate remain separate acceptance requirements.

## Account control store

The internal cash loss budget is an implementation foundation, not runtime
readiness. Risk schema 4 binds one account budget UUID and an explicit
uninitialized row to its enable audit before creating a baseline. A baseline
requires a fresh, flat pre-trading observation with no inherited economic
history. It survives process recovery and replacement permits. Missing rows,
cleared enable markers, conflicting source checkpoints or old audited state
pointers refuse recovery; they never create another initial baseline. Schema 3
is refused rather than automatically initialized with empty cash history.

Cash and non-debt collateral use the protocol's 18-decimal raw amount. Exact
Fraction arithmetic compares initial cash equity with current conservative
equity, excludes unrealized gains and counts fees already included in cash
once. A confirmed cash-only loss crossing the permit threshold latches before
waiting for cache or fill delivery. Changed cash-flow counters and unsupported
queued/debt funds are source faults, not assertions of trading loss.

Normal cohort gaps retain an account-scoped pending origin. Repeated samples,
process recovery and late complete data cannot extend its deadline, which uses
the permit's account-age budget. Pending refuses new risk without permanently
latching before its deadline. Both reservation and final local dispatch marker
checks audit this retryable refusal in their transaction, then raise it after
commit. Only this pre-Native refusal may withdraw the current process's unsent
prepared reservation. An exception after entering Native retains uncertainty.

Ready admission checks the current permit's exact loss threshold, account age
and mark age, including when a replacement permit tightens them or an old
reservation is replayed. Source and per-position mark watermarks persist across
pending; read time cannot renew source validity. Every budget transition
extends its previous audit head. Repeating the current body is idempotent, but
ready/pending/ready transitions do not reuse an earlier head. A SQLite JSON
expression index supports the budget-specific audit-head check. Audit and
storage failure freezes the same local risk blocker.

The internal observation DTO alone proves neither Native provenance nor
cache/ledger agreement. The actual held-probe/cache producer, independent
watchdog, Native final freshness constraints and host activation remain separate
implementation and acceptance requirements. Unbound amount primitives remain
component interfaces; they are not an independent live entry point.

One durable account registry exists in the canonical guard directory. It records control source, run UUID, authorization_epoch, process_generation, opaque owner instance UUID, phase, permit digest and transfer identity. authorization_epoch changes only on operator-authorized run/configuration replacement or control-source transfer. process_generation increments whenever a new process acquires execution ownership, including crash recovery. Both counters survive stop and restart; deleting a run never resets them. PID is diagnostic only. Every outgoing action and callback checks the tuple (authorization_epoch, process_generation, owner UUID). A valid permit binds authorization_epoch, not process_generation; recovery never changes or re-signs its authorization.

A canonical host-local guard directory is shared by both entry points. It is derived from account identity and is not selectable per run or credential. A kernel-owned OS lock prevents two local processes from holding the account while SQLite transactions persist state. A different run-state or journal directory must not select another account guard. The first release assumes one operator-controlled host; it does not claim to fence unrelated devices, users or external applications holding valid venue access.

The registry binds the lock file's device and inode as well as the account. A registered account never recreates a missing lock file during ordinary recovery; replacement or loss requires explicit repair, and a held descriptor must still match the named and registered file. Fork children close inherited lock descriptors without unlocking the parent's shared lock. A process fence inherited across fork is never usable by the child.

The account registry also binds authority/state store UUIDs, risk state identity, the original adapter journal UUID and canonical location, stable local-command-to-client-order-ID mapping, and the latest verified event/adapter coverage checkpoints. These identities cannot be selected by a new run directory. Registered storage must already exist and match before opening it for recovery. Missing storage, a substituted empty file, mismatched UUID or unproved coverage enters manual recovery and blocks new exposure; never initialize a replacement empty SQLite/redb store as successful recovery. First-time initialization is distinct, explicitly authorized and requires a verified fresh account boundary with no inherited unresolved intents. Existing journals without a UUID need an explicit owner-checked migration preserving all entries and unknown statuses before binding. Initial acquisition and replacement are compare-and-update transactions. The first acquisition creates authorization epoch 1 and process generation 1. Operator-authorized replacement of a stopped run increments authorization_epoch and requires a fresh permit. Repeating the identical current owner request is idempotent; another owner or conflicting content is rejected. A fencing-tuple mismatch rejects every callback and outgoing command before venue submission. An old process cannot release a newer owner's row.

A process crash releases the OS lock but does not erase durable authority. A replacement obtains the canonical lock and opens the registered stores, keeps the same authorization_epoch and exact manifest/permit identity, and enters recovery with a new owner UUID and incremented process_generation. An expired or otherwise invalid permit cannot activate strategy decisions; a separately defined local observation/exit service may recover evidence and perform only authorized, independently checked reductions without treating that as strategy activation. Ownership does not establish strategy readiness: no new risk is allowed before account evidence and the relevant decision state are verified.

The internal registry's expected authorization epoch is a compare-and-update precondition on the current row (zero before first registration). It is distinct from the target epoch signed by the operator: first/new authorization creates the next target epoch, whereas same-run recovery retains it. The upper authorization adapter must validate the permit against the resulting target epoch. Registry acquisition alone never verifies a signature, proves flatness, performs a cross-source handoff or grants readiness. Retiring a registry run only prevents its reuse; it is not a venue stop receipt.

The internal `account_guard` context now holds the canonical OS lock throughout
synchronous preparation. `prepare_claim` applies the same admission rules as the
final claim, checks the registered state store and returns the journal UUID and
revision floor without opening the journal. The caller can then construct an
unstarted, disconnected native client with strict registered recovery, capture
its live probe, and claim with that probe before any execution starts. Final
claim compares the entire registration with the prepared checkpoint and rejects
watermark regression, including state progress observed during preparation.
The checkpoint belongs to one guard and cannot authorize another account.

Claim transfers the same lock descriptor once to the lease; closing the old
guard cannot release that lease. A concurrent close waits for the complete
preparation interval, and a fork copy is rejected before taking inherited
thread locks or touching descriptors. Each lease retains its own identity probe.
The compatibility `claim` call uses this same preparation path. This foundation
does not yet wire the native factory, verify a permit, establish a fresh account
boundary or grant live readiness. Native client cleanup before releasing a
failed preparation guard remains a caller obligation to verify during wiring.
If claim has committed but subsequent setup fails, retain recovery-required
authority; do not erase registration or mark the account retired.

`PapertradeRuntimeStorageProbe` bridges the live native journal probe into those
registered-store checks. The kernel supplies the actual factory account and
journal configuration; the bridge verifies the native snapshot's exact owner,
UUID4, positive bounded revision and canonical path rather than attesting an
arbitrary caller path using another journal's probe. Duplicate or unknown JSON
fields, missing canonical-path evidence, a changed UUID or regressing revision
are refused. Each journal read calls the original probe, whose held storage
checks its original and canonical path against the open file identity. No redb
reopen or cached successful snapshot replaces a released owner. SQLite identity
uses the existing registered ExecutionEventStore and cannot initialize missing
state. Only the two bound paths are readable, and fork children refuse before
acquiring an inherited thread lock or calling native code. The native probe also
retains the actual journal owner creation PID and refuses a cross-process read
before upgrading its weak owner reference or touching redb. Constructing a new
Python bridge or capturing another probe from a fork copy cannot refresh that
native owner process identity.

The bridge also decodes the original held journal's account checkpoint. It
retains raw integer collateral, prices, cash-flow counters, source timestamps,
per-position identities, and unresolved intent IDs in immutable observations.
Closed fields, duplicate keys, bounded collections, route identity and original
journal identity are checked before publishing an observation. Its checkpoint
revision cannot exceed the journal revision; source coverage cannot regress.
Within one journal revision the complete observation is immutable. Later journal
writes may change pending intents without changing the account checkpoint, but
cannot change that checkpoint's source contents. A new source epoch can reset a
connection-local account revision, while global coverage and equal-coverage
material checks remain in force. Reading never refreshes source time.

The account consumer supports at most 64 positions, 256 venue operations and
256 pending intents, within a 262144-byte document. Pending IDs retain the
existing 512-character Native protocol bound. These are observation limits,
not permission to treat unconsumed positions or intents as absent. Unsupported
or unavailable evidence refuses the read. This does not establish freshness,
cache/ledger cohort agreement, a loss baseline, or execution readiness; those
checks remain necessary in the runtime composition.

This bridge is a storage-evidence capability, not a permit verifier or execution
host. Its callback must be passed to the same guard's claim and retained by that
lease. Native clients must still be constructed under that guard, disconnected,
then bound to the verified permit, risk blocker, material and readiness checks
before running a strategy. Older probes without canonical-path evidence cannot
meet this bridge's identity requirements.

## Venue authorization and observation

Read-only market/account/history/chain observation is a separate capability and does not require an unexpired trading session. It cannot sign or submit intents, renew keys or silently fall back to an execution connection that requires trading authorization. This path is required after key revocation to verify flat-transfer evidence.

Opening exposure requires sufficient venue authorization lifetime for the actual intent deadline and the admission safety budget. Reduction and cancellation have their own checked authorization/deadline rules. The current Papertrade adapter applies a one-hour remaining-life rule to connect, prepare_order and cancel_order; it does not yet meet this contract. T4/T5 must first prove the protocol acceptance domain, then separate these operations. If the protocol permits a shorter reduction deadline, bind it no later than session expiry and validate actual receipt semantics; if not, drain positions with a verified full-lifetime reserve before that cutoff and refuse an operating policy that cannot do so. Expired/revoked keys never grant trading rights. Never advertise guaranteed emergency closure after venue authorization is gone.

## Execution records and safety

The common kernel owns artifact activation, engine lifecycle, risk enforcement, reliable portfolio observations and stop completion. Local authorization and platform authorization are adapters into this kernel; there must not be a second order engine or weaker local risk branch.

Record immutable local command/event identity, configuration revision, authorization_epoch, source time and processing result. Record process_generation and owner UUID in the separate process-attempt context, not in an immutable business payload. Do not record plaintext secrets, signing material, raw signed intent payloads or unfiltered exceptions in public events. The adapter's protected journal remains the authority for its signed-intent bytes.

Local event and reservation changes use their local transaction boundary. The Papertrade redb journal and the runner SQLite database are not one atomic transaction: stable command IDs, idempotent replay and reconciliation must cover crashes between their commits. A missing record must remain unresolved, not interpreted as an absent order or free risk capacity.

The shared reservation boundary prioritizes the venue `trade_id` for fills,
including the native object's identity when its serialized event omits that
field. Rebuilding an engine event envelope must not create a second accounting
mutation for one venue fill. Fill source tokens carry the explicit
`fill-source-v1` frame, separate venue and engine domains, and a fixed-length
digest so delimiters in trade and order IDs cannot create the same reservation
event identity for different pairs. Non-fill events retain their engine event
identity; fills without a venue identity retain engine-identity fallback semantics
inside that explicit frame.
This key selection does not prove venue-history coverage, implement local risk
transactions or persist in-flight reductions. Those remain separate acceptance
requirements before independent live execution.
Historical engine-only event keys cannot be guessed into venue fill identities;
recovery must establish coverage before new exposure, rather than treating this
key change as a seamless historical ledger migration.
The real reservation store checks the instance's existing boundary fill history
inside the same SQLite transaction before replay or mutation. An older boundary
fill frame refuses reserve, replace, fill and both reduction paths, preserving
committed values instead of silently applying the same execution twice. Changing
policy or the new request's event ID does not clear this instance isolation.
Observations remain readable, and unrelated instances are not reclassified.
This is a fail-closed refusal boundary, not a migration or history-repair tool;
the affected runtime requires an explicit reconciliation decision before it can
continue, while unaccounted venue evidence remains unresolved.

Persistence failure, unreliable equity, stale account stream, incomplete fill history, ambiguous intent, changed identity or failed risk state blocks new exposure. Risk reduction requires confirmed current quantity and in-flight reduction accounting, or the venue's independently verified reduction guarantee; unavailable proof is not a reason to submit an unchecked reverse trade. Venue-accepted protective action and its unconfirmed outcome must be reported truthfully.

Platform RunnerFact production is a sink with real platform authority, not a prerequisite for local event recording. Local records never become synthetic platform facts, historical eligibility, NAV or settlement inputs.

The common execution history uses `(run_id, event_id)` for replay identity and
a contiguous, positive per-run sequence for delivery. The immutable run
header records the exact trading mode, origin (`offline_unsigned`,
`operator_permit`, or `platform_signed`), verified account scope, connector,
and strategy and configuration digests. Platform provenance has the actual
tenant, instance and spec digest. Standalone and legacy offline headers omit
these platform fields. An origin tag is recorded provenance and grants no
authority. The event records the originating authorization digest and epoch,
first process generation, source time where known, store time and a typed
payload. A replay after a restart preserves the original event, authorization,
and sequence. A new authorization grants no right to rewrite that history.

The history record and its co-located risk update commit together. Historical
records that predate complete capture remain available as legacy evidence;
the capture boundary identifies the prior store waterline. Recovery cannot
infer history coverage from the existence of a new table. A gap or ambiguous
venue outcome still requires reconciliation before new exposure.

Historical upload requires its own signed, scoped permission. It binds the
authorized sender and tenant to the source account, mode and run range.
Upload cannot acquire an execution lease or substitute for a platform
deployment. Later attachment keeps the source run UUID and origin. Receipt
progress advances only through a contiguous, durably confirmed prefix. This
contract permits historical audit reads while preserving the existing
economic opening boundary in the handoff contract.

The internal `ExecutionEventStore` persists refusal observations and local risk
mutations in the same account-registered state database. Immutable records bind
local run identity, configuration revision and authorization epoch; process
attempts are separate. The refusal `events` view and `risk_events` view share one
sequence and watermark. A complete audit export must include both views rather
than interpreting gaps in either filtered view as missing committed events.
`LocalExecutionRecorder` implements the synchronous refusal interface used by
the platform order gate. A refused record freezes further risk increases.

`LocalReservationStore` implements the existing reservation port and reuses the
common reservation and FIFO cost calculations. It accepts a genuinely verified
local authorization only when its complete signed permit digest equals the
actual claimed lease's durable permit digest. Prepared but unclaimed material
cannot supply different limits for the same run or epoch. Each operation checks
the current lease and registered state identity. Registry and journal probes
complete before acquiring the risk database write transaction; the risk lock
must not be held while calling back into those identity probes. Failure of the
post-commit lease check freezes risk but cannot reverse a committed venue fact.

The first local-risk binding atomically binds one account scope in metadata and
creates its risk latch in this registered database. This first-release database
serves one account. After binding, a missing latch row, missing table, conflicting
account or unavailable metadata is storage failure, never permission to insert an
empty replacement. There is no compatibility parser or automatic migration for
an earlier local-risk schema. The account-wide latch is one-way and survives
owner replacement, run changes and permit renewal. Unreconciled reservations or
cost exposure from an earlier run freeze a new owner rather than authorizing it
to continue an inherited strategy.

Reservation and cost exposure mutations, their immutable audit records and any
account latch commit in one SQLite transaction. Reserve and replace require a
current permit and an unfrozen blocker; executed fill and complete-reduction
facts remain recordable after permit expiry. Post-trade limit breaches preserve
the executed amount and latch before reporting refusal of further risk. A nested
savepoint protects each attempted economic mutation: if semantic or supported
numeric validation fails while applying a venue fact, its partial changes roll
back before the outer transaction records unapplied evidence and freezes the
account. This is unresolved execution evidence, not an applied fill or free
capacity. Storage or audit failure freezes the in-process blocker and propagates;
reads use the same failure handling rather than returning an empty portfolio.

Venue fill identities are unique across the account, independently of run,
permit and process generation. Replays retain the original economic result and
append process-attempt evidence. A conflicting identity or a fact owned by an
earlier run is retained as a refusal and freezes the account. Unusable input is
represented by a bounded digest and structured reason; a stable venue identity,
when available, remains pending so corrected input cannot silently reapply it.
Unknown original ownership remains null. Fills without stable venue identity
cannot be silently treated as complete local-risk history.

External monetary and quantity inputs require finite exact Decimal values in
the supported domain. Calculations use an explicit isolated context, independent
of ambient and default Decimal settings. Proportional residual reservations with
more than 120 fractional places round upward to 1e-120; this never releases extra
capacity. A confirmed complete close releases its recorded entry cost even when
exit notional differs. Partial closes remain unapplied and freeze risk in this
first release; the backend never invents a reverse trade or a position quantity.

This component accounts for reserved notional and entry-cost exposure. It does
not yet implement marked exposure, reliable equity, fees or the maximum-loss
trigger, native blocker wiring, runtime entry or
live admission. Its unfrozen state is not readiness. These remain necessary
before independent production execution can be enabled.

The common submit gate now retains the Native position_id, client_id and params
arguments before judging an order, including their positional calling form. It
rejects duplicate or unsupported argument names before reserving, detaches the
parameter dictionary from caller-owned mutable values and forwards that same
captured content to Native. This preserves target evidence without changing an
ordinary call that supplied no optional arguments.
Parameters must contain only plain JSON builtin values, finite floats and
string dictionary keys. Container subclasses and custom scalar values are
refused before reservation because user-defined copying hooks could preserve
mutable aliases. Tuples are captured as JSON arrays; nesting at 128 levels and
cycles are refused before Native serialization.

The Papertrade reduction-target parser requires an explicit canonical uint256
venue position, matching any simultaneous Native position ID and params target.
An explicitly null or malformed params target cannot silently fall back to a
second target. It reads one current hedged cache position and verifies the
configured Native account/client, instrument, opposite direction, reduce_only
and full exact base quantity. It does not infer flatness or close quantity from
a netted pair of positions. The returned ReductionTarget is immutable evidence
and includes a deterministic params digest. Configured routing identities come
from the kernel's actual factory binding; they do not select another wallet.

This parsing capability does not itself grant authorization or establish
original-run ownership. LocalReductionClaims now combines that evidence with the
actual claimed permit digest, authorization epoch, process generation and
original entry-cost rows in the registered SQLite. Native routing must be bound
explicitly from the actual factory, once, before this capability can be used.
The account metadata persists that Native route: rebuilding a Python store
cannot return to claim-free accounting or select another factory identity.
Incomplete binding, or missing binding with existing claim history, is refused.
Target account/client, instrument, opposite direction and full position quantity
must match. Outstanding entry reservation also prevents a full-close claim.

Active claims are unique by account and venue position, while closing client
order IDs retain immutable target and ownership across all states. Two hedged
positions may each close in full. A prepared claim commits before a separate
single-use dispatch marker; that marker means Native may have been called, not
that an order was accepted. A Native exception must retain an unknown claim and
freeze new risk. Only a current-process prepared claim may be marked not-sent.
Neither an acknowledgement nor an empty cache releases an active claim.

Recovery retains all active claims and latches new risk. An inherited prepared
claim cannot be dispatched or marked not-sent by the next process. The current
verified permit may authorize a full exit after entry expiry until its separate
exclusive exit deadline, while late actual facts remain recordable afterwards.
This does not add a new strategy activation path for expired permits.

The claimed-reduction fill API requires the closing client ID, actual position,
instrument, side and exact full quantity. Stable venue identity is checked
before applying its cost release. Original entry-cost release, claim settlement,
the immutable fact, audit and any necessary latch share the same transaction.
Repeated facts do not settle again; conflicting or unusable facts retain a
pending venue identity and freeze risk. A synchronous fill already recorded as
terminal cannot be overwritten by a subsequent dispatch exception.

Local risk schema 3 requires the claim and Native dispatch tables and refuses historical schemas 1/2 or
missing state without rebuilding an empty ledger. The old cost-accounting APIs
remain usable in unbound component tests; once Native reduction routing is
bound they refuse claim-free reductions. They are not a local live admission
path. Actual Native acceptance of the outbound boundary, terminal non-execution
proof and complete runtime risk enforcement remain necessary before any local
live entry can be enabled.

The shared RunnerReservationBoundary now explicitly accepts platform_memory or
a durable reduction port. A local lease requires the durable port and the exact
same lease, run, fixed permit policy and reservation store. The Native binding
uses one canonical cache and the durable factory account/client route; rebinding
another cache or applying platform policy renewal to a local permit is refused.
Platform composition explicitly retains its existing memory behavior.

Local single-order submit prepares its full-position claim and obtains the
single-use dispatch marker immediately before calling Native. An exception after
that call retains unknown close state, or retains an opening reservation and
persists a risk latch. Direct close, order lists and modification are refused;
the complete reduce-only single-order path is the local exit path. Persisted
claims also provide risk-reducing classification after memory or cache loss.

Local fill handling selects the persisted closing client ID before reading any
opening-order cache relationship. Actual Native account mismatch or unavailable
fill valuation retains pending venue evidence and freezes new risk. Native fill
types in component tests validate the callback ABI, not actual venue execution.

Generic Native terminal events do not release local claims or opening capacity.
The execution manager can synthesize rejection or cancellation after query
timeouts while the original signed intent may still execute. These observations
retain unknown state and a durable latch; a later verified fill remains
recordable. Release after terminal non-execution still requires a dedicated
adapter-held per-intent proof. A journal UUID/revision alone does not provide
that proof. Actual node integration, complete risk enforcement and local runtime
entry remain unaccepted; these components do not enable live admission.

PapertradeRuntimeStorageProbe additionally reads per-order evidence through the
same held Native probe, bound to the configured adapter account and client. The
closed, bounded JSON result carries one transaction's journal identity and one
of missing, unproven, filled or proven_no_fill. Duplicate or unknown fields,
conflicting routing, changed UUID/path/owner and regressing revision are refused.
Process fencing precedes both the Python lock and Native call; no successful
observation is cached as a substitute for the next read.

The immutable no-fill result checks the original binding, proof journal UUID,
command Keccak and sealed revision. never_submitted and expired_with_coverage
have separate closed source shapes. Expiry requires continuous scan and account
coverage past the original deadline, with exact positive account revision. The
Native producer verifies the private historical snapshot witness in its same
read transaction; this reader neither exports that snapshot nor runs another
chain scanner. Consumer protocol tests use fixture JSON and do not substitute
for actual Native acceptance. This read-only seam changes no risk schema or
settlement and grants no reservation release, execution or live admission.

The original generic release and replacement APIs remain available only to
unbound component accounting. Once the Native route is durably bound, both
operations are refused within the economic transaction, before replaying any
previous success. Reopening another store object cannot bypass the persistent
gate. Refusal preserves the reservation, records the fault and latches new risk.
Dedicated current-process pre-dispatch withdrawal and proof settlement remain
separate APIs; the legacy guard itself supplies neither release nor admission.

The internal Native dispatch ledger binds the original order semantics and
Native parameter Keccak to one run, authorization epoch, process generation,
permit and registered journal. Account plus client order ID stays unique across
runs. The first Missing journal revision is retained; it does not itself prove
no submission. A single marker is committed before a Native call, jointly with
the reduction claim's dispatching transition. Managed claims cannot independently
use the older dispatch/not-sent APIs, including the interval before their Native
dispatch row is prepared.

Local withdrawal requires the current process's prepared marker and, for a
reduction, its still-prepared same-generation claim. It cannot withdraw an old
process's preparation or a dispatching/unknown claim. A no-fill settlement must
match the complete original binding and journal, have a sealed revision strictly
after the first Missing observation, and meet the continuity floor freshly
observed by the existing lease guard. SQLite reads that last guard observation
without acquiring the registry or probing the same SQLite database from within
its transaction. Every Native proof still requires a fresh held-probe read.

No-fill settlement and its audit share the risk transaction. Opening capacity is
released; a reduction becomes proven_no_fill and gives back its claim while
retaining original position cost. Duplicate proof consumption checks identity
and current facts first. Known or pending conflicting venue facts refuse
settlement. A later contradictory opening fill keeps its actual economics and
stable venue identity and latches risk. Existing latches are never cleared by
proof settlement. Audit or marker failure rolls back all related mutations.

The local outbound port now consumes observations from the registered held
probe and compares the Native factory's parameter Keccak against the same
captured submission. Construction checks the producer's actual account and
execution client through a fresh read-only Missing query. An omitted client is
bound explicitly in the captured dispatch arguments before risk preparation;
another explicit client is refused. Preparing requires a previously absent
Native client order ID. Both opening and reduction dispatch commit their marker
before calling Native. A terminal callback only requests a fresh proof read;
Missing, Unproven and Filled observations never release capacity. Rollback uses
the dedicated current-process pre-dispatch withdrawal, not generic release.

The Native engine may fall back when an explicitly named execution client is
missing. Local host admission must therefore prove that the same engine has
exactly the registered execution client and seal the outbound gate before
removing it. Component fixtures do not prove that topology. Actual LiveNode
acceptance, host admission and complete risk enforcement remain unfinished;
these components grant no local live entry.

## 全部声明市场的行情覆盖

持久现金预算的内部观测同时保存逐仓估值和独立的
`market_timestamps_ns`。后者是最多 64 个市场身份与原报价时间的不可变集合，
完整 ready 必须精确覆盖当前已验签 manifest 的 `instrument_ids`；空仓也必须
具备这些报价。初始 baseline 检查报价，ready 截止取账户、逐仓 mark 和全部市场
报价截止的最小值。每次准入都重新核对当前市场集合和报价年龄，新许可新增市场
时旧 ready 只产生临时拒绝，完整新观测之前不得开仓，账户 baseline 不重设。

市场行情独立于账户 checkpoint，不进入账户来源内容一致性比较，但进入完整
观测、风险审计和独立的持久市场水位。正常 pending 中收到的合法新水位也保留，
缺项不能删除它；重启后仍拒绝回退。账户预算生命周期最多保存 1,024 个不同
市场水位，超过边界时拒绝并冻结，不丢弃旧水位来继续运行。已有 pending 的时钟
回退和超时检查优先于市场缺项的临时返回；超时走原持久故障和 latch 路径。

风险数据库 schema 5 和观测状态 schema 2 明确要求这部分历史。旧 schema 4
不自动迁移为已具备市场行情的 ready，必须按明确恢复流程处理；这里不修改历史
验收收据。本节只定义内部观测与持久准入，实际行情采集、同 node cache 核对和
Native 截止更新仍须由宿主接入，不能仅凭构造该 DTO 启用实盘。

## Readiness, restart and stop

实际账户采集使用 `LocalReservationStore.risk_cohort()` 读取原注册 SQLite。
接口在同一 lease 和同一事务内核路由、活跃开仓成本、关闭 claim 及其 Native
marker，返回冻结的 tuple；`state_sequence` 是该事务看到的原审计水位，本身
不证明账户、成交或来源完整。未绑定 Native 的金额组件不能提供这个观测。

接口独立检查本地 prepared 和 dispatched 记录与经济行的关联，不能因关联行
缺失或错误变成零金额终态而返回空仓。合法开平仓历史通过原 venue fact 与对应
审计 payload 核对后排除，保留其原 run 身份；当前进程的未发送撤回也不再算活跃
风险。每类活跃订单及关闭 claim 最多 256 项，Native marker 历史最多 4,096 项，
单个完成事实查询最多 256 项，超界拒绝并冻结，不截断数据继续运行。

读取不制造 fill、不释放预留、不清 latch，也不授予 ready。现有 owner 构造器
对旧 run 的 dispatched marker 仍保守要求恢复，完整开平仓之后也可能触发此门；
本读取接口不自动解冻它。空仓交接必须另行核对这项恢复条件。实际 held probe、
cache、行情、Native 账户摘要门和宿主仍需在后续共同接线验收。

原执行 client 的 held account probe 返回 `account_source_healthy`、
`session_key_address` 和 `session_key_expiry_raw`。所选地址来自该 client 的
实际 signer；注册期限来自同一账户 checkpoint 的 session 注册表。无 signer
时地址和期限均为空，未注册的所选 key 保留地址且期限为空。它们都是公开元数据，
不包含私钥、签名或完整注册表。消费者保持闭集解码和原整数精度，不能以这些字段
代替 key 可用性、退出储备或真实下单授权。

通道健康在持久账户读取后另行采样，不属于账户 checkpoint 的原子内容，允许在
同一个 journal revision 内变化。消费者只对该字段豁免内容一致性检查；所选地址
必须在同一个 held probe 生命周期内保持不变，注册期限只能随新 checkpoint
更新。通道健康不证明 indexed 来源时间仍新鲜，也不能延长风险截止。

Native risk blocker 的 `require_fresh_observation()` 单向启用增险新鲜度约束，
初始截止为零；`set_observation_valid_until_ns()` 仅在启用后接受精确的无符号
Python int。零截止临时关闭增险，更新截止不能撤销永久 freeze。实际 Native
发送在所有阻塞读取之后重新采样纳秒时钟，严格要求当前时间早于截止。平仓和撤销
开仓保留原减险分类，继续受原账户来源、签名、session key 和退出窗口约束。
Host 尚未接入这条约束；这些原语本身不授予本机 live 准入。

`PapertradeRiskSource` 从原绑定 held probe、SQLite cohort 和一次捕获的
Native cache 采集现金输入。前后两次账户读取及缓存经济身份比对，防止把较新
账户现金与较旧仓位成本拼接。缓存交付间隙保留最新单个 checkpoint 的现金，
同时标记估值未完成。所有 manifest 市场均需本轮运行期间收到的报价。
负浮盈使用原始 margin 和 entry 计算；缓存精确数量、Native opening 证据及
原 SQLite 成本必须一致。首版不支持 `useDebt`。session 注册期限必须覆盖完整
的声明退出窗口。

采集本身不初始化预算、不更新 Native 准入，也不授予 Host readiness。当前
Papertrade QuoteTick 表示 reference mid，bid 与 ask 相等；减去或加上一个 tick
只是参考标记的保守量化，不代表场所 BBO 或保证可成交的退出价格。适配器目前对
terminal 市场使用冻结中价及本地时间戳，单靠采集器不能证明其行情仍在更新。
生产启动之前仍需明确拒绝 terminal 市场，并完成实际数据流验收。

`PapertradeRiskSupervisor` 将原采集器与同一个 store、blocker 和时钟绑定。
构造时单向启用 Native 账户摘要约束并把截止置零；只有原持久现金预算 ready，
才更新对应账户摘要及预算截止。缓存或标记来源故障之前先核已知现金亏损，达到
阈值优先记录原损失故障。永久 freeze 不会被新摘要、重新创建监督器或旧 ready
观测解除。首次 baseline 仍只能取可靠交易前空仓，缺行情的启动等待有界。

原执行 port 一次绑定该监督器，开仓预留前和 prepared marker 之后同步刷新。
仅本代尚未进入 Native 的 prepared/Missing 可不算未决；临时 pending 走原
未发送撤回，Native 调用后仍保留未知。定向完整平仓不附加这层开仓估值刷新。
异步 watchdog 独立于行情回调运行；异常、owner 丢失或停止关闭增险，停止同时
永久冻结同一个 Native blocker。Host 必须管理 watchdog 生命周期和失败状态，
包括任务尚未启动就被取消时显式 close；单独创建模块不构成 Host readiness。

Readiness requires an alive node, actual data and execution connectivity, initialized reliable account/portfolio state, completed account reconciliation, active risk enforcement and durable current authority. The current blanket live refusal may be replaced only by proved checks, not a mode-based true value.

Adapter recovery proves order/position identity and execution evidence; it does not prove the strategy's algorithm state. After unclean exit, recover in a no-new-risk state. If decision state cannot be reconstructed, expose recovery/exit controls, reconcile and flatten as authorized, then require a new manifest/permit for a new run. Do not restart the algorithm from an empty state against inherited exposure.

Stop rejects new risk first, handles pending risk-increasing intents and requests the declared position policy. A successful response requires observed engine termination and a confirmed account/intent result. Timeout returns stop-unconfirmed or recovery-required, with residual exposure and uncertain requests explicit. A health probe, request acknowledgement or empty engine cache is insufficient.

## Required falsification cases

Concurrent owners for one wallet, false chain/Exchange declarations against the same adapter, different session keys on one wallet, different run directories including missing original journals with unknown sent intents, stale epochs, PID reuse, owner release after replacement, crash before/after commit, record failure, unknown intents, account-stream silence, incomplete history, permit expiry during exposure, remaining trading-key lifetime below one hour, read-only verification after revocation, valid permit across a changed process generation, management-signer/root access from the daemon identity, late callbacks after transfer and partial stop must have behavioral tests. No fixture or local node test counts as real-funds acceptance.
