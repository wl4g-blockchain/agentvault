package com.wl4g.agentvault.sdk.payee;

import com.fasterxml.jackson.databind.JsonNode;
import com.wl4g.agentvault.sdk.config.Config.PayeeConfig;
import com.wl4g.agentvault.sdk.model.Base;
import com.wl4g.agentvault.sdk.model.Base.PaymentChallenge;
import com.wl4g.agentvault.sdk.model.Base.PaymentCredential;
import com.wl4g.agentvault.sdk.model.Base.PaymentReceipt;
import com.wl4g.agentvault.sdk.model.Payee.Authorized;
import com.wl4g.agentvault.sdk.model.Payee.CreateChallengeRequest;
import com.wl4g.agentvault.sdk.model.Payee.PayeeOperation;
import com.wl4g.agentvault.sdk.model.Payee.PaymentPrice;
import com.wl4g.agentvault.sdk.model.Payee.PaymentRequired;
import com.wl4g.agentvault.sdk.model.Payee.PaymentVerification;
import com.wl4g.agentvault.sdk.model.Payee.ProtectionOutcome;
import com.wl4g.agentvault.sdk.model.Payee.ResolvePriceRequest;
import com.wl4g.agentvault.sdk.model.Payee.SettlePaymentRequest;
import com.wl4g.agentvault.sdk.model.Payee.SettledIncomingPayment;
import com.wl4g.agentvault.sdk.model.Payee.VerifyPaymentRequest;
import com.wl4g.agentvault.sdk.protocol.PaymentProtocol;
import com.wl4g.agentvault.sdk.protocol.PaymentProtocolFactory;
import com.wl4g.agentvault.sdk.protocol.ProtocolRegistry;
import com.wl4g.agentvault.sdk.transport.VaultTransport;

import io.opentelemetry.api.GlobalOpenTelemetry;
import io.opentelemetry.api.common.Attributes;
import io.opentelemetry.api.metrics.DoubleHistogram;
import io.opentelemetry.api.metrics.LongCounter;
import io.opentelemetry.api.metrics.LongUpDownCounter;
import io.opentelemetry.api.trace.StatusCode;
import io.opentelemetry.api.trace.Tracer;

/** Transport-neutral inbound challenge, verification, and settlement state machine. */
public final class PayeeMiddleware {
    private static final System.Logger LOG = System.getLogger("com.wl4g.agentvault.sdk");
    private final VaultTransport transport;
    private final PayeeConfig config;
    private final ProtocolRegistry protocols;
    private final PaymentStage stages;

    @FunctionalInterface
    public interface Execution {
        boolean execute(PaymentVerification verification) throws Exception;
    }

    private static final class PaymentStage {
        private final boolean enabled;
        private final Tracer tracer = GlobalOpenTelemetry.getTracer("agentvault.sdk");
        private final LongCounter operations;
        private final LongUpDownCounter active;
        private final DoubleHistogram duration;

        PaymentStage(boolean enabled) {
            this.enabled = enabled;
            var meter = GlobalOpenTelemetry.getMeter("agentvault.sdk");
            operations =
                    meter.counterBuilder("agentvault.sdk.payee.stage.operations")
                            .setUnit("{operation}")
                            .build();
            active =
                    meter.upDownCounterBuilder("agentvault.sdk.payee.stage.active")
                            .setUnit("{operation}")
                            .build();
            duration =
                    meter.histogramBuilder("agentvault.sdk.payee.stage.duration")
                            .setUnit("s")
                            .build();
        }

        <T> T run(String phase, PayeeOperation operation, java.util.concurrent.Callable<T> action) {
            if (!enabled) {
                try {
                    return action.call();
                } catch (RuntimeException error) {
                    throw error;
                } catch (Exception error) {
                    throw new IllegalStateException("payment stage failed", error);
                }
            }
            var attributes =
                    Attributes.builder()
                            .put("phase", phase)
                            .put("protocol", operation.protocol())
                            .build();
            var span =
                    tracer.spanBuilder("agentvault.sdk.payee." + phase)
                            .setAllAttributes(attributes)
                            .setAttribute("run_id", operation.runId())
                            .startSpan();
            long started = System.nanoTime();
            String outcome = "success";
            if (enabled) active.add(1, attributes);
            try (var scope = span.makeCurrent()) {
                T value = action.call();
                if (Boolean.FALSE.equals(value)) outcome = "failure";
                span.setStatus(outcome.equals("success") ? StatusCode.OK : StatusCode.ERROR);
                return value;
            } catch (Exception error) {
                outcome =
                        phase.equals("verify") && error instanceof InvalidPaymentException
                                ? "rejected"
                                : phase.equals("settle") ? "unknown" : "failure";
                span.setAttribute("error.type", error.getClass().getSimpleName());
                span.setStatus(StatusCode.ERROR, "payment stage failed");
                if (error instanceof RuntimeException runtime) throw runtime;
                throw new IllegalStateException("payment stage failed", error);
            } finally {
                span.setAttribute("outcome", outcome);
                if (enabled) {
                    var labels = attributes.toBuilder().put("outcome", outcome).build();
                    operations.add(1, labels);
                    duration.record((System.nanoTime() - started) / 1_000_000_000.0, labels);
                    active.add(-1, attributes);
                }
                span.end();
            }
        }

