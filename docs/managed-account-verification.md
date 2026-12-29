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

After the controlled probe executor has confirmed a terminal outcome, its
local integration calls `AccountVerifier.record_completed_probe` with the
independent confirmation and both signed envelopes. The worker verifies the
signatures, exact order and account identity, time window, cancellation,
zero fills and zero exposure before accepting a probe. The executor must
supply the confirmation from its trusted operation context. A simulated
outcome cannot satisfy this input. The production executor is still pending.
Without a successful handoff the worker waits without opening the venue vault.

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
