---
title: "Safety during disconnects"
sidebar_position: 4
---

Local safety evaluation runs independently of message delivery. Losing upstream connectivity does not by itself request a position close. The two delivery lanes enforce different policy scopes.

| Lane | Limit source | Scope | Reporting |
|---|---|---|---|
| Signed | Verified, versioned runner safety policy | Tenant + logical mode + runner | Durable signed facts |
| Offline | Strict local defaults, optionally overridden by validated spec risk limits | Per deployment | Best-effort unsigned status |

## Signed policy

The signed deployment's own `risk_config` cannot override the runner aggregate cap. Policy acceptance verifies signature, exact bytes/subject, digest, scope, validity and revision fencing. Verified material and reservations are retained in the runner database.

Each successor revision advances by one and binds the preceding id/revision/digest. Missing, conflicting, revoked or expired policy fails closed. Sandbox/testnet can use an explicit strict local fallback; live has no fallback. Live additionally requires verified runtime approval independently of policy availability.

Risk-reducing orders remain distinct from new exposure. Check containment outcomes; requesting a close is not proof that the venue filled it.

### When a fill goes over a cap {#fill-over-a-cap}

An order is checked against the caps at the price it is sent with. Slippage can take the fill over. That fill has happened and is recorded as it is; what stops is new exposure, for every deployment of the runner in that trading mode. Closing, reducing and cancelling go on. This hold closes nothing. The breaker is separate: when a deployment's own positions, at the current price, are worth more than the total cap, it still closes them and freezes that deployment until an operator runs `arx-runner breaker clear`.

| What went over | New exposure is allowed again when |
|---|---|
| The per-order cap | What is still open of that order is within the cap: the position was closed, or reduced far enough |
| The total cap | Open positions and waiting orders together are within the cap |

Both are measured at entry cost, not at the current price, and a policy with a higher cap counts too. When both caps were passed, both have to be met. A restart changes nothing: the hold is kept in the runner database and ends on the same terms.

Every running deployment of that mode signs a runtime log fact at the start and at the end, with the component `custos.new_exposure`. `new_exposure_held` names the reason (`order_fill_over_cap` or `notional_exceeded`), the amount and the cap; `new_exposure_resumed` carries the same `hold_id` and how many seconds it lasted. The runner looks at every valuation interval, so a report can be that late.

The runner measures by the fills it has recorded. A position that was closed at the venue by hand, without a fill reaching the runner, still counts.

Leave room for slippage: an order sized exactly at the per-order cap goes over it as soon as it fills at a worse price.

## Offline guard

`risk_config` accepts `max_total_notional` and `max_drawdown_pct` as positive decimal strings or integers. Unknown keys and invalid values are rejected. Limits are per deployment and are not a signed runner-wide budget.

The guard evaluates on its own clock. It waits for engine readiness, with a bounded startup timeout, then treats unreliable valuation as a failure. A trip latches: the guard attempts flattening, stops the deployment and refuses further generations while latched. It continues trying to stop an attached engine rather than leaving the strategy running.

The latch is process-local. Restarting can clear it and retained desired state can redeploy, so inspect positions, outstanding orders and the original failure before restarting. A restart is a recovery action, not proof that risk has disappeared.

## Reporting and recovery

Signed facts survive temporary delivery failure in the durable outbox, subject to available storage. Offline status publication is best effort and is not an audit substitute. Preserve local state and logs during outages. See [emergency recovery](/operator-guide/emergency-playbook).
