"""Client order ids that let a later start recognise the entry orders of this deployment.

A venue hands an order's client order id back unchanged, while its tags are gone and the
engine books every order it finds on a claimed instrument under the strategy, whoever
placed it. So whose an entry order is has to be read from the id itself.

The id stays what it was: a random UUID in 32 hexadecimal digits, which every venue takes.
Only its last 12 digits are no longer random. They are a digest of the first 20 and of the
owner, so that whoever knows the owner can check them, and an id made elsewhere passes by
chance once in 2**48.
"""

from __future__ import annotations

import hashlib
import re
from enum import Enum
from typing import TYPE_CHECKING

from nautilus_trader.model import ClientOrderId

if TYPE_CHECKING:
    from custos_toolkit_nautilus.adapter.runtime_types import OrderFactory

_RANDOM_DIGITS = 20
_MARK_DIGITS = 12
_ENGINE_ID = re.compile(r"O-?[0-9]{8}-?[0-9]{6}")
_UUID4 = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}")


class EntryOrigin(Enum):
    """What the id of a resting entry order says about who placed it."""

    OWN = "own"  # made here, by this deployment
    # The form this toolkit or the engine gives, without this deployment's mark: an earlier
    # version of the toolkit, or another deployment.
    UNKNOWN = "unknown"
    FOREIGN = "foreign"  # no id this toolkit ever gave an entry


def _mark(owner: str, random_digits: str) -> str:
    return hashlib.sha256(f"{owner}|{random_digits}".encode()).hexdigest()[:_MARK_DIGITS]


def _tag(identifier: object) -> str:
    return str(identifier).rpartition("-")[2]


def _owner(factory: OrderFactory) -> str:
    """The deployment. The runner derives the trader id from the deployment instance, so it
    stays the same for as long as the instance does: over a restart, a new generation, and a
    new version of the strategy put in place under it. A deployment created anew is another
    instance and has another one. The strategy's own id is left out: it follows the name of
    its class, which a new version may change."""
    return str(factory.trader_id)


def new_entry_order_id(factory: OrderFactory) -> ClientOrderId:
    """The next id of ``factory``, marked as this deployment's.

    One that is not a bare UUID is left alone: the strategy was configured to use the
    engine's own form, which names the deployment itself."""
    order_id = factory.generate_client_order_id()
    text = str(order_id)
    if _UUID4.fullmatch(text) is None:
        return order_id
    random_digits = text[:_RANDOM_DIGITS]
    return ClientOrderId(random_digits + _mark(_owner(factory), random_digits))


def entry_origin(factory: OrderFactory, client_order_id: object) -> EntryOrigin:
    """Whose entry order ``client_order_id`` names, as far as the id can prove it."""
    text = str(client_order_id)
    if _UUID4.fullmatch(text) is not None:
        random_digits, mark = text[:_RANDOM_DIGITS], text[_RANDOM_DIGITS:]
        own = mark == _mark(_owner(factory), random_digits)
        return EntryOrigin.OWN if own else EntryOrigin.UNKNOWN
    if _ENGINE_ID.match(text) is not None:
        # The engine's own form names the deployment; without hyphens it cannot be read.
        deployment = f"-{_tag(factory.trader_id)}-"
        return EntryOrigin.OWN if deployment in text else EntryOrigin.UNKNOWN
    return EntryOrigin.FOREIGN
