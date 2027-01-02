"""Whether a push consumer that somebody else keeps still delivers to this process.

The runner binds consumers it may neither create nor change. A push subscription is an ordinary
subscription to the subject the consumer delivers to, and the client goes on taking it for good
when the consumer is deleted or its stream is made anew. Nothing arrives then, and nothing says
so. The runner may ask for the state of its own consumer, so it does.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

from nats.errors import ConnectionClosedError
from nats.js.errors import NotFoundError

# A connection that only seems to be there is given up after three of these without an answer. By
# the client's default that is six minutes, and no command arrives until then.
PING_SECS: Final = 10
# How often the broker is asked, and how long it may take to answer.
ASK_SECS: Final = 5.0
ANSWER_SECS: Final = 5.0
# One answer that did not come in time says little.
ANSWERS_MISSED: Final = 3
# The broker may notice a subscription that came back with its connection only a moment later.
INTEREST_SECS: Final = 1.0


class ConsumerLost(RuntimeError):
    """Nothing will come from this consumer any more, however long somebody waits."""


async def delivering_consumer(jetstream: Any, stream: str, durable: str) -> Any:
    """What the broker says of a consumer that is there and delivers to somebody."""

    try:
        async with asyncio.timeout(ANSWER_SECS + INTEREST_SECS):
            info = await jetstream.consumer_info(stream, durable)
            if not info.push_bound:
                await asyncio.sleep(INTEREST_SECS)
                info = await jetstream.consumer_info(stream, durable)
    except NotFoundError as exc:
        raise ConsumerLost("the broker does not have the consumer") from exc
    except ConnectionClosedError as exc:
        raise ConsumerLost("the connection to the broker was given up") from exc
    if not info.push_bound:
        raise ConsumerLost("the consumer delivers to nobody")
    return info


__all__ = [
    "ANSWERS_MISSED",
    "ANSWER_SECS",
    "ASK_SECS",
    "INTEREST_SECS",
    "PING_SECS",
    "ConsumerLost",
    "delivering_consumer",
]
