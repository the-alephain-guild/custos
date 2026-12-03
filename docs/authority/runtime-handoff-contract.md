# Flat runtime handoff contract V1

Status: accepted contract-only foundation for implementation after independent Astra review. This contract defines an explicit transfer protocol; connecting a dashboard or registering a runner does not transfer trading control.

## Scope

First release: one operator-controlled host, one dedicated venue account, one active execution run. Both local-to-platform and platform-to-local transfer require a verified flat boundary. Live position adoption, cross-host transfer and automatic fallback are unsupported. Trading mode remains unchanged; control source changes explicitly.

The platform retains its identity, business approval, admission, account opening and signed-command requirements. A local permit cannot satisfy platform admission. Failure of a platform service does not authorize a local controller.

## Transfer evidence

An immutable transfer record binds schema version, transfer UUID, normalized account identity, source control source/run/authorization_epoch, intended target source and run, expected target manifest/artifact identity, observed account boundary and source credential disposition. Target platform identifiers must be real, not invented to fit a local row.

Flat evidence covers all open positions on both sides, open orders and queued/potentially sent intents, complete relevant history/chain scan coverage and a fresh account snapshot. Coverage block/time/revision and local adapter journal identity are recorded. Account state that cannot be read is unknown, not zero.

No-unresolved-intent is independent of no-open-position. A queued open can recreate exposure after an empty account snapshot. Cancelling a request is not sufficient until terminal evidence or effective credential revocation makes later execution impossible. Old credential authority must be revoked or equivalently fenced and verified before the new source can open exposure. Final account/history/chain observation uses the independent read-only capability and must remain available after the old session is revoked; attempting to reconnect the old execution client is not this proof. The operator performs main-wallet revocation; the daemon never receives the withdrawal/master-wallet private key.

## State machine

- `active`: the current source alone may request trading under its valid authority.
- `draining`: transfer accepted and persisted; new decisions and exposure are rejected; only authorized reductions, cancellation and account checks may continue.
- `flat_verified`: source node ended, account and history coverage prove no position/order/unresolved intent, and old trading authority is fenced.
- `target_prepared`: the target's normal authorization, admission and account-opening preconditions are accepted, with trading still disabled.
- `transferred`: one local compare-and-update commits the expected old authorization_epoch to a new target authorization_epoch and permanently retires old source callbacks.
- `target_active`: the target re-verifies current account/intent state and satisfies its normal readiness checks.
- `blocked`: missing, stale or conflicting evidence; no source may increase risk until explicit recovery resolves it.

This local state machine does not duplicate platform business states. Public platform messages and local transfer records are distinct contracts. Local preparation verification and ownership commit require platform consumption and activation before a real transfer is accepted.

The local source can persist `draining` under its current execution lease.
The trusted caller supplies the immutable source and target request and freezes
the actual Native risk-increase blocker under the same process action guard
before recording it. The prepared order and dispatch boundaries check the
record. The Host uses the existing reduction and shutdown path on observing the
drain. Intents already dispatched still require terminal venue proof.

The first drain upgrades the internal registry schema and inserts the request
in one transaction. A runner that understands only schema 1 refuses a changed
registry. While the record exists, the original permit can recover an
unretired source for exit. A retired source cannot establish another run
through the ordinary claim path. The drain grants no target authority.
The independent flat proof, credential revocation proof and target ownership
transaction are separate steps.

### Source credential history

Before admitting dispatch in each production process, the Host records the
public session address selected by the reconciled, held Native journal. The
record binds the source run, authorization epoch, process generation and
Native checkpoint. It uses the internal registry schema with the durable
session table. Changing the vault entry during recovery preserves earlier
public identities and records the newly selected address in its own
generation. No private credential bytes enter the witness.

Reading the complete revocation target history requires a retired source and
contiguous witnesses back to the first process of its authorization. Legacy
or interrupted histories with missing generations cannot supply that proof.
This history establishes the addresses to check through the independent
read-only venue observation.

