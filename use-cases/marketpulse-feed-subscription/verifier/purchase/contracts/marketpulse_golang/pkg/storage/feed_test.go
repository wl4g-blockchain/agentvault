package storage_test

import (
	"database/sql"
	"path/filepath"
	"testing"

	"github.com/wl4g-blockchain/agentvault/use-cases/marketpulse-feed-subscription/deploy/mock-payee-marketpulse-golang-service/source/pkg/storage"
)

func TestFeedSqliteRepositorySeedsOneHundredRows(t *testing.T) {
	database, err := storage.NewFeedSqliteRepository(filepath.Join(t.TempDir(), "marketpulse.sqlite3"))
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	yesterday, _ := database.News("yesterday", 100)
	realtime, _ := database.News("realtime", 100)
	if len(yesterday) != 50 || len(realtime) != 50 {
		t.Fatalf("expected 50/50 seed split, got %d/%d", len(yesterday), len(realtime))
	}
}

func TestLegacyDeliveryMigrationPreservesCachedExecution(t *testing.T) {
	path := filepath.Join(t.TempDir(), "legacy.sqlite3")
	database, err := sql.Open("sqlite3", path)
	if err != nil {
		t.Fatal(err)
	}
	_, err = database.Exec(`CREATE TABLE mcp_delivery(run_id TEXT PRIMARY KEY,request_hash TEXT,intent_id TEXT,
 settlement_json TEXT,response_json TEXT,status TEXT,failure_injections INTEGER,updated_at INTEGER);
 INSERT INTO mcp_delivery VALUES('run-1','hash-1','intent-1','{}','cached','delivered',1,1);`)
	if err != nil {
		t.Fatal(err)
	}
	database.Close()
	repository, err := storage.NewFeedSqliteRepository(path)
	if err != nil {
		t.Fatal(err)
	}
	defer repository.Close()
	state, err := repository.Delivery("run-1", "hash-1")
	if err != nil || state.Response != "cached" {
		t.Fatalf("cached execution lost: %+v %v", state, err)
	}
	if _, err = repository.Delivery("run-1", "other-hash"); err == nil {
		t.Fatal("conflicting execution hash accepted")
	}
	database, err = sql.Open("sqlite3", path)
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	var status, verification string
	var injections int
	if err = database.QueryRow("SELECT status,verification_json,failure_injections FROM mcp_delivery").Scan(&status, &verification, &injections); err != nil || status != "prepared" || verification != "{}" || injections != 1 {
		t.Fatalf("migration lost state: %s %s %d %v", status, verification, injections, err)
	}
}
