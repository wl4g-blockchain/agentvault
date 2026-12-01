use std::time::{SystemTime, UNIX_EPOCH};

use super::FeedSqliteRepository;

#[test]
fn initializes_exactly_one_hundred_realistic_feed_rows() {
    let nonce = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
    let path = std::env::temp_dir().join(format!("marketpulse-rust-{nonce}.sqlite3"));
    let storage = FeedSqliteRepository::open(path.to_str().unwrap()).unwrap();
    assert_eq!(storage.yesterday_news(100).unwrap().len(), 50);
    assert_eq!(storage.realtime_news(100).unwrap().len(), 50);
    std::fs::remove_file(path).unwrap();
}

#[tokio::test]
async fn task_payment_scope_survives_repository_reopen() {
    use agentvault_sdk::A2aTaskStore;
    let nonce = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
    let path = std::env::temp_dir().join(format!("marketpulse-rust-a2a-{nonce}.sqlite3"));
    let repository = FeedSqliteRepository::open(path.to_str().unwrap()).unwrap();
    let task = serde_json::from_value(
        serde_json::json!({"kind":"task", "id":"task-1", "contextId":"context-1",
        "status":{"state":"submitted"}, "metadata":{"agentvault.payment.run_id":"run-1"}}),
    )
    .unwrap();
    repository.save(&task).await.unwrap();
    drop(repository);
    let repository = FeedSqliteRepository::open(path.to_str().unwrap()).unwrap();
    let task = repository.get("task-1").await.unwrap().unwrap();
    assert_eq!(task.context_id, "context-1");
    assert_eq!(task.metadata.unwrap()["agentvault.payment.run_id"], "run-1");
    drop(repository);
    std::fs::remove_file(path).unwrap();
}

#[test]
fn legacy_delivery_migration_preserves_cached_execution() {
    use super::{DeliveryState, StoredVerification};
    let nonce = SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos();
    let path = std::env::temp_dir().join(format!("marketpulse-rust-legacy-{nonce}.sqlite3"));
    let database = rusqlite::Connection::open(&path).unwrap();
    let legacy = r#"{"intentId":"intent-1","runId":"run-1","receipt":{}}"#;
    database
        .execute_batch(
            "CREATE TABLE mcp_delivery(run_id TEXT PRIMARY KEY,request_hash TEXT,intent_id TEXT,
      settlement_json TEXT,response_json TEXT,status TEXT,failure_injections INTEGER,updated_at INTEGER);
      ",
        )
        .unwrap();
    database
        .execute(
            "INSERT INTO mcp_delivery VALUES('run-1','hash-1','intent-1',?1,'cached','delivered',1,1)",
            [legacy],
        )
        .unwrap();
    drop(database);
    let repository = FeedSqliteRepository::open(path.to_str().unwrap()).unwrap();
    repository
        .record_verified(
            "run-1",
            "hash-1",
            &StoredVerification {
                intent_id: "intent-1".into(),
                run_id: "run-1".into(),
            },
        )
        .unwrap();
    assert!(
        matches!(repository.delivery("run-1","hash-1").unwrap(),DeliveryState::Prepared { response } if response=="cached")
    );
    assert!(repository.delivery("run-1", "other-hash").is_err());
    drop(repository);
    let database = rusqlite::Connection::open(&path).unwrap();
    let row: (String, String, u32) = database
        .query_row(
            "SELECT status,verification_json,failure_injections FROM mcp_delivery",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .unwrap();
    assert_eq!(row, ("prepared".into(), legacy.into(), 1));
    drop(database);
    std::fs::remove_file(path).unwrap();
}
