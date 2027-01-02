# Managed live account verification

The signed runner daemon starts this worker only when live mode is already
enabled and an operator-independent verification directory is configured.
The account verification worker is read-only at the exchange. A separate
order probe supervisor is disabled by default. Enabling account verification
alone never authorizes a new order.

## Deployment inputs

Provision a private absolute directory owned by the runner with mode 0700 in
`CUSTOS_ACCOUNT_VERIFICATION_DIR`. It holds the durable SQLite handoff and
pending publication. Use a separate directory for each runner and scope.
Keep this state out of the source tree and browser. Restrict access to the
service. Configure the independently trusted approval key id and standard
base64 public key in `CUSTOS_PROBE_CONTROL_KEY_ID` and
`CUSTOS_PROBE_CONTROL_PUBLIC_KEY`. Never infer that key from an approval.
Set `CUSTOS_ACCOUNT_SCOPE_ID`, `CUSTOS_ACCOUNT_ENGINE_BINDING_ID` and
`CUSTOS_ACCOUNT_SYMBOL` from the enrolled account, registered engine binding
and intended USDT perpetual. Machine and venue credentials remain in the
existing vaults.

## Key continuity on the managed runner

The first successful read-only preflight binds the account scope to the
Binance credential in the private SQLite journal. This precedes check-in.
The local binding covers the tenant, runner, scope, scope digest and key
material. Re-encrypting the same key is supported. Probe execution, recovery,
renewal and platform live command resolution compare the actual decrypted
credential to the binding before venue access. The fingerprint stays local.
A mismatched key fails closed. A missing binding with prior activity requires
investigation. Never clear the journal to replace a key.

For this candidate use a dedicated scope and private directory per key.
Rotation requires a new scope and a fresh preflight and probe after resolving
outstanding orders, the first-live freeze and any seal. Keep the original
journal for reconciliation. Do not enable this candidate on an existing
installation until outstanding attempts and pre-binding state have been
accounted for. This check covers the configured platform runner only. It
does not govern external vault administration or standalone execution.

## Controlled probe supervisor

The deployment setting `CUSTOS_ORDER_PROBE_ENABLED` accepts only `0` (default)
or `1`. Keep it off for deployments without separate authorization for real
orders. It is a service setting. No operator uploads or edits evidence.
The enabled lane requires live mode, Nautilus reconciliation, a registered
platform process authority, the private account verification directory, an
admitted runtime and an effective signed USDT runner policy. Machine and
venue permissions are checked separately. No deployment is enabled by this
document or by passing the isolated checks.

A fresh probe requires a short-lived host preflight, independent approval,
the requester's confirmation, an exact machine assignment and a verified
control signature. The worker checks for a current probe or open attempt
before using the venue vault for a new preflight. The Binance USDT perpetual
adapter uses the signed REST client with a 5000 ms receive window. It uses a
post-only limit, a venue price protection margin of one tick and the approved
price and notional restrictions. It attempts cancellation immediately on
observing its own resting order. An uncertain send is recovered by lookup,
never by re-sending the order.

The platform registry upgrades to schema 5 and retains probe holds by
credential scope and Binance UID. The runner book adds
`runner_probe_reservation`. Active reservations count toward the aggregate
limit across policy renewals. Preserve the verification directory, registry,
machine binding and runner book across restarts. A replaced journal cannot
take over a pending attempt. An older binary may reject this registry schema.
Do not discard these stores to clear a hold.

## Automatic protection

While the last confirmed probe is still eligible, the verification worker
rereads the account hourly, as well as before publication and renewal. A
confirmed key restriction violation, account UID mismatch, or change in
position mode, margin mode or leverage blocks renewal. The worker persists
a machine report in the private SQLite directory before sending it. A retry
keeps the original observation time and uses a fresh machine request. It
never includes venue response text, secrets or operator attachments.

Transport failures, rate limits and clock errors prevent a new publication
and retry on the next tick. They do not report a confirmed violation. When
CONTROL acknowledges a seal, a restart or a healthy reading cannot restore
the previous probe. Recovery needs independent disposal review in CONTROL
and a new approved probe. This does not stop a running strategy.

## Automatic handoff and renewal

The local coordinator in `custos.core.order_probe_execution` uses the same
private state directory as the account worker. Before contacting the control
service it records the independently bound approval, execution ID and exact
start body. A retry after a lost start reply repeats that body. It checks the
machine, start confirmation, deadline, account history, permissions, prices and
quantity before committing the attempt. A committed attempt is looked up
by its original client order ID and canceled using the verified exchange order ID. It can never be sent again by
this journal, including after a crash before transmission.

`reconcile` requests cancellation as soon as it sees the resting order. It
checks the final order, trades and exposure separately. A missing answer,
a late observation, a partial fill or a different account keeps the hold.
Retry reconciliation for an unresolved cancellation. A later cancellation
does not turn an earlier uncertain outcome into success.

