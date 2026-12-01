package com.wl4g.agentvault.sdk.payee;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.wl4g.agentvault.sdk.config.Config.PayeeConfig;
import com.wl4g.agentvault.sdk.model.Base.AssetIdentity;
import com.wl4g.agentvault.sdk.model.Base.PaymentChallenge;
import com.wl4g.agentvault.sdk.model.Payee.PayeeOperation;
import com.wl4g.agentvault.sdk.model.Payee.PaymentRequired;
import com.wl4g.agentvault.sdk.transport.VaultTransport;

import org.junit.jupiter.api.Test;

import java.util.ArrayList;
import java.util.List;

final class PayeeMiddlewareTest {
    @Test
    void createsAChallengeWhenNoCredentialIsPresent() {
        VaultTransport transport =
                new VaultTransport() {
                    private final ObjectMapper mapper = new ObjectMapper();

                    @Override
                    public <T> T get(String path, Class<T> type) {
                        throw new UnsupportedOperationException();
                    }

                    @Override
                    public <T> T post(String path, Object body, Class<T> type) {
                        return type.cast(
                                new PaymentChallenge(
                                        "scenario-1",
                                        "price-1",
                                        "mcp://marketpulse/realtime",
                                        "x402",
                                        new AssetIdentity("eip155:1", "USDC", null, 6),
                                        "100",
                                        "recipient-1",
                                        "nonce-1",
                                        "challenge-1",
                                        1,
                                        mapper.createObjectNode()));
                    }
                };
        var core = new PayeeMiddleware(transport, PayeeConfig.defaults());
        assertInstanceOf(
                PaymentRequired.class,
                core.protect(
                        new PayeeOperation(
                                "scenario-1",
                                "run-1",
                                "price-1",
                                "mcp://marketpulse/realtime",
                                "https://marketpulse.test",
                                "x402",
                                "request-hash",
                                null)));
    }

    @Test
    void rejectsInvalidPaymentBeforeSettlement() throws Exception {
        var mapper = new ObjectMapper();
        var paths = new ArrayList<String>();
        VaultTransport transport =
                new VaultTransport() {
                    @Override
                    public <T> T get(String path, Class<T> type) {
                        throw new UnsupportedOperationException();
                    }

                    @Override
                    public <T> T post(String path, Object body, Class<T> type) {
                        paths.add(path);
                        if (path.equals("/api/v1/payee/challenges")) {
                            return type.cast(
                                    new PaymentChallenge(
                                            "scenario",
                                            "price",
                                            "mcp://marketpulse/realtime",
                                            "x402",
                                            new AssetIdentity("eip155:31337", "USDC", null, 6),
                                            "1000",
                                            "0x1",
                                            "nonce",
                                            "challenge",
                                            1,
                                            mapper.createObjectNode()
                                                    .set(
                                                            "payment_required",
                                                            mapper.createObjectNode())));
                        }
                        if (path.equals("/api/v1/payee/verify")) {
                            try {
                                return mapper.readValue(
                                        "{\"intent\":{\"id\":\"intent\","
                                            + "\"scenario_id\":\"scenario\",\"run_id\":\"run\",\"price_id\":\"price\","
                                            + "\"direction\":\"inbound\",\"protocol\":\"x402\","
                                            + "\"asset\":{\"network\":\"eip155:31337\",\"asset\":\"USDC\",\"decimals\":6},"
                                            + "\"recipient\":\"0x1\",\"amount\":\"1000\",\"settled_amount\":\"0\","
                                            + "\"resource\":\"mcp://marketpulse/realtime\",\"challenge_hash\":\"challenge\","
                                            + "\"request_hash\":\"request-hash\","
                                            + "\"status\":\"pending_settlement\",\"reservation_status\":\"reserved\","
                                            + "\"reserved_amount\":\"1000\",\"created_at\":1,\"updated_at\":1},"
                                            + "\"valid\":false}",
                                        type);
                            } catch (com.fasterxml.jackson.core.JsonProcessingException error) {
                                throw new IllegalStateException(error);
                            }
                        }
                        throw new AssertionError(
                                "unexpected Vault call after invalid verification: " + path);
                    }
                };
        var operation =
                new PayeeOperation(
                        "scenario",
                        "run",
                        "price",
                        "mcp://marketpulse/realtime",
                        "https://marketpulse.example",
                        "x402",
                        "request-hash",
                        mapper.createObjectNode().put("signature", "present"));
        assertThrows(
                SecurityException.class,
                () -> new PayeeMiddleware(transport, PayeeConfig.defaults()).protect(operation));
        assertEquals(List.of("/api/v1/payee/challenges", "/api/v1/payee/verify"), paths);
    }