        void skip(String phase, PayeeOperation operation) {
            if (enabled)
                operations.add(
                        1,
                        Attributes.builder()
                                .put("phase", phase)
                                .put("protocol", operation.protocol())
                                .put("outcome", "skipped")
                                .build());
        }
    }

    public PayeeMiddleware(VaultTransport transport, PayeeConfig config) {
        this.transport = java.util.Objects.requireNonNull(transport, "transport");
        this.config = java.util.Objects.requireNonNull(config, "config");
        this.protocols = new PaymentProtocolFactory().create(config.protocols());
        this.stages = new PaymentStage(config.telemetryEnabled());
    }

    public A2aPayeeMiddleware a2a() {
        return new A2aPayeeMiddleware(this, protocols);
    }

    public PayeeConfig config() {
        return config;
    }

    public PaymentProtocol protocol(String name) {
        return protocols.get(name);
    }

    public java.util.List<String> credentialHeaderNames() {
        return protocols.credentialHeaderNames();
    }

    public java.util.List<String> merchantEvidenceHeaderNames() {
        return protocols.merchantEvidenceHeaderNames();
    }

    public JsonNode presentedCredential(String protocol, java.util.Map<String, String> headers) {
        protocols.get(protocol);
        ProtocolRegistry.McpCredential selected =
                protocols.presentedCredential(headers, config.maxBodyBytes());
        if (selected != null && !selected.protocol().equals(protocol)) {
            throw new IllegalArgumentException(
                    "payment credential protocol does not match the protected route");
        }
        return selected == null ? null : selected.value();
    }

    public JsonNode presentedMcpCredential(String protocol, JsonNode metadata) {
        ProtocolRegistry.McpCredential selected =
                protocols.presentedMcpCredential(metadata, config.maxBodyBytes());
        if (selected != null && !selected.protocol().equals(protocol)) {
            throw new IllegalArgumentException(
                    "MCP payment credential protocol does not match the protected route");
        }
        return selected == null ? null : selected.value();
    }

    public java.util.List<String> mcpRequestMetadataKeys() {
        return protocols.mcpRequestMetadataKeys();
    }

    public java.util.List<String> mcpRootRequestMetadataKeys() {
        return protocols.mcpRootRequestMetadataKeys();
    }

    public java.util.List<String> mcpReceiptMetadataKeys() {
        return protocols.mcpReceiptMetadataKeys();
    }

    public PaymentProtocol.McpPaymentRequired mcpPaymentRequired(
            PaymentChallenge challenge, boolean rejected) {
        PaymentProtocol adapter = protocols.get(challenge.protocol());
        return rejected
                ? adapter.mcpPaymentRejected(challenge, "AgentVault rejected the presented payment")
                : adapter.mcpPaymentRequired(challenge);
    }

    public PaymentProtocol.McpMetadata mcpReceipt(
            PaymentChallenge challenge, SettledIncomingPayment payment) {
        return protocols.get(payment.receipt().protocol()).mcpReceipt(challenge, payment);
    }

    public ProtocolRegistry.McpEvidence mcpMerchantEvidence(JsonNode metadata) {
        return protocols.mcpMerchantEvidence(metadata, config.maxBodyBytes());
    }

    public ProtocolRegistry.McpEvidence merchantEvidence(java.util.Map<String, String> headers) {
        return protocols.merchantEvidence(headers);
    }

    public StandardPayeeMiddleware standard() {
        return new StandardPayeeMiddleware(this);
    }

    public SpringInterceptorPayeeMiddleware spring(
            java.util.List<SpringInterceptorPayeeMiddleware.Route> routes) {
        return new SpringInterceptorPayeeMiddleware(this, routes, config.maxBodyBytes());
    }

