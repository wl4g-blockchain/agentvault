package io.agentvault.e2e.storage;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

import java.nio.file.Files;

final class FeedSqliteRepositoryTest {
    @Test
    void initializesExactlyOneHundredRows() throws Exception {
        var directory = Files.createTempDirectory("marketpulse-java-");
        try (var storage =
                new FeedSqliteRepository(directory.resolve("marketpulse.sqlite3").toString())) {
            assertEquals(50, storage.news("yesterday", 100).size());
            assertEquals(50, storage.news("realtime", 100).size());
        }
    }

    @Test
    void nativeTaskPaymentScopeSurvivesRepositoryReopen() throws Exception {
        var directory = Files.createTempDirectory("marketpulse-java-a2a-");
        var path = directory.resolve("marketpulse.sqlite3").toString();
        var task =
                new com.fasterxml.jackson.databind.ObjectMapper()
                        .findAndRegisterModules()
                        .readValue(
                                "{\"kind\":\"task\",\"id\":\"task-1\",\"contextId\":\"context-1\",\"status\":{\"state\":\"submitted\"},\"metadata\":{\"agentvault.payment.run_id\":\"run-1\"}}",
                                io.a2a.spec.Task.class);
        try (var repository = new FeedSqliteRepository(path)) {
            repository.save(task);
        }
        try (var repository = new FeedSqliteRepository(path)) {
            assertEquals("context-1", repository.get("task-1").getContextId());
            assertEquals(
                    "run-1",
                    repository.get("task-1").getMetadata().get("agentvault.payment.run_id"));
        }
    }

    @Test
    void legacyDeliveryMigrationPreservesCachedExecution() throws Exception {
        var directory = Files.createTempDirectory("marketpulse-java-legacy-");
        var path = directory.resolve("legacy.sqlite3").toString();
        try (var database = java.sql.DriverManager.getConnection("jdbc:sqlite:" + path);
                var statement = database.createStatement()) {
            statement.executeUpdate(
                    "CREATE TABLE mcp_delivery(run_id TEXT PRIMARY KEY,request_hash TEXT,intent_id"
                            + " TEXT,settlement_json TEXT,response_json TEXT,status"
                            + " TEXT,failure_injections INTEGER,updated_at INTEGER)");
            statement.executeUpdate(
                    "INSERT INTO mcp_delivery"
                            + " VALUES('run-1','hash-1','intent-1','{}','cached','delivered',1,1)");
        }
        try (var repository = new FeedSqliteRepository(path)) {
            assertEquals("cached", repository.delivery("run-1", "hash-1").response());
            org.junit.jupiter.api.Assertions.assertThrows(
                    IllegalStateException.class, () -> repository.delivery("run-1", "other-hash"));
        }
        try (var database = java.sql.DriverManager.getConnection("jdbc:sqlite:" + path);
                var statement = database.createStatement();
                var row =
                        statement.executeQuery(
                                "SELECT status,verification_json,failure_injections FROM"
                                        + " mcp_delivery")) {
            org.junit.jupiter.api.Assertions.assertTrue(row.next());
            assertEquals("prepared", row.getString(1));
            assertEquals("{}", row.getString(2));
            assertEquals(1, row.getInt(3));
        }
    }
}