    @Test
    void verifyExecuteSettleExportSpansAndMetricsForEveryOutcome() throws Exception {
        var mapper = new ObjectMapper();
        var contract =
                mapper.readTree(
                                java.nio.file.Files.readString(
                                        java.nio.file.Path.of(
                                                "..", "tests", "payment_protocol_a2a.json")))
                        .get("execution");
        for (var cases = contract.get("outcomes").fields(); cases.hasNext(); ) {
            var entry = cases.next();
            var mode = entry.getKey();
            var reader = io.opentelemetry.sdk.testing.exporter.InMemoryMetricReader.create();
            var meter =
                    io.opentelemetry.sdk.metrics.SdkMeterProvider.builder()
                            .registerMetricReader(reader)
                            .build();
            var spans = io.opentelemetry.sdk.testing.exporter.InMemorySpanExporter.create();
            var tracer =
                    io.opentelemetry.sdk.trace.SdkTracerProvider.builder()
                            .addSpanProcessor(
                                    io.opentelemetry.sdk.trace.export.SimpleSpanProcessor.create(
                                            spans))
                            .build();
            io.opentelemetry.api.GlobalOpenTelemetry.resetForTest();
            io.opentelemetry.api.GlobalOpenTelemetry.set(
                    io.opentelemetry.sdk.OpenTelemetrySdk.builder()
                            .setMeterProvider(meter)
                            .setTracerProvider(tracer)
                            .build());
            try {
                var order = new ArrayList<String>();
                VaultTransport transport =
                        new VaultTransport() {
                            public <T> T get(String path, Class<T> type) {
                                throw new UnsupportedOperationException();
                            }

                            public <T> T post(String path, Object body, Class<T> type) {
                                if (path.endsWith("/challenges"))
                                    return mapper.convertValue(contract.get("challenge"), type);
                                String phase = path.substring(path.lastIndexOf('/') + 1);
                                order.add(phase);
                                if (phase.equals("verify")) {
                                    var value =
                                            (com.fasterxml.jackson.databind.node.ObjectNode)
                                                    contract.get("verification").deepCopy();
                                    value.put("valid", !mode.equals("verification_rejected"));
                                    return mapper.convertValue(value, type);
                                }
                                if (mode.equals("settlement_unknown"))
                                    throw new IllegalStateException("settlement response lost");
                                return mapper.convertValue(contract.get("settlement"), type);
                            }
                        };
                var core = new PayeeMiddleware(transport, PayeeConfig.defaults());
                var operation =
                        new PayeeOperation(
                                "scenario",
                                "run-1",
                                "price",
                                "https://merchant.test/a2a",
                                "https://merchant.test",
                                "x402",
                                "request-1",
                                mapper.createObjectNode().put("signature", "present"));
                PayeeMiddleware.Execution execute =
                        verification -> {
                            assertEquals(List.of("verify"), order);
                            assertEquals("intent-1", verification.intent().id());
                            order.add("execute");
                            if (mode.equals("execution_exception"))
                                throw new IllegalStateException("sensitive execution detail");
                            return !mode.equals("execution_failed");
                        };
                if (List.of("verification_rejected", "execution_exception", "settlement_unknown")
                        .contains(mode))
                    assertThrows(RuntimeException.class, () -> core.protect(operation, execute));
                else if (mode.equals("execution_failed"))
                    assertInstanceOf(
                            com.wl4g.agentvault.sdk.model.Payee.ExecutionFailed.class,
                            core.protect(operation, execute));
                else
                    assertInstanceOf(
                            com.wl4g.agentvault.sdk.model.Payee.Authorized.class,
                            core.protect(operation, execute));
                var expected =
                        mode.equals("verification_rejected")
                                ? List.of("verify")
                                : mode.startsWith("execution_")
                                        ? List.of("verify", "execute")
                                        : List.of("verify", "execute", "settle");
                assertEquals(expected, order);
                var values = reader.collectAllMetrics();
                var operations =
                        values.stream()
                                .filter(
                                        metric ->
                                                metric.getName()
                                                        .equals(
                                                                contract.at("/metrics/operations")
                                                                        .asText()))
                                .findFirst()
                                .orElseThrow();
                var actual = new java.util.HashMap<String, String>();
                var phase = io.opentelemetry.api.common.AttributeKey.stringKey("phase");
                var outcome = io.opentelemetry.api.common.AttributeKey.stringKey("outcome");
                for (var point : operations.getLongSumData().getPoints()) {
                    actual.put(
                            point.getAttributes().get(phase), point.getAttributes().get(outcome));
                    assertEquals(1, point.getValue());
                    assertEquals(3, point.getAttributes().size());
                }
                for (int index = 0; index < 3; index++)
                    assertEquals(
                            entry.getValue().get(index).asText(),
                            actual.get(contract.get("stages").get(index).asText()));
                var active =
                        values.stream()
                                .filter(
                                        metric ->
                                                metric.getName()
                                                        .equals(
                                                                contract.at("/metrics/active")
                                                                        .asText()))
                                .findFirst()
                                .orElseThrow();
                assertTrue(
                        active.getLongSumData().getPoints().stream()
                                .allMatch(point -> point.getValue() == 0));
                var duration =
                        values.stream()
                                .filter(
                                        metric ->
                                                metric.getName()
                                                        .equals(
                                                                contract.at("/metrics/duration")
                                                                        .asText()))
                                .findFirst()
                                .orElseThrow();
                assertTrue(
                        duration.getHistogramData().getPoints().stream()
                                .allMatch(point -> point.getCount() == 1 && point.getSum() >= 0));
                var completed = spans.getFinishedSpanItems();
                assertEquals(
                        expected,
                        completed.stream()
                                .filter(span -> span.getAttributes().get(phase) != null)
                                .map(span -> span.getAttributes().get(phase))
                                .toList());
                assertEquals(
                        1,
                        completed.stream()
                                .map(span -> span.getSpanContext().getTraceId())
                                .distinct()
                                .count());
                assertFalse(completed.toString().contains("sensitive execution detail"));
            } finally {
                meter.close();
                tracer.close();
                io.opentelemetry.api.GlobalOpenTelemetry.resetForTest();
            }
        }
    }
}