    public PaymentChallenge challenge(PayeeOperation operation) {
        PaymentChallenge challenge =
                createChallenge(
                        new CreateChallengeRequest(operation.challengeContext(), operation));
        validateChallengeBinding(operation, challenge);
        return challenge;
    }

    public ProtectionOutcome protect(PayeeOperation operation) {
        return protect(
                operation,
                verification -> {
                    throw new IllegalStateException("payee requires a business execution callback");
                });
    }

    public ProtectionOutcome protect(PayeeOperation operation, Execution execute) {
        if (!config.telemetryEnabled()) return protectFlow(operation, execute);
        var span =
                GlobalOpenTelemetry.getTracer("agentvault.sdk")
                        .spanBuilder("agentvault.sdk.payee")
                        .setAttribute("protocol", operation.protocol())
                        .setAttribute("run_id", operation.runId())
                        .startSpan();
        try (var scope = span.makeCurrent()) {
            var result = protectFlow(operation, execute);
            span.setStatus(
                    result instanceof com.wl4g.agentvault.sdk.model.Payee.ExecutionFailed
                            ? StatusCode.ERROR
                            : StatusCode.OK);
            return result;
        } catch (RuntimeException error) {
            span.setAttribute("error.type", error.getClass().getSimpleName());
            span.setStatus(StatusCode.ERROR, "payment workflow failed");
            throw error;
        } finally {
            span.end();
        }
    }

    private ProtectionOutcome protectFlow(PayeeOperation operation, Execution execute) {
        event("agentvault.sdk.payee.intercepted", operation.runId(), null);
        PaymentChallenge challenge = challenge(operation);
        event(
                "agentvault.sdk.payee.challenge_created",
                operation.runId(),
                challenge.challengeHash());
        if (operation.credentialPayload() == null) return new PaymentRequired(challenge);
        String challengeHash = challenge.challengeHash();
        Base.required("challenge_hash", challengeHash);
        PaymentCredential credential =
                new PaymentCredential(
                        operation.protocol(),
                        challengeHash,
                        "untrusted",
                        operation.credentialPayload(),
                        null);
        PaymentVerification verification;
        try {
            verification =
                    stages.run(
                            "verify",
                            operation,
                            () -> {
                                var value =
                                        transport.post(
                                                "/api/v1/payee/verify",
                                                new VerifyPaymentRequest(
                                                        operation.challengeContext(),
                                                        challengeHash,
                                                        operation.requestHash(),
                                                        credential),
                                                PaymentVerification.class);
                                if (!value.valid()) throw new InvalidPaymentException(challenge);
                                if (value.verificationRef() == null
                                        || value.verificationRef().isBlank())
                                    throw new IllegalStateException(
                                            "valid verification omitted verification_ref");
                                validateVerificationBinding(operation, challenge, value);
                                return value;
                            });
        } catch (RuntimeException error) {
            stages.skip("execute", operation);
            stages.skip("settle", operation);
            throw error;
        }
        event("agentvault.sdk.payee.verified", operation.runId(), verification.intent().id());
        boolean accepted;
        try {
            accepted = stages.run("execute", operation, () -> execute.execute(verification));
        } catch (RuntimeException error) {
            stages.skip("settle", operation);
            throw new IllegalStateException("business execution failed", error);
        }
        if (!accepted) {
            stages.skip("settle", operation);
            return new com.wl4g.agentvault.sdk.model.Payee.ExecutionFailed(challenge);
        }
        event("agentvault.sdk.payee.executed", operation.runId(), verification.intent().id());
        SettledIncomingPayment payment =
                stages.run(
                        "settle",
                        operation,
                        () -> {
                            var value =
                                    transport.post(
                                            "/api/v1/payee/settle",
                                            new SettlePaymentRequest(
                                                    operation.settlementContext(),
                                                    verification.intent().id(),
                                                    verification.verificationRef()),
                                            SettledIncomingPayment.class);
                            validateSettlementBinding(operation, verification, value);
                            return value;
                        });
        event("agentvault.sdk.payee.settled", operation.runId(), payment.intent().id());
        return new Authorized(challenge, payment);
    }

    private static void event(String event, String runId, String evidence) {
        LOG.log(
                System.Logger.Level.INFO,
                "{0} run_id={1} evidence={2}",
                event,
                runId,
                evidence == null ? "" : evidence);
    }

    public PaymentPrice resolvePrice(ResolvePriceRequest request) {
        var body = new java.util.LinkedHashMap<String, Object>();
        body.put("scenario_id", request.scenarioId());
        body.put("resource", request.resource());
        if (request.protocol() != null) body.put("protocol", request.protocol());
        return transport.post("/api/v1/prices/resolve", body, PaymentPrice.class);
    }