### Source stop and independent venue observation

The Host retains its actual flat checkpoint from the held Native instance.
The source has no positions, open orders, unresolved intents, queued
collateral or debt, and trading coverage includes its account block. After
the Native task stops, the registry atomically records the witness with the
source retirement. It verifies the final process generation used the same
journal and selected session as the witness. A legacy retirement without
that witness cannot anchor the independent observation.

`arx-runner local production-handoff-check --run-manifest <path>` uses the
protected service identity and an isolated `-I -B` interpreter. It verifies
the retired source, free account lock, original witness and complete
session history. It observes the venue with a disposable Native journal and
no signer. The fresh public and Native flat account material must agree, both
sources must reach the stopped source floor, and the original registration
must remain unchanged. The result records whether any original session is
still present in the venue index. `revocation_evidence=venue_index_only`
identifies the scope of that report. The checker leaves ownership and
handoff phase unchanged.

With `--chain-check`, the checker also reads the original wallet's full
session history at one fresh finalized HyperEVM block that covers both
venue observations. The official HyperEVM JSON-RPC is used without a
signer, with canonical block-hash selectors for contract and session reads.
The checker verifies the inspected exchange and session manager proxies,
their implementations, and the manager currently selected by the
exchange. Every examined session must return two zero ABI words for
`old_sessions_absent_from_chain` to be true. A registered but expired
session still counts as present. Endpoint errors, incompatible contract
changes or stale observations prevent the combined report.

`revocation_evidence=venue_and_finalized_chain` includes the finalized
block number, hash and timestamp. Check both absence fields independently.
This report records state at the sampled block and does not establish the
identity of a revocation transaction. Like the venue-only check, it does
not advance handoff or authorize the target.

### Durable flat confirmation

`arx-runner local production-handoff-verify-flat --run-manifest <path> --permit <path>`
first matches the original signed envelope digest recorded by the source
lease and binds it to the exact run manifest and epoch. This historical
check accepts an elapsed execution window and issues no authorization.
The protected runner wheel must match the installed runner.
The command first observes absence of every original session at a
finalized chain block. It then independently reads the Native and public
venue account. Both venue observations must cover that block and time,
agree on a flat and resolved account, and the public index must omit
every original session.
The service then holds the original account lock and revalidates the
retired registration, process generation, complete session history and
stop witness. A single transaction rechecks freshness and saves the
first qualifying witness, tied to the account, transfer and source.
The witness records the matched account material and the observation
coordinates. Fresh successful retries return the original durable
witness. The command reports the current finalized block separately
from the one already recorded for this transfer.

The recorded flat stage is historical evidence. Preparing or committing
target ownership requires another current account and session check
alongside target authority. Recording flat confirmation leaves the original
registration retired and preserves its ownership and epoch.

### Source boundary exchange

`arx-runner local production-handoff-export --run-manifest <path> --permit <path>`
reads the retired source and its first recorded flat witness in one
read-only registry transaction. The service checks the original signed
permit and its manifest, the installed runner and the registered account
lock before returning the boundary. The command does not contact the venue.

The V1 body is compact ASCII JSON with recursively sorted object keys and
no final newline. It carries the normalized Papertrade account, exact
transfer request, source process generation, stop coverage, flat witness
and a digest of the retained source evidence. The retained evidence digest
binds the original request, stop witness, signed permit digest and each
generation's session witness. The export omits session addresses, raw
permits and credentials. It contains the public account address.

Crucible's strict domain parser validates the account scope, transfer
direction, normalized identities and post-revocation coverage. It computes
the SHA-256 of the whole canonical boundary for the owner to bind to
its future preparation. The boundary is historical input. Its identity
and current safety still require authenticated owner submission, the
original host state, a fresh venue check and normal target admission.

### Verify the signed prepared target

