"""What a receipt claims, and what it leaves to a later gate.

This is the only list. The harness runs it and the receipt needs every line of it
passed, so a scenario that fails cannot be left out, renamed or skipped quietly.
It has no imports, because the signing job reads it without the harness's tools.
"""

from __future__ import annotations

# Scenario id -> the sentence the receipt states once that scenario passed.
SCENARIOS: dict[str, str] = {
    "image-user-and-volume": (
        "runs as uid 1000 on a read-only root filesystem and writes only its state volume"
    ),
    "state-files-private": (
        "keeps the machine key, transport key and venue credential encrypted, owner-only"
    ),
    "command-applied-once": (
        "applies a signed command once and answers an exact repeat without applying it again"
    ),
    "command-conflict": (
        "refuses other bytes for a generation it holds and stops that deployment instance"
    ),
    "command-superseded": (
        "applies the next generation and refuses the earlier one when it arrives late"
    ),
    "refuses-issuer": "refuses a command signed by a key it does not trust",
    "refuses-changed-byte": "refuses a command whose signed bytes were changed",
    "refuses-mode": "refuses a command whose deployment names another trading mode",
    "refuses-generation": "refuses a command whose event and payload generations differ",
    "refuses-digest": "refuses a command whose artifact digest does not match its snapshot",
    "refuses-other-runner": "refuses a command addressed to another Runner",
    "policy-required": "does not start without a current runner safety policy",
    "policy-other-runner": "does not start on another Runner's safety policy",
    "policy-expired": "starts no strategy while its runner safety policy is expired",
    "policy-renewed": "takes the next policy revision and does not return to the earlier one",
    "recovers-applied": "runs the applied command again after the process is killed",
    "recovers-desired": "applies a command it had accepted but not applied when it was killed",
    "restart-budget": "stops restarting an instance and quarantines it once its budget is spent",
    "machine-key-rotation": "works with a rotated machine key, and the old key is refused",
    "transport-key-rotation": "works with a rotated NATS key, and the old key is refused",
    "vault-key-rotation": "opens its vault with the new age key only after rotation",
    "runner-isolation-subjects": "cannot publish or subscribe on another Runner's subjects",
    "runner-isolation-volume": "cannot open another Runner's state with its own keys",
    "live-admission-inputs": (
        "keeps live closed without a complete, verified runtime admission and runs the rest"
    ),
    "live-needs-admission": "starts no live strategy without a runtime admission",
}

# Stated in the receipt so that its reader sees what this evidence does not cover.
DEFERRED: tuple[str, ...] = (
    "order-level enforcement of the aggregate cap: an engine that places orders needs venue data",
    "the local risk breaker freezing a running strategy: same reason",
    "local safety going on without the control plane while orders are open: same reason",
    "real block storage, snapshots and restore",
    "host reboot and the service manager",
    "the production vault and key ceremony",
    "host firewall rules",
)
