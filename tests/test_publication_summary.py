"""A publication summary is scoped to the registered offline node."""

import sqlite3
import unittest

from custos.core.publication_summary import summarize


class PublicationsTest(unittest.TestCase):
    def setUp(self):
        self.database = sqlite3.connect(":memory:")
        self.addCleanup(self.database.close)
        self.runner = "20000000-0000-4000-8000-000000000002"
        self.instance = "c78ab132-ae45-4716-99a1-aa31982b392a"
        self.key = f"tenant-c9:live:{self.runner}:{self.instance}"
        self.database.executescript("""
            CREATE TABLE runner_fact_stream (stream_key TEXT PRIMARY KEY, next_sequence INTEGER);
            CREATE TABLE strategy_signal_stream (stream_key TEXT PRIMARY KEY, next_sequence INTEGER);
            CREATE TABLE runner_fact_outbox (payload BLOB);
            CREATE TABLE strategy_signal_outbox (payload BLOB);
            CREATE TABLE runner_fact_publication_receipt (
                stream_key TEXT, batch_id TEXT, source_seq_start INTEGER, source_seq_end INTEGER,
                batch_payload_sha256 TEXT, broker_stream TEXT, subject TEXT
            );
            CREATE TABLE strategy_signal_publication_receipt (
                stream_key TEXT, fact_id TEXT, source_sequence INTEGER,
                payload_sha256 TEXT, broker_stream TEXT, subject TEXT
            );
        """)
        self.database.execute("INSERT INTO runner_fact_stream VALUES (?,4098)", (self.key,))
        self.database.execute("INSERT INTO strategy_signal_stream VALUES (?,2)", (self.key,))
        self.database.executemany(
            "INSERT INTO runner_fact_publication_receipt VALUES (?,?,?,?,?,?,?)",
            [
                (
                    self.key,
                    f"60000000-0000-4000-8000-{n:012d}",
                    n,
                    n,
                    "a" * 64,
                    "CRUCIBLE_RUNNER_FACT_V1",
                    f"crucible.runner.fact.v1.tenant-c9.{self.runner}.live",
                )
                for n in range(1, 4098)
            ],
        )
        self.database.execute(
            "INSERT INTO strategy_signal_publication_receipt VALUES (?,?,?,?,?,?)",
            (
                self.key,
                self.instance,
                1,
                "b" * 64,
                "CRUCIBLE_STRATEGY_SIGNAL_V1",
                f"crucible.runner.strategy-signal.v1.tenant-c9.{self.runner}.live",
            ),
        )
        self.database.commit()

    def read(self):
        return {
            tuple(row[:3]): tuple(row[3:])
            for row in summarize(self.database, "tenant-c9", self.runner)
        }

    def test_chunks_cover_all_records_without_writes_or_envelopes(self):
        self.database.execute("PRAGMA query_only=ON")
        result = self.read()
        self.assertEqual(len(result), 3)
        self.assertEqual(result["facts", self.instance, 0][:3], (4096, 1, 4096))
        self.assertEqual(result["facts", self.instance, 1][:3], (1, 4097, 4097))
        self.assertEqual(result["signals", self.instance, 0][:3], (1, 1, 1))

    def test_incomplete_and_wrong_scope_are_not_matches(self):
        for statement in (
            "INSERT INTO runner_fact_outbox VALUES ('private')",
            "INSERT INTO strategy_signal_outbox VALUES ('private')",
            "DELETE FROM runner_fact_publication_receipt WHERE source_seq_start=103",
            "DELETE FROM runner_fact_publication_receipt WHERE source_seq_start=4097",
            "UPDATE runner_fact_publication_receipt SET source_seq_end=2 WHERE source_seq_start=1",
            "UPDATE strategy_signal_publication_receipt SET subject='other'",
            "UPDATE strategy_signal_publication_receipt SET broker_stream='control'",
            "DELETE FROM strategy_signal_stream",
            "UPDATE runner_fact_stream SET next_sequence=1",
        ):
            with self.subTest(statement=statement):
                self.database.execute(statement)
                with self.assertRaises(ValueError):
                    self.read()
                self.database.rollback()
        with self.assertRaises(ValueError):
            summarize(self.database, "tenant-other", self.runner)

    def test_the_same_count_and_sequence_do_not_hide_changed_bytes(self):
        expected = self.read()
        self.database.execute(
            "UPDATE runner_fact_publication_receipt SET batch_payload_sha256=? "
            "WHERE source_seq_start=4095",
            ("0" * 64,),
        )
        observed = self.read()
        changed = [key for key in observed if observed[key] != expected[key]]
        self.assertEqual(changed, [("facts", self.instance, 0)])