`arx-runner local production-handoff-verify-prepared --run-manifest <path> --permit <path> --prepared-receipt <path>`
uses the production service UID and fixed runner. The administrator pins
`schema_version` (integer 1), `tenant_id`, `runner_id`, `key_id` and
`public_key_hex` in canonical JSON at
`/private/etc/custos/plan43/platform-handoff-trust.json`. Use the enrolled
platform runner UUID for this host and the platform owner's public Ed25519
projection key, as 64 lowercase hex characters. The file and its parent
directories use the existing production trust protections.

The receipt input may be a bounded regular file received from the owner.
The service verifies the exact signed document under the prepared-target
domain, the pinned signer, tenant and target runner, and the current time
within the 120-second maximum lifetime. It reconstructs the original
stored flat boundary and requires the original permit and manifest. Both
the boundary SHA-256 and the target descriptor SHA-256 must agree with
the retained transfer, source registry, source run and epoch, account and
reserved target instance.

A successful report is `handoff_prepared_receipt_verified` with
`execution_enabled=false`. The probe opens the source registry read-only.
The result is evidence at this point in time. The ownership operation still
requires a valid receipt, a fresh venue and revocation observation under
the source account lock, and the local transfer transaction.

### Commit platform ownership on the host

`arx-runner local production-handoff-commit --run-manifest <path> --permit <path> --prepared-receipt <path>`
uses the production service identity. The service must be unable to read
the operator management key. The original signed drain and permit name the
retired local source and the exact platform target. The command checks the
owner preparation against the original boundary while holding the original
account lock. It keeps that lock while measuring the engine, independently
checking finalized chain session absence, and reading the Native and public
account state. The current venue state must be flat and resolved, both read
paths must cover the finalized block, and all original sessions must be
absent at both sources. Observation coverage cannot regress behind the
stored flat boundary.

The SQLite transaction compares the held lock identity, frozen source row,
source process generation and stored boundary before changing ownership.
It verifies that both the prepared receipt and the current venue evidence
are still usable before inserting the new ownership record and again before
the transaction completes. Registry schema 6 preserves the original source
row and appends one platform ownership record in the same transaction.
The committed target's authorization epoch is the original epoch plus one.
Older runners refuse the upgraded registry. Both ordinary local and platform
claims remain fenced until explicit target admission consumes the record.

The CLI returns `handoff_control_committed`, the durable receipt and
`execution_enabled=false`. Preserve the exact original prepared receipt file.
After a lost reply, a retry with the same source inputs and receipt bytes
returns the original local record, even after the prepared receipt expires.
The operation will refuse a different receipt after the commit. The status
command reports `transferred` and the target run and epoch when the original
account lock is free. Actual target opening, runner authorization and a
new venue observation are required before execution.

For a signed Papertrade opening command, the daemon checks the retained
desired state again under the original account lock before resolving the
strategy or reading its trading credentials. This check requires the
committed tenant, Runner, reserved instance, exact specification identity,
promotion and the first running generation. The prepared receipt's old
expiry remains part of the historical commit record. Current opening
admission and fresh venue evidence are separate requirements. The check
ends when the account lock is released and does not establish a process
lease or grant permission to send orders.

The closed Papertrade process claim requires the original registered
account lock before taking platform alias locks. It transfers that held
lock to the process lease and checks the retained host commit during
platform ownership checks. A failed claim releases the lock, and a
cancelled claim waits for cleanup. The host retains the lock after a
failed disposal and releases it once disposal succeeds and the platform
lease retires. The binding to the actual Native client configuration and
fresh account observation remain prerequisites for a Papertrade start.

For the Papertrade opening preparation, the host builds the fixed Native
client with the target session from the scoped vault and a private
journal in the registered platform authority directory. The original
account lock is held throughout. The registry reserves one path per
target UUID and binds it to the runner store, durable signed command
and session address. Before starting Native, the host retains the journal
UUID, file identity and minimum revision through the closed process lease.
The sole execution client's journal probe must match the expected chain,
Exchange, wallet, account ID and journal path.