`deliver` retries the stored notices and signed bytes. It requires the control
case to close successfully for the same approval, execution, instrument,
account and signed terminal result before calling
`AccountVerifier.record_completed_probe`. The account worker independently
verifies both signatures and repeats its account checks. The operator never
handles a signed file. Without a successful handoff the worker waits without
opening the venue vault.

The supervisor polls for new work every 30 seconds. An unresolved cancellation
is retried with 1, 2, 4 and then 8 seconds between completed checks. An
acknowledged stop is retained, so an identical stop needs no additional
delivery. A later fill produces separate evidence. A cancellation that is
confirmed after an earlier refusal never changes that refusal to a pass.

On startup the daemon attempts local cancellation before remote admission,
provided local machine identity, vault access and the registered state are
intact. With new dispatch disabled, previously attempted orders still have
a recovery path. The supervisor drains in-flight work on shutdown and makes
a final recovery-only pass when needed. If it cannot observe a terminal
order it retains ownership and capacity. An exception, a missing reply
or an exit never means the venue canceled the order.

Investigate `order_probe_attention_required` and
`order_probe_cancellation_pending` promptly. Local alarms use the existing
admission log channel, which can attach signed records to running deployments.
External alert delivery and human review remain separate acceptance items.
In particular, no running deployment means there may be no signed log stream.
A successful closure releases the matching hold only after the account
handoff. A disputed case needs the separate negative closure path below.
Never use test keys or simulated orders for production admission.

## Expiry and independent review

The supervisor asks for work using the registered machine and configured
scope. No venue key is decrypted just to ask whether an investigation exists.
After the safety margin it checks the physical account, orders since approval,
fills, remaining orders and position. A failed query is signed as a failure.
A lost reply is retried with the original signed bytes. An outstanding
cancellation has its own retry schedule so an investigation cannot stall it.

When the control service reports a negative closure the worker verifies
the separate control signature, approval, execution, physical account,
scope, reviewer and hash of the locally archived observation. It checks the
venue again before releasing the original reservation. A new position,
an unavailable journal or an inconsistent identity leaves the hold in place.
The negative closure is archived separately. It never populates the account
verification record. An interrupted or failed later attempt also prevents
renewal from an older approval.

## Account publication

Every minute the worker checks whether publication is due. Before a new
publication it checks the active non-paper machine identity, vault binding,
venue key permissions, UID, clock, position mode, margin, leverage, symbol
status, minimum notional and wallet. A signed V1 availability document is
valid for at most 24 hours and cannot outlive the seven-day probe evidence
or machine credential. Renewal starts in the last hour and repeats only
read-only checks. A lost reply is retried with the same document and a new
authenticated machine request id. The published response must identify the
exact pending document. No raw venue response or credential is published.

After an unbound runner receives a new capability, the worker checks the
account again even if the previous verification has time left. For a new
version of the same runner, signing key and engine binding, the worker
verifies the earlier document as history only. It never republishes that
document under the new version. The new verification requires a fresh
account read and cannot extend the original probe or machine deadline.
A renewal does not change a previously approved profile.

If the local clock lags behind the new key's activation time, the worker
continues to check for account violations and waits until a later pass to
sign. A pending verification issued before that key became active cannot be
accepted even after the clock catches up. The worker verifies the saved
signature, rereads the account and replaces that document. A lost response
for a valid publication still retries the original document.

A failed read prevents issuance. It does not revoke a prior publication or
stop a running position. Runtime enforcement and emergency revocation remain
independent responsibilities. The optional `account_verification` field in
`arx-runner health --json` summarizes only the background worker. The first
failed pass reports `retrying`. Consecutive failures or 180 seconds without
a completed pass report `unavailable`. Investigate persistent failures.
A successful check or a still-current publication reports `current`.
Waiting for an eligible probe reports `awaiting_probe`. Normal expiry of a
verified probe reports `probe_expired` without triggering a new order or a
transport warning. No status changes readiness or grants authority to trade.
An omitted field does not confirm recovery.

## First installation on a dedicated production host

Before enrollment the host administrator initializes one host-wide registry.
The offline `arx-runner platform-storage initialize` command requires an empty
private mount at `/var/lib/custos/platform`. It emits the public TOML binding
for the administrator to install at `/etc/custos/platform-authority.toml`.
The service never creates or repairs this binding. All nodes on the same
machine must use the same registry. Never create a fresh registry to clear
an existing hold.

After the first transport-only run, stop the node. The administrator runs
`arx-runner platform-storage register` with the same mounts as the node.
It opens the existing command store read-only, registers its file identity
and prepares the private directory `/home/custos/.arx/state/account-verification`.
Use this directory for `CUSTOS_ACCOUNT_VERIFICATION_DIR` on the managed
production node. Use `arx-runner platform-storage check` to verify the binding.
A copied database, missing directory or changed host identity requires
investigation. Retain the original registry, account journal and command store.

An approved first deployment waits for the node's signature before freezing
the deployment. The unbound signed session retrieves the reviewed scope,
checks its account and engine, and persists its draft before transmission.
It retries lost responses with the same publication identity. After confirmation
it shuts down the unbound session and checks admission again before loading
the bound scope. An explicit stop takes precedence over that reload.
