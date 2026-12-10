import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from token_ledger.core import Stats, read_snapshot


class SnapshotTests(unittest.TestCase):
    def test_drops_buffered_rows_when_writer_commits_during_scan(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "usage.db")
            with closing(sqlite3.connect(path)) as writer:
                writer.execute("CREATE TABLE counts (tokens INTEGER)")
                writer.execute("INSERT INTO counts VALUES (7)")
                writer.commit()

                def read(db):
                    yield db.execute("SELECT tokens FROM counts").fetchone()[0]
                    writer.execute("UPDATE counts SET tokens=8")
                    writer.commit()

                stats = Stats()
                self.assertEqual(read_snapshot(path, stats, read), [])
                self.assertEqual((stats.skipped, stats.busy_databases), (1, 1))
                rows = read_snapshot(path, stats, lambda db: db.execute("SELECT tokens FROM counts"))
                self.assertEqual([r[0] for r in rows], [8])

    def test_drops_rows_returned_before_a_sql_error(self):
        def partially_read(db):
            yield 7
            db.execute("SELECT * FROM missing_table")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "usage.db")
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE counts (tokens INTEGER)")
            stats = Stats()
            self.assertEqual(read_snapshot(path, stats, partially_read), [])
            self.assertEqual(stats.skipped, 1)