A later process opens the same journal in registered recovery mode. A
missing or replaced file, foreign scope or session, or regressing Native
revision refuses recovery. The host can retry initial creation after a
reservation only while no journal file or registered identity exists.
An unbound file leaves the target closed. On stop, the leased host saves
the last Native revision before disposing the node and releasing the locks.
A failed checkpoint or disposal retains ownership for cleanup.

Opening a version 1 platform registry upgrades its SQLite schema in one
transaction. The host marker and existing claims remain valid. Stop
processes using the old schema before the coordinated upgrade.

The signed desired state supplies integer Unix seconds in
`nautilus_config.venue.execution_window`, with exactly
`risk_increase_until` and `exit_until`. The host shortens the first
deadline when necessary to reserve the Native signing lifetime and the
signed shutdown confirmation time. An absent, invalid or elapsed window
refuses preparation with `papertrade_execution_window_invalid`.
Before starting the node, the current finalized
block must prove the original sessions are absent and the target session
expires strictly after the signed exit deadline.

Before creating an execution journal, the host verifies the activated
strategy against the signed desired deployment under the original account
lock. The connector, native instrument IDs and leverage must match exactly,
and the constructed strategy must use HEDGING to preserve venue position IDs.
The platform loader applies the same Papertrade toolkit position-routing
configuration as the independent host before constructing the strategy.

The host runs that same signer-bearing node for an opening observation.
The native risk blocker requires account evidence and starts with zero
validity. The node only hosts account and market clients during this phase.
With the original lock held, the Native journal must name the exact
signer and agree with the public index and finalized block on its
registration expiry. Both venue views must
still be fresh and flat, with no pending operations and with coverage
beyond the original stop. A replaced block at the same finalized height,
regressing coverage or a reappearing old session refuses the observation.
The host joins the Native run before disposal and lock release, including
after cancellation or a stop request. The platform opening gate remains
closed throughout preparation and observation. The local operator's
read-only commands use a separate signerless Native configuration.

The `native-papertrade-darwin8-v1` build also injects a fresh
`PapertradeExecutionHold` into each platform opening client. A missing
Native hold refuses construction. No opening observation releases the hold.
The native hold blocks new signed execution intents and retained submissions,
including closes and cancellations, independently of risk increase checks.

When that build keeps a node alive for another opening observation, the
host refreshes the finalized chain and venue evidence under the original
lease. Later observations cannot regress from the prior accepted boundary.
If a continuing observation fails, the host stops and joins that Native
task before it can dispose the node or release the account.

The measured .8 platform host uses the durable signed specification and
installs the RunnerFact bridge and opening order gate before it mounts the
activated strategy. Startup registers the same Native task, hold and lease
as the active runtime. Engine readiness requires strategy warmup and the
normal connectivity, reconciliation and portfolio checks. The opening
order gate and Native hold remain closed while account-level release is
pending. A stop in this phase joins the existing task without dispatching
venue mutations, then checkpoints and disposes it before returning the lease.
Disposal failure keeps the account locked for a later cleanup attempt.

The platform Host verifies the resolved vault credential against the
signed scope and exact Papertrade wallet under that lock. It derives the
public session address and rejects reuse from any source process
generation. After the node stops, the host rechecks the effective
execution window and observation freshness. Trading requires a signed
opening release and the active strategy and execution gates.

### Sign the committed host receipt with the enrolled Runner

`arx-runner local production-handoff-export-commit --run-manifest <path> --permit <path>`
uses the unprivileged production service and original operator-signed local
permit. It opens the original registry read-only and verifies that the
committed receipt still names the same retired source. The platform trust
file pins the tenant and target Runner. The administrator installs the
enrolled Runner's encrypted machine credential document at
`.handoff-runner.enc` in the configured production vault. It uses the
existing SOPS age format and must be encrypted to the service's age
recipient; the machine token and signing key never leave the host.

