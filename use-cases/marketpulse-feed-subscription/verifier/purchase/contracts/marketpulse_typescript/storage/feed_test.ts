import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { DatabaseSync } from "node:sqlite";
import { FeedSqliteRepository } from "../../../../../deploy/mock-payee-marketpulse-typescript-service/source/src/storage/feed.js";

test("FeedSqliteRepository initializes exactly one hundred rows", () => {
  const directory = mkdtempSync(join(tmpdir(), "marketpulse-ts-"));
  const storage = new FeedSqliteRepository(
    join(directory, "marketpulse.sqlite3"),
  );
  assert.equal(storage.news("yesterday", 100).length, 50);
  assert.equal(storage.news("realtime", 100).length, 50);
  storage.close();
  rmSync(directory, { recursive: true });
});

test("native A2A Task payment scope survives a repository reopen", async () => {
  const directory = mkdtempSync(join(tmpdir(), "marketpulse-ts-a2a-"));
  const path = join(directory, "marketpulse.sqlite3");
  let storage = new FeedSqliteRepository(path);
  await storage.save({
    kind: "task",
    id: "task-1",
    contextId: "context-1",
    status: { state: "submitted" },
    metadata: { "agentvault.payment.run_id": "run-1" },
  });
  storage.close();
  storage = new FeedSqliteRepository(path);
  try {
    const task = await storage.load("task-1");
    assert.equal(task?.contextId, "context-1");
    assert.equal(task?.metadata?.["agentvault.payment.run_id"], "run-1");
  } finally {
    storage.close();
    rmSync(directory, { recursive: true });
  }
});

test("legacy delivery migration preserves cached execution", () => {
  const directory = mkdtempSync(join(tmpdir(), "marketpulse-ts-legacy-"));
  const path = join(directory, "legacy.sqlite3");
  const database = new DatabaseSync(path);
  database.exec(`CREATE TABLE mcp_delivery(run_id TEXT PRIMARY KEY,request_hash TEXT,intent_id TEXT,
    settlement_json TEXT,response_json TEXT,status TEXT,failure_injections INTEGER,updated_at INTEGER);
    INSERT INTO mcp_delivery VALUES('run-1','hash-1','intent-1','{}','cached','delivered',1,1);`);
  database.close();
  const repository = new FeedSqliteRepository(path);
  try {
    assert.equal(repository.delivery("run-1", "hash-1").response, "cached");
    assert.throws(() => repository.delivery("run-1", "other-hash"));
    const migrated = new DatabaseSync(path, { readOnly: true });
    try {
      assert.deepEqual(
        {
          ...migrated
            .prepare(
              "SELECT status,verification_json,failure_injections FROM mcp_delivery",
            )
            .get(),
        },
        { status: "prepared", verification_json: "{}", failure_injections: 1 },
      );
    } finally {
      migrated.close();
    }
  } finally {
    repository.close();
    rmSync(directory, { recursive: true });
  }
});