    public PaymentReceipt getReceipt(String scenarioId, String intentId) {
        Base.required("scenario_id", scenarioId);
        Base.required("intent_id", intentId);
        return transport.get(
                "/api/v1/payments/"
                        + com.wl4g.agentvault.sdk.payer.PayerMiddleware.escape(intentId)
                        + "/receipt?scenario_id="
                        + com.wl4g.agentvault.sdk.payer.PayerMiddleware.escape(scenarioId),
                PaymentReceipt.class);
    }

    private PaymentChallenge createChallenge(CreateChallengeRequest request) {
        return transport.post("/api/v1/payee/challenges", request, PaymentChallenge.class);
    }

    private static void validateChallengeBinding(
            PayeeOperation operation, PaymentChallenge challenge) {
        if (!operation.scenarioId().equals(challenge.scenarioId())
                || !operation.priceId().equals(challenge.priceId())
                || !operation.resource().equals(challenge.resource())
                || !operation.protocol().equals(challenge.protocol())
                || challenge.asset() == null
                || challenge.asset().network().isBlank()
                || challenge.asset().asset().isBlank()
                || challenge.amount() == null
                || challenge.amount().isBlank()
                || challenge.recipient() == null
                || challenge.recipient().isBlank()
                || challenge.nonce() == null
                || challenge.nonce().isBlank()
                || challenge.challengeHash() == null
                || challenge.challengeHash().isBlank()) {
            throw new IllegalStateException(
                    "AgentVault challenge is not bound to the protected operation");
        }
    }

    private static void validateVerificationBinding(
            PayeeOperation operation,
            PaymentChallenge challenge,
            PaymentVerification verification) {
        var intent = verification.intent();
        if (intent == null
                || intent.direction() != Base.PaymentDirection.INBOUND
                || !operation.scenarioId().equals(intent.scenarioId())
                || !operation.priceId().equals(intent.priceId())
                || !operation.resource().equals(intent.resource())
                || !operation.protocol().equals(intent.protocol())
                || !challenge.challengeHash().equals(intent.challengeHash())
                || !operation.requestHash().equals(intent.requestHash())
                || !challenge.asset().equals(intent.asset())
                || !challenge.amount().equals(intent.amount())
                || !challenge.recipient().equals(intent.recipient())) {
            throw new IllegalStateException(
                    "AgentVault verification is not bound to the protected operation");
        }
    }

    private static void validateSettlementBinding(
            PayeeOperation operation,
            PaymentVerification verification,
            SettledIncomingPayment payment) {
        var verified = verification.intent();
        if (payment == null
                || payment.intent() == null
                || payment.receipt() == null
                || !verified.id().equals(payment.intent().id())
                || payment.intent().direction() != Base.PaymentDirection.INBOUND
                || !verified.scenarioId().equals(payment.intent().scenarioId())
                || !java.util.Objects.equals(verified.priceId(), payment.intent().priceId())
                || !verified.resource().equals(payment.intent().resource())
                || !verified.protocol().equals(payment.intent().protocol())
                || !java.util.Objects.equals(
                        verified.challengeHash(), payment.intent().challengeHash())
                || !verified.requestHash().equals(payment.intent().requestHash())
                || !verified.asset().equals(payment.intent().asset())
                || !verified.amount().equals(payment.intent().amount())
                || !verified.recipient().equals(payment.intent().recipient())
                || payment.intent().status() != Base.PaymentStatus.SETTLED
                || !payment.intent().id().equals(payment.receipt().intentId())
                || !operation.scenarioId().equals(payment.receipt().scenarioId())
                || payment.receipt().direction() != Base.PaymentDirection.INBOUND
                || !operation.protocol().equals(payment.receipt().protocol())
                || !payment.intent().asset().equals(payment.receipt().asset())
                || !payment.intent().recipient().equals(payment.receipt().recipient())
                || !payment.intent().amount().equals(payment.receipt().requestedAmount())
                || !payment.intent().settledAmount().equals(payment.receipt().settledAmount())
                || payment.receipt().status() != Base.PaymentStatus.SETTLED) {
            throw new IllegalStateException("invalid AgentVault settlement response");
        }
    }

    public static final class InvalidPaymentException extends SecurityException {
        private final PaymentChallenge challenge;

        public InvalidPaymentException(PaymentChallenge challenge) {
            super("AgentVault rejected the presented payment");
            this.challenge = java.util.Objects.requireNonNull(challenge, "challenge");
        }

        public PaymentChallenge challenge() {
            return challenge;
        }
    }
}