The host signs the canonical document `alephain.custos.runtime-handoff-commit.v1`.
It contains `tenant_id`, `runner_id`, `credential_id`, `credential_version`,
`machine_key_id`, `issued_at_unix`, `receipt` and `receipt_sha256`. The receipt
and digest are those of the validated SQLite commit. The signature is Ed25519
over the ASCII domain `CUSTOS-RUNTIME-HANDOFF-COMMIT-V1` followed by a zero
byte, the unsigned 64-bit big-endian document byte count and the exact
document bytes. The V1 envelope identifies the signature profile
`custos-runtime-handoff-commit-v1-exact-bytes` and carries the document bytes
and signature as unpadded base64url plus the document SHA-256.

The signing time must be at or after local commit and within the machine
credential's local validity. Re-export may sign the same durable receipt
with the current local credential after recovery or rotation. The owner
must validate the current enrolled verification key and credential state
and bind consumption to the durable receipt digest. Host export grants
no execution authority.

### Export signed opening observation

`arx-runner local production-handoff-export-opening --run-manifest <path> --permit <path>`
uses the same protected service, platform trust file, original permit and
enrolled Runner machine credential. It works while the platform is holding
the startup command. The service acquires the original registered account
lock, verifies the committed host receipt and fixed Native installation,
and rechecks old sessions at a finalized block. It then runs the read-only
account observation, checks the Native and public views, and verifies the
original commit and lock again before signing. The command writes the exact
envelope bytes to stdout on success.

The canonical document type is
`alephain.custos.runtime-handoff-opening-observation.v1`. The envelope
uses `custos-runtime-handoff-opening-observation-v1-exact-bytes` and the
same unpadded base64url encoding and document SHA-256 as the commit
envelope. Ed25519 signs the ASCII domain
`CUSTOS-RUNTIME-HANDOFF-OPENING-OBSERVATION-V1`, a zero byte, the unsigned
64-bit big-endian document byte count and the exact document bytes.

The document carries `tenant_id`, `runner_id`, `credential_id`,
`credential_version`, `machine_key_id`, `issued_at_unix`,
`expires_at_unix`, `transfer_id`, `target_deployment_instance_id`,
`target_authorization_epoch`, `target_generation` set to 1,
`account_scope`, `deployment_spec_id`, `deployment_spec_sha256`,
`receipt_sha256`, the combined `flat` witness and `settlement_cash`.
Settlement cash retains the exact USDC amount agreed by the held Native
snapshot, the public balance and the public available balance. The amount
uses canonical decimal text derived from the 18-decimal venue units. The
document binds the Native journal ID, checkpoint revision and snapshot
digest. PAPER balance, stake, pending base and reward debt retain their
original integer units in the separate `paper` object. They are outside
the USDC amount. The proof requires the checked account to be flat and
resolved. Expiry is exclusive.
It is bounded by the earliest witness timestamp plus the original
run's freshness window, capped at 15 seconds, and by the local machine
credential deadline. The owner must independently validate the current
credential, the exact accepted commit and the target's current eligibility.
This export leaves the startup command held and grants no order authority.
The synthetic wire vector is `tests/fixtures/runtime_handoff_opening_observation_v1.json`.

### Retain MODE's acknowledgement confirmation

On the existing opening-release subject, Custos verifies
RunnerOpeningReleaseConfirmed.v1 against its exact signed startup and local
ACK. The retained receipt records the original process owner and epoch, and
its expiry must match the signed Papertrade execution window. Identical
replay preserves the original owner.

The daemon's observation loop applies the retained confirmation to the
original held node when it obtains a complete, current cash observation.
While the Native hold remains closed, the node reports `awaiting_release`
even after the local ACK has granted durable permission. The Host verifies
the retained signature again and requires cash observed after confirmation
with the same amount and journal as the original ACK. The Host serializes
the one-shot release with the current signed desired command and original
process lease. A newer STOP retires the previous opening authority.

The released node uses ordinary risk observations and retires its flat-only
opening read. A replacement process requires its own recovery proof.

