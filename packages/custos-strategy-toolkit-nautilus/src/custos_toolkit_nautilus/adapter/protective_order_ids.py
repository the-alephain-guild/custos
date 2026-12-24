"""Client order ids that say which slot of which position a slot order belongs to.

A venue hands an order's client order id back unchanged, and a cache rebuilt from
the venue after a restart keeps it, while the tags an order was sent with are gone.
So the id is where a slot order records whose it is:

    PS <owner:4> <cycle:8> <sequence:7> <slot:1-8>

- ``owner`` is a short digest of the strategy id, so another strategy's slot orders
  on the same instrument are not taken for this one's.
- ``cycle`` numbers the position the order protects: it is set when a flat position
  takes its first slot order, from the time in milliseconds, and always grows, so
  an order left over from an earlier position is told apart from the current ones.
- ``sequence`` orders the orders of one cycle: the milliseconds since the cycle
  began, or one more than the last when that is higher. So the newest of two stops
  of one slot is known, and an order after a restart never takes the id of one
  sent before it, open or finished.
- ``slot`` is the slot's name, last because it is the only field whose length varies.

Every field but the marker is lowercase base 36. The whole id is ASCII letters and
digits, at most 29 characters: within what every connector the strategy mode trades
on accepts (the strictest takes letters and digits only, fewer than 33). A sequence
covers about two and a half years of one position.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from custos_toolkit_nautilus.adapter.protective_slots import POSITION_SLOT, validate_slot_name

_MARKER = "PS"
_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_OWNER_LENGTH = 4
_CYCLE_LENGTH = 8
_SEQUENCE_LENGTH = 7
# The first cycle and sequence an id cannot carry.
CYCLE_LIMIT = 36**_CYCLE_LENGTH
SEQUENCE_LIMIT = 36**_SEQUENCE_LENGTH
_OWNER_AT = len(_MARKER)
_CYCLE_AT = _OWNER_AT + _OWNER_LENGTH
_SEQUENCE_AT = _CYCLE_AT + _CYCLE_LENGTH
_HEADER_LENGTH = _SEQUENCE_AT + _SEQUENCE_LENGTH


def _encode(value: int, width: int) -> str:
    if value < 0 or value >= 36**width:
        raise ValueError(f"{value} does not fit in {width} base-36 digits")
    out = []
    for _ in range(width):
        value, digit = divmod(value, 36)
        out.append(_DIGITS[digit])
    return "".join(reversed(out))


def _decode(text: str) -> int | None:
    value = 0
    for char in text:
        digit = _DIGITS.find(char)
        if digit < 0:
            return None
        value = value * 36 + digit
    return value


def owner_token(strategy_id: str) -> str:
    """The short digest of ``strategy_id`` that marks its slot orders."""
    digest = int.from_bytes(hashlib.sha256(strategy_id.encode()).digest()[:4], "big")
    return _encode(digest % 36**_OWNER_LENGTH, _OWNER_LENGTH)


@dataclass(frozen=True)
class SlotOrderId:
    """What a slot order's client order id says about it."""

    owner: str
    cycle: int
    sequence: int
    slot: str

    def encode(self) -> str:
        return (
            _MARKER
            + self.owner
            + _encode(self.cycle, _CYCLE_LENGTH)
            + _encode(self.sequence, _SEQUENCE_LENGTH)
            + self.slot
        )


def parse_slot_order_id(value: str) -> SlotOrderId | None:
    """Read a slot order's id; None when ``value`` is not one."""
    if not value.startswith(_MARKER) or len(value) <= _HEADER_LENGTH:
        return None
    owner = value[_OWNER_AT:_CYCLE_AT]
    cycle = _decode(value[_CYCLE_AT:_SEQUENCE_AT])
    sequence = _decode(value[_SEQUENCE_AT:_HEADER_LENGTH])
    slot = value[_HEADER_LENGTH:]
    if _decode(owner) is None or cycle is None or sequence is None:
        return None
    if slot != POSITION_SLOT:
        try:
            validate_slot_name(slot)
        except ValueError:
            return None
    return SlotOrderId(owner, cycle, sequence, slot)
