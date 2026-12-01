import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.storage.feed import FeedSqliteRepository


class FeedSqliteRepositoryTest(unittest.TestCase):
    def test_initializes_exactly_one_hundred_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = FeedSqliteRepository(str(Path(directory) / "marketpulse.sqlite3"))
            self.assertEqual(50, len(storage.news("yesterday", 100)))
            self.assertEqual(50, len(storage.news("realtime", 100)))
            storage.close()

    def test_legacy_delivery_migration_preserves_cached_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "legacy.sqlite3")
            with sqlite3.connect(path) as database:
                database.executescript(
                    """
                    CREATE TABLE mcp_delivery(run_id TEXT PRIMARY KEY,request_hash TEXT,intent_id TEXT,
                      settlement_json TEXT,response_json TEXT,status TEXT,failure_injections INTEGER,updated_at INTEGER);
                    INSERT INTO mcp_delivery VALUES('run-1','hash-1','intent-1','{}','cached','delivered',1,1);
                """
                )
            repository = FeedSqliteRepository(path)
            self.assertEqual(repository.delivery("run-1", "hash-1").response, "cached")
            with self.assertRaises(ValueError):
                repository.delivery("run-1", "other-hash")
            repository.close()
            with sqlite3.connect(path) as database:
                self.assertEqual(
                    database.execute(
                        "SELECT status,verification_json,failure_injections FROM mcp_delivery"
                    ).fetchone(),
                    ("prepared", "{}", 1),
                )


class A2ATaskPersistenceTest(unittest.IsolatedAsyncioTestCase):
    async def test_application_task_scope_survives_reopen(self):
        from a2a.types import Task, TaskStatus

        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "marketpulse.sqlite3")
            repository = FeedSqliteRepository(path)
            await repository.save(
                Task(
                    id="task-1",
                    context_id="context-1",
                    status=TaskStatus(state="submitted"),
                    metadata={"agentvault.payment.run_id": "run-1"},
                )
            )
            repository.close()
            repository = FeedSqliteRepository(path)
            try:
                task = await repository.get("task-1")
                self.assertEqual(task.context_id, "context-1")
                self.assertEqual(task.metadata["agentvault.payment.run_id"], "run-1")
            finally:
                repository.close()


if __name__ == "__main__":
    unittest.main()