A Papertrade risk increase rechecks the original Native account, its cache
checkpoint, and the signed risk ledger covering its current positions. The
runner first commits the order reservation. Its owner loop then checks the
current opening authorization, policy, reservation and account again before
binding Native submission to that account digest. The deadline is bounded by
the source observation, the effective risk policy and the signed execution
window. A changed digest or expired deadline denies the Native send.
Account data that is stale, unreconciled or inconsistent with the risk
ledger cannot authorize an increase. Signed STOP and reduction keep their
existing exit checks.

### Local operator ingress

`arx-runner local authorize-handoff` signs a local-to-platform drain request
under the same protected operator identity used for permit issuance. It uses
the protected interpreter with `-I -B`, the original run manifest, source
authorization epoch, transfer UUID, proposed target run UUID and exact target
descriptor digest. The command emits one canonical envelope under a distinct
Ed25519 signing domain. Only the configured operator UID can read the key.

Install the signed bytes under the administrator-owned path
`/private/etc/custos/plan43/handoff-drain.json`. The running production Host
verifies the envelope and matches it against the held registry, account,
source run and authorization epoch. A rejected envelope leaves the original
run unchanged. An accepted request freezes the actual Native blocker and
enters the durable drain under the original lease. The confirmed local
`handoff_draining` status follows the committed record. The durable record
remains effective even if the inbox file is removed.

### Platform flat-stop evidence for a return transfer

When a signed Papertrade STOP drains the original platform deployment, the
Host captures a fresh, flat Native account snapshot and its journal coverage
under the original account lock. The process registry writes the witness in
the same transaction that retires the process claim. The Host releases the
account lock after that transaction commits. The witness records the retired
process owner and epoch, the original handoff commit digest, the exact STOP
fingerprint and generation, and the observed session and journal checkpoint.

The registry exposes the immutable historical witness. For a return
inspection, the account guard also checks that the exact STOP remains the
current, applied command, that the runner has recorded its terminal outcome,
and that the process, alias locks, and journal still name the retired source.
The return transfer also requires current venue flatness, confirmed
revocation of the old platform session, and a new ownership commit binding an
approved local run. The ownership commit must recheck the source and venue
evidence under its transfer fences.

The return venue observation keeps the account guard open while it confirms
the retired session is absent at a canonical finalized block at or after
retirement. It then reads the account through a signer-free Native node and
the public index. Both observations must cover that block and agree on a
flat account with no unresolved operations. The guard rechecks the retired
source and the freshness of all three observations before returning the evidence.

### Verify the platform return authorization and the local permit

The enrolled Runner can attest to the independently checked return source
using `alephain.custos.runtime-handoff-return-source.v1`. The signed envelope
uses `custos-runtime-handoff-return-source-v1-exact-bytes` and the
`CUSTOS-RUNTIME-HANDOFF-RETURN-SOURCE-V1\0` Ed25519 domain, followed by the
eight-byte big-endian document length and the canonical document bytes.
It binds the original transfer, registry, platform authorization epoch, and
exact STOP witness to the fresh venue evidence. Its validity ends at the
earliest evidence timestamp plus at most 15 seconds, or at the Runner
credential expiry if earlier. The platform owner authenticates the proof
against the retained ownership commit and the active machine credential.
Authorization issuance also depends on the current STOP recorded by MODE.

The platform owner signs a canonical document with schema
`alephain.crucible.runtime-handoff-return.v1`. The envelope uses
`crucible-runtime-handoff-return-v1-exact-bytes`, the trusted platform key ID,
and canonical unpadded base64url. The Ed25519 message is
`CRUCIBLE-RUNTIME-HANDOFF-RETURN-V1\0`, the length of the document in eight
big-endian bytes, and the exact document bytes.

The document names a new transfer ID, the tenant and runner, the protected
control registry and account scope, and a validity interval of at most 120
seconds. The source binds the deployment instance and its authorization epoch
to the original ownership commit and retired STOP witness by SHA-256. The
target binds the new local run, manifest and full signed operator permit. The
new authorization epoch must follow the platform epoch immediately.

