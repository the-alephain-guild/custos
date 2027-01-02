"""The file that carries the risk state over a restart: its format.

The peak of the account, the day's loss, the losing streak, a pause and the stop after the
maximum drawdown are what the entry limits go by. Kept in memory only, a restart would lift
every one of them. So they are kept in ``risk-state.json``, in the directory whoever runs
the strategy declares with ``declare_checkpoint_directory``, beside the checkpoint of the
slot stops, and written, read and locked by the same rules (``protective_checkpoint``).

The file is one JSON object: the format version, a digest of the rest, how the account is
measured (the capital mode and the quote currency), the state as ``RiskController`` exports
it, and every reset of the peak: when, by whom, why, and what it changed. A file that is not
exactly that is refused as a whole: it is not a state to go on from.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass

FORMAT_VERSION = 1
RISK_STATE_NAME = "risk-state.json"
RISK_STATE_LOCK_NAME = "risk-state.lock"


class RiskStateUnreadable(ValueError):
    """The file exists and holds no risk state this strategy can go on from."""


@dataclass(frozen=True)
class PeakReset:
    """One reset of the peak, as it is kept in the file."""

    at: str
    operator: str
    reason: str
    stopped_for: str
    peak_before: str
    equity: str


@dataclass(frozen=True)
class RiskStateRecord:
    """What the file holds."""

    capital_mode: str
    currency: str
    state: Mapping[str, str]
    resets: tuple[PeakReset, ...] = ()


def _digest(body: object) -> str:
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def encode_risk_state(record: RiskStateRecord) -> bytes:
    body = asdict(record) | {"state": dict(record.state)}
    # Through JSON once, so that the digest is over what a reader will have.
    body = json.loads(json.dumps(body))
    document = {"format": FORMAT_VERSION, "digest": _digest(body), "body": body}
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("ascii")


def decode_risk_state(data: bytes) -> RiskStateRecord:
    """Read what ``encode_risk_state`` wrote. Raises ``RiskStateUnreadable`` for anything
    else; the digest vouches for every value in it."""
    try:
        document = json.loads(data)
        version, digest, body = document["format"], document["digest"], document["body"]
    except (ValueError, KeyError, TypeError) as error:
        raise RiskStateUnreadable(f"not a risk state file ({type(error).__name__})") from None
    if version != FORMAT_VERSION:
        raise RiskStateUnreadable(f"format version {version!r}, not {FORMAT_VERSION}")
    if digest != _digest(body):
        raise RiskStateUnreadable("the digest does not match what the file holds")
    try:
        return RiskStateRecord(
            capital_mode=body["capital_mode"],
            currency=body["currency"],
            state=body["state"],
            resets=tuple(PeakReset(**reset) for reset in body["resets"]),
        )
    except (KeyError, TypeError) as error:
        raise RiskStateUnreadable(f"a field is missing or unknown ({error})") from None
