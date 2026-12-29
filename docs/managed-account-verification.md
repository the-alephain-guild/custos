# Managed live account verification

The signed runner daemon starts this worker only when live mode is already
enabled and an operator-independent verification directory is configured.
The worker has no order submission, cancellation or withdrawal call. Enabling
it does not enable live mode, enroll a runner or grant an account permission.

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

## Automatic handoff and renewal

The local coordinator in `custos.core.order_probe_execution` uses the same
private state directory as the account worker. Before contacting the control
service it records the independently bound approval, execution ID and exact
start body. A retry after a lost start reply repeats that body. It checks the
machine, start confirmation, deadline, account history, permissions, prices and
quantity before committing the attempt. A committed attempt can be looked up
and canceled by its original client order ID. It can never be sent again by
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

The coordinator currently has only in-memory venue and control implementations
in tests. Its interfaces require independently authenticated replies and a
trusted runner signer. There is no order command or automatic dispatch from
the daemon. The production adapters, durable cross-host execution claim,
scheduled recovery and review procedure are outstanding. Never use the public
test keys, simulated orders or fixtures as production evidence.

Every minute the worker checks whether publication is due. Before a new
publication it checks the active non-paper machine identity, vault binding,
venue key permissions, UID, clock, position mode, margin, leverage, symbol
status, minimum notional and wallet. A signed V1 availability document is
valid for at most 24 hours and cannot outlive the seven-day probe evidence
or machine credential. Renewal starts in the last hour and repeats only
read-only checks. A lost reply is retried with the same document and a new
authenticated machine request id. The published response must identify the
exact pending document. No raw venue response or credential is published.

A failed read prevents issuance. It does not revoke a prior publication or
stop a running position. Runtime enforcement and emergency revocation remain
independent responsibilities. Monitoring must investigate persistent
`account_verification_unavailable` events. This local implementation does
not establish production connectivity or authority to trade.