The account guard verifies both authorities before independent venue
observation and verifies both again before returning the prepared evidence.
The ownership transaction must recheck that evidence under the same account fence.

### Commit the local return on the host

`arx-runner local production-handoff-export-return-source` takes a protected
`--run-manifest` and the retired `--deployment-instance-id`. It reads the
configured platform authority and the registered Runner outbox, verifies the
current applied STOP and original deployment, then emits the signed source
envelope on stdout. The platform registry and Runner outbox are opened in
read-only mode. Their schemas must already support the retained STOP proof.

`arx-runner local production-handoff-return-commit` takes the protected
`--run-manifest`, protected `--permit`, and signed `--return-authorization`.
It resolves the STOP through the same registered outbox and uses the protected
platform trust and operator public key. An exact retry can read the committed
receipt after the old Runner outbox has been retired. The command reports the
new local ownership epoch and receipt digest.

The host transaction archives the outbound registration, drain, stop, flat
witness and ownership receipt before replacing the active account row. The
same transaction writes the return receipt and sets the exact local run and
permit at the next epoch to `return_pending`. The active outbound record is
cleared in that transaction, fencing the original platform lease. Matching
retries read the retained receipt and preserve that epoch.

The first local claim uses the locally signed target permit and a fresh pair
of stores. Archived local store identities and the retired platform journal
identity are excluded from this claim. Production startup rechecks the old
platform session's absence on chain and in the public index. It also verifies
that the new session covers the local exit window and that the held Native
node reconciles the account before admitting strategy orders.

An opening already admitted by the local Host keeps its existing
account-bound risk observation for at most one second during the Native
dispatch acknowledgement. The budget stays pending and refuses new risk
admissions. A changed account, a changed mark or watermark for an existing
position, another pending order, a venue operation, or expiry closes the
bound. The Native client still checks its account snapshot and deadline
immediately before sending.

## Failure, retry and cancellation

Every operation is bound to transfer UUID and exact payload digest. Same UUID/content retries are idempotent; same UUID/different content is a conflict. Database commit precedes externally visible transfer success. An acknowledgement cannot claim that the target is trading.

A crash before ownership commit does not release draining restrictions. A crash after commit does not restore old authority. A replacement reads durable phase, authorization_epoch, process_generation and the registered store identities before any activation. Crash recovery increments only process_generation, retaining the immutable transfer UUID, payload and source authorization_epoch; resumed operations bind to the new process fence without rewriting the original transfer evidence. A missing or substituted state/journal store blocks resumption. Pending or late old callbacks are rejected at the actual order boundary, not only by UI state.

Cancellation before ownership commit is an explicit operator action. It requires a fresh flat/account check, proof the target never obtained executable authority and a new valid source permit when the old credential has been revoked. Cancellation does not reuse a revoked key or auto-clear unrelated risk latches. After ownership commit, reversing direction is a new full transfer.

Flat evidence is invalidated by new activity, missing coverage or time bounds exceeding policy. Recheck immediately before commit and again before target activation. Credential fencing plus the dedicated-account assumption closes the interval between these checks; a process lock alone cannot close it.

If platform preparation expires or fails, remain blocked/flat rather than silently return control. Existing local emergency de-risking does not confer deployment/configuration authority.

## History and economic boundary

Keep the source run and its local event/journal history read-only. Create a real target instance with explicit opening boundary and account valuation. Do not replay local trades as newly emitted platform fills or import local PnL into platform capital, NAV, settlement or promotion eligibility. Local audit export identifies its origin and evidence level.

## Required acceptance matrix

Cover local/platform direction changes; nonflat accounts; zero positions with a queued open; complete and incomplete history; key revocation pending or failed; old callback after commit; concurrent target/source activation; conflicting retries; stale flat evidence; crash at every persistent boundary; expired target approval; forged deployment identity; account identity aliases; missing or substituted registered journal; process-generation changes during retry; read-only observation after revocation; read-only attachment; and transfer cancellation after old-key revocation. Real platform round trips are separately accepted only after platform dependencies exist.
