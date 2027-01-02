"""Non-secret execution fact and signal ranges for offline disaster recovery."""

import hashlib
import re
import sqlite3
from itertools import groupby
from operator import itemgetter
from uuid import UUID

BLOCK = 4096
TYPES = (
    (
        "facts",
        "runner_fact",
        "batch_id",
        "source_seq_start",
        "source_seq_end",
        "batch_payload_sha256",
        "CRUCIBLE_RUNNER_FACT_V1",
        "fact",
    ),
    (
        "signals",
        "strategy_signal",
        "fact_id",
        "source_sequence",
        "source_sequence",
        "payload_sha256",
        "CRUCIBLE_STRATEGY_SIGNAL_V1",
        "strategy-signal",
    ),
)


def canonical_id(value: str) -> bool:
    return isinstance(value, str) and UUID(value).int != 0 and str(UUID(value)) == value


def summarize(connection: sqlite3.Connection, tenant: str, runner: str) -> list[list[object]]:
    prefix = f"{tenant}:live:{runner}:"
    blocks: list[list[object]] = []
    for kind, table, identifier, start, end, digest, stream, suffix in TYPES:
        if connection.execute(f"SELECT 1 FROM {table}_outbox LIMIT 1").fetchone():
            raise ValueError("unpublished records")
        heads = dict(connection.execute(f"SELECT stream_key, next_sequence FROM {table}_stream"))
        subject = f"crucible.runner.{suffix}.v1.{tenant}.{runner}.live"
        rows = connection.execute(
            f"SELECT stream_key, {identifier}, {start}, {end}, {digest}, broker_stream, subject "
            f"FROM {table}_publication_receipt ORDER BY stream_key, {start}"
        )
        for key, entries in groupby(rows, itemgetter(0)):
            if not key.startswith(prefix) or not canonical_id(key[len(prefix) :]):
                raise ValueError("other deployment scope")
            expected = 1
            for number, group in groupby(entries, lambda row: (row[2] - 1) // BLOCK):
                hasher = hashlib.sha256()
                initial, count = expected, 0
                for _, item, first, last, checksum, broker, topic in group:
                    if (
                        first != expected
                        or type(first) is not int
                        or type(last) is not int
                        or last < first
                        or not canonical_id(item)
                        or not re.fullmatch("[a-f0-9]{64}", checksum)
                        or broker != stream
                        or topic != subject
                    ):
                        raise ValueError("inconsistent publication")
                    hasher.update(f"{item}:{first}:{last}:{checksum}\n".encode("ascii"))
                    count += 1
                    expected = last + 1
                blocks.append(
                    [
                        kind,
                        key[len(prefix) :],
                        number,
                        count,
                        initial,
                        expected - 1,
                        hasher.hexdigest(),
                    ]
                )
            if heads.pop(key, None) != expected:
                raise ValueError("incomplete stream")
        if heads:
            raise ValueError("stream without publication records")
    return blocks
