package com.wl4g.agentvault.sdk.payee;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.wl4g.agentvault.sdk.model.A2a;
import com.wl4g.agentvault.sdk.model.Base.PaymentChallenge;
import com.wl4g.agentvault.sdk.model.Payee.Authorized;
import com.wl4g.agentvault.sdk.model.Payee.PayeeOperation;
import com.wl4g.agentvault.sdk.model.Payee.PaymentRequired;
import com.wl4g.agentvault.sdk.model.Payee.ProtectionOutcome;
import com.wl4g.agentvault.sdk.payee.PayeeMiddleware.InvalidPaymentException;
import com.wl4g.agentvault.sdk.protocol.PaymentProtocol;
import com.wl4g.agentvault.sdk.transport.VaultTransport.ApiException;

import io.a2a.server.tasks.TaskStore;

import jakarta.servlet.FilterChain;
import jakarta.servlet.ReadListener;
import jakarta.servlet.ServletException;
import jakarta.servlet.ServletInputStream;
import jakarta.servlet.ServletOutputStream;
import jakarta.servlet.WriteListener;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletRequestWrapper;
import jakarta.servlet.http.HttpServletResponse;
import jakarta.servlet.http.HttpServletResponseWrapper;

import org.springframework.web.filter.OncePerRequestFilter;

import java.io.BufferedReader;
import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** Spring Servlet payee adapter; register once as a Filter bean. */
public final class SpringInterceptorPayeeMiddleware extends OncePerRequestFilter {
    private static final System.Logger LOG = System.getLogger("com.wl4g.agentvault.sdk");
    public static final String PAYMENT_ATTRIBUTE =
            SpringInterceptorPayeeMiddleware.class.getName() + ".PAYMENT";
    public static final String VERIFICATION_ATTRIBUTE = "agentvault.verified_payment";
    private static final ObjectMapper JSON = A2a.JSON;

    public record Route(
            String method,
            String path,
            String scenarioId,
            String priceId,
            String resource,
            String origin,
            String protocol,
            String mcpTool,
            TaskStore a2aTaskStore) {
        public Route(
                String method,
                String path,
                String scenarioId,
                String priceId,
                String resource,
                String origin,
                String protocol,
                String mcpTool) {
            this(method, path, scenarioId, priceId, resource, origin, protocol, mcpTool, null);
        }

        public Route {
            if (mcpTool != null && a2aTaskStore != null)
                throw new IllegalArgumentException("MCP/A2A routes are mutually exclusive");
        }

        public static Route a2a(
                String path,
                String scenarioId,
                String priceId,
                String resource,
                String origin,
                String protocol,
                TaskStore store) {
            return new Route(
                    "POST",
                    path,
                    scenarioId,
                    priceId,
                    resource,
                    origin,
                    protocol,
                    null,
                    java.util.Objects.requireNonNull(store));
        }

        public static Route mcpTool(
                String path,
                String tool,
                String scenarioId,
                String priceId,
                String resource,
                String origin) {
            return mcpToolWithProtocol(path, tool, scenarioId, priceId, resource, origin, "x402");
        }

        public static Route mcpToolWithProtocol(
                String path,
                String tool,
                String scenarioId,
                String priceId,
                String resource,
                String origin,
                String protocol) {
            return new Route("POST", path, scenarioId, priceId, resource, origin, protocol, tool);
        }
    }

    private record McpCall(
            JsonNode id, ObjectNode metadata, byte[] canonicalBody, A2aPayeeMiddleware.Call a2a) {
        private McpCall(JsonNode id, ObjectNode metadata, byte[] canonicalBody) {
            this(id, metadata, canonicalBody, null);
        }

        @Override
        public byte[] canonicalBody() {
            return canonicalBody.clone();
        }
    }

    private final PayeeMiddleware core;
    private final List<Route> routes;
    private final int maxBodyBytes;

    public SpringInterceptorPayeeMiddleware(
            PayeeMiddleware core, List<Route> routes, int maxBodyBytes) {
        this.core = java.util.Objects.requireNonNull(core, "core");
        this.routes = List.copyOf(routes);
        if (maxBodyBytes <= 0) throw new IllegalArgumentException("maxBodyBytes must be positive");
        this.maxBodyBytes = maxBodyBytes;
    }

    @Override
    protected void doFilterInternal(
            HttpServletRequest request, HttpServletResponse response, FilterChain chain)
            throws ServletException, IOException {
        Route route =
                routes.stream()
                        .filter(
                                value ->
                                        value.method().equalsIgnoreCase(request.getMethod())
                                                && value.path().equals(request.getRequestURI()))
                        .findFirst()
                        .orElse(null);
        if (route == null) {
            chain.doFilter(request, response);
            return;
        }
        McpCall call = null;
        try {
            byte[] body = request.getInputStream().readNBytes(maxBodyBytes + 1);
            if (body.length > maxBodyBytes) {
                error(response, 413, "REQUEST_TOO_LARGE", "protected body exceeds limit");
                return;
            }
            var replayable = new ReplayableRequest(request, body);
            call = route.mcpTool() == null ? null : mcpCall(body, route.mcpTool());
            if (route.mcpTool() != null && call == null) {
                chain.doFilter(replayable, response);
                return;
            }
            if (call != null) {
                replayable = new ReplayableRequest(request, call.canonicalBody());
            }
            if (route.a2aTaskStore() != null
                    && com.wl4g.agentvault.sdk.model.A2a.parse(body, maxBodyBytes) == null) {
                chain.doFilter(replayable, response);
                return;
            }
            var requestHeaders = headers(request);
            String runId = request.getHeader("x-run-id");
            if (runId == null || runId.isBlank()) {
                error(response, 400, "PAYMENT_CONTEXT_REQUIRED", "x-run-id is required");
                return;
            }
            if (route.a2aTaskStore() != null) {
                var a2a =
                        core.a2a()
                                .prepare(
                                        body,
                                        runId,
                                        route.scenarioId(),
                                        route.priceId(),
                                        route.protocol(),
                                        route.a2aTaskStore(),
                                        requestHeaders);
                if (a2a == null) {
                    chain.doFilter(replayable, response);
                    return;
                }
                call = new McpCall(a2a.id(), null, a2a.canonicalBody(), a2a);
                replayable = new ReplayableRequest(request, call.canonicalBody());
            }
            PaymentProtocol protocol = core.protocol(route.protocol());
            JsonNode httpCredential = core.presentedCredential(route.protocol(), requestHeaders);
            if (call != null && httpCredential != null) {
                throw new IllegalArgumentException(
                        "MCP payment credentials must use protocol metadata, not HTTP headers");
            }
            JsonNode credential =
                    call == null
                            ? httpCredential
                            : call.a2a() != null
                                    ? call.a2a().credential()
                                    : core.presentedMcpCredential(
                                            route.protocol(), call.metadata());
            byte[] requestBody = call == null ? body : call.canonicalBody();
            var businessRequest = replayable;
            var businessCall = call;
            var buffered = new BufferedResponse(response, maxBodyBytes);
            var parent = io.opentelemetry.context.Context.current();
            if (!io.opentelemetry.api.trace.Span.current().getSpanContext().isValid()) {
                parent =
                        io.opentelemetry.api.trace.propagation.W3CTraceContextPropagator
                                .getInstance()
                                .extract(
                                        parent,
                                        requestHeaders,
                                        new io.opentelemetry.context.propagation.TextMapGetter<
                                                Map<String, String>>() {
                                            public Iterable<String> keys(
                                                    Map<String, String> carrier) {
                                                return carrier.keySet();
                                            }

                                            public String get(
                                                    Map<String, String> carrier, String key) {
                                                return carrier.entrySet().stream()
                                                        .filter(
                                                                item ->
                                                                        item.getKey()
                                                                                .equalsIgnoreCase(
                                                                                        key))
                                                        .map(Map.Entry::getValue)
                                                        .findFirst()
                                                        .orElse(null);
                                            }
                                        });
            }
            ProtectionOutcome outcome;
            try (var parentScope = parent.makeCurrent()) {
                outcome =
                        core.protect(
                                new PayeeOperation(
                                        route.scenarioId(),
                                        runId,
                                        route.priceId(),
                                        route.resource(),
                                        route.origin(),
                                        route.protocol(),
                                        hash(
                                                request.getMethod(),
                                                request.getRequestURI(),
                                                requestBody),
                                        credential),
                                verification -> {
                                    businessRequest.setAttribute(
                                            VERIFICATION_ATTRIBUTE, verification);
                                    var current = businessCall;
                                    if (current != null && current.a2a() != null)
                                        core.a2a().executing(current.a2a(), verification);
                                    if (current != null && current.a2a() != null) {
                                        var task = current.a2a().task();
                                        var meta = task.getMetadata();
                                        var state =
                                                JSON.valueToTree(task).at("/status/state").asText();
                                        if (meta.get("agentvault.payment.execution_hash") != null
                                                && (Boolean.TRUE.equals(
                                                                meta.get(
                                                                        "agentvault.payment.execution_accepted"))
                                                        || List.of(
                                                                        "completed",
                                                                        "failed",
                                                                        "canceled",
                                                                        "rejected")
                                                                .contains(state))) {
                                            buffered.setContentType("application/json");
                                            var replay = JSON.createObjectNode();
                                            replay.put("jsonrpc", "2.0");
                                            replay.set("id", current.id());
                                            replay.set("result", JSON.valueToTree(task));
                                            JSON.writeValue(buffered.getOutputStream(), replay);
                                            return Boolean.TRUE.equals(
                                                            meta.get(
                                                                    "agentvault.payment.execution_accepted"))
                                                    || state.equals("completed");
                                        }
                                    }
                                    chain.doFilter(businessRequest, buffered);
                                    return buffered.accepted(businessCall, core);
                                });
            }
            if (outcome instanceof PaymentRequired required) {
                if (call == null) sendHttpChallenge(response, protocol, required.challenge());
                else sendMcpChallenge(response, call, required.challenge(), false);
                return;
            }
            if (outcome instanceof com.wl4g.agentvault.sdk.model.Payee.ExecutionFailed) {
                buffered.commit(buffered.bytes());
                return;
            }
            Authorized authorized = (Authorized) outcome;
            replayable.setAttribute(PAYMENT_ATTRIBUTE, authorized.payment());
            if (call == null) {
                protocol.receipt(authorized.payment()).headers().forEach(buffered::setHeader);
                buffered.commit(buffered.bytes());
            } else {
                var message =
                        com.wl4g.agentvault.sdk.model.A2a.response(
                                JSON.readTree(buffered.bytes()), call.id());
                if (call.a2a() != null)
                    message =
                            core.a2a()
                                    .receipt(
                                            call.a2a(),
                                            message,
                                            authorized.challenge(),
                                            authorized.payment());
                else {
                    var result = com.wl4g.agentvault.sdk.model.A2a.object(message.get("result"));
                    if (!result.hasNonNull("_meta")) result.putObject("_meta");
                    var receipt = core.mcpReceipt(authorized.challenge(), authorized.payment());
                    com.wl4g.agentvault.sdk.model.A2a.object(result.get("_meta"))
                            .set(receipt.key(), receipt.value());
                }
                buffered.commit(JSON.writeValueAsBytes(message));
            }
            if (response.getStatus() >= 200 && response.getStatus() < 300) {
                LOG.log(
                        System.Logger.Level.INFO,
                        "agentvault.sdk.payee.resource_released run_id={0} intent_id={1}",
                        runId,
                        authorized.payment().intent().id());
            }
        } catch (InvalidPaymentException error) {
            if (call == null) {
                sendHttpChallenge(
                        response, core.protocol(error.challenge().protocol()), error.challenge());
            } else {
                sendMcpChallenge(response, call, error.challenge(), true);
            }
        } catch (ApiException error) {
            error(response, error.status(), error.code(), error.getMessage());
        } catch (IllegalArgumentException error) {
            error(response, 400, "PAYMENT_INVALID", error.getMessage());
        } catch (SecurityException error) {
            error(response, 402, "PAYMENT_INVALID", error.getMessage());
        } catch (RuntimeException error) {
            error(response, 502, "AGENTVAULT_UNAVAILABLE", error.getMessage());
        }
    }

    private void sendHttpChallenge(
            HttpServletResponse response, PaymentProtocol protocol, PaymentChallenge challenge)
            throws IOException {
        PaymentProtocol.HttpResponse wire = protocol.challenge(challenge);
        response.reset();
        response.setStatus(402);
        response.setContentType(
                wire.contentType() == null ? "application/json" : wire.contentType());
        response.setHeader("payment-protocol", challenge.protocol());
        response.setHeader("payment-expires-at", Long.toString(challenge.expiresAt()));
        wire.headers().forEach(response::setHeader);
        response.getOutputStream().write(wire.body());
    }

    private void sendMcpChallenge(
            HttpServletResponse response,
            McpCall call,
            PaymentChallenge challenge,
            boolean rejected)
            throws IOException {
        PaymentProtocol.McpPaymentRequired wire =
                call.a2a() == null
                        ? core.mcpPaymentRequired(challenge, rejected)
                        : core.a2a().challenge(call.a2a(), challenge, rejected);
        ObjectNode envelope = JSON.createObjectNode();
        envelope.put("jsonrpc", "2.0");
        envelope.set("id", call.id());
        if (wire.result() != null) envelope.set("result", wire.result());
        else envelope.set("error", wire.error());
        byte[] body = JSON.writeValueAsBytes(envelope);
        if (body.length > maxBodyBytes) {
            throw new IllegalArgumentException("MCP payment challenge exceeds configured limit");
        }
        response.reset();
        response.setStatus(200);
        response.setContentType("application/json");
        if (call.a2a() != null && !core.a2a().extension(challenge.protocol()).isEmpty())
            response.setHeader("x-a2a-extensions", core.a2a().extension(challenge.protocol()));
        response.setHeader("payment-protocol", challenge.protocol());
        response.setHeader("payment-expires-at", Long.toString(challenge.expiresAt()));
        response.setContentLength(body.length);
        response.getOutputStream().write(body);
    }

    private McpCall mcpCall(byte[] body, String expected) {
        try {
            JsonNode value = JSON.readTree(body);
            if (value == null
                    || !value.isObject()
                    || !"2.0".equals(value.path("jsonrpc").asText())
                    || !"tools/call".equals(value.path("method").asText())
                    || !value.path("params").isObject()
                    || !expected.equals(value.path("params").path("name").asText())) return null;
            if (!(value.path("id").isTextual() || value.path("id").isNumber())) {
                throw new IllegalArgumentException(
                        "paid MCP tools/call requires a string or numeric JSON-RPC id");
            }
            JsonNode existing = value.path("params").get("_meta");
            if (existing != null && !existing.isObject()) {
                throw new IllegalArgumentException("MCP params._meta must be an object");
            }
            ObjectNode metadata =
                    existing == null ? JSON.createObjectNode() : ((ObjectNode) existing).deepCopy();
            JsonNode rootExisting = value.get("_meta");
            if (rootExisting != null && !rootExisting.isObject()) {
                throw new IllegalArgumentException("JSON-RPC root _meta must be an object");
            }
            if (rootExisting != null) {
                for (String key : core.mcpRootRequestMetadataKeys()) {
                    if (!rootExisting.has(key)) continue;
                    if (metadata.has(key)) {
                        throw new IllegalArgumentException(
                                "duplicate MCP payment credential metadata");
                    }
                    metadata.set(key, rootExisting.get(key));
                }
            }
            ObjectNode canonical = ((ObjectNode) value).deepCopy();
            ObjectNode canonicalParams = (ObjectNode) canonical.path("params");
            JsonNode canonicalMetaValue = canonicalParams.get("_meta");
            if (canonicalMetaValue != null) {
                ObjectNode canonicalMeta = (ObjectNode) canonicalMetaValue;
                core.mcpRequestMetadataKeys().forEach(canonicalMeta::remove);
                if (canonicalMeta.isEmpty()) canonicalParams.remove("_meta");
            }
            JsonNode canonicalRootValue = canonical.get("_meta");
            if (canonicalRootValue != null) {
                ObjectNode canonicalRoot = (ObjectNode) canonicalRootValue;
                core.mcpRootRequestMetadataKeys().forEach(canonicalRoot::remove);
                if (canonicalRoot.isEmpty()) canonical.remove("_meta");
            }
            return new McpCall(
                    value.get("id"),
                    metadata,
                    canonicalJson(canonical).getBytes(StandardCharsets.UTF_8));
        } catch (IOException error) {
            return null;
        }
    }

    private java.util.Map<String, String> headers(HttpServletRequest request) {
        var headers = new LinkedHashMap<String, String>();
        var paymentHeaders = core.credentialHeaderNames();
        java.util.Collections.list(request.getHeaderNames())
                .forEach(
                        name -> {
                            var values = java.util.Collections.list(request.getHeaders(name));
                            if (paymentHeaders.stream().anyMatch(name::equalsIgnoreCase)
                                    && values.size() != 1) {
                                throw new IllegalArgumentException(
                                        "duplicate payment request header is not allowed: " + name);
                            }
                            headers.put(name, String.join(", ", values));
                        });
        return headers;
    }

    private static String hash(String method, String path, byte[] body) {
        try {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            digest.update("agentvault.payee.http.v1\0".getBytes(StandardCharsets.UTF_8));
            digest.update(
                    method.toUpperCase(java.util.Locale.ROOT).getBytes(StandardCharsets.UTF_8));
            digest.update((byte) 0);
            digest.update(path.getBytes(StandardCharsets.UTF_8));
            digest.update((byte) 0);
            digest.update(body);
            return java.util.HexFormat.of().formatHex(digest.digest());
        } catch (java.security.NoSuchAlgorithmException error) {
            throw new IllegalStateException(error);
        }
    }

    private static String canonicalJson(JsonNode value) {
        try {
            if (value.isObject()) {
                var fields = new ArrayList<java.util.Map.Entry<String, JsonNode>>();
                value.fields().forEachRemaining(fields::add);
                fields.sort(Comparator.comparing(java.util.Map.Entry::getKey));
                var result = new StringBuilder("{");
                for (int index = 0; index < fields.size(); index++) {
                    if (index > 0) result.append(',');
                    var field = fields.get(index);
                    result.append(JSON.writeValueAsString(field.getKey()))
                            .append(':')
                            .append(canonicalJson(field.getValue()));
                }
                return result.append('}').toString();
            }
            if (value.isArray()) {
                var result = new StringBuilder("[");
                for (int index = 0; index < value.size(); index++) {
                    if (index > 0) result.append(',');
                    result.append(canonicalJson(value.get(index)));
                }
                return result.append(']').toString();
            }
            return JSON.writeValueAsString(value);
        } catch (JsonProcessingException error) {
            throw new IllegalArgumentException("MCP message contains an invalid JSON value", error);
        }
    }

    private static void error(HttpServletResponse response, int status, String code, String message)
            throws IOException {
        if (response.isCommitted())
            throw new IOException("cannot replace a committed payment response");
        response.reset();
        response.setStatus(status);
        response.setContentType("application/json");
        JSON.writeValue(
                response.getOutputStream(),
                java.util.Map.of(
                        "error",
                        java.util.Map.of(
                                "code", code, "message", message == null ? code : message)));
    }

    private static final class BufferedResponse extends HttpServletResponseWrapper {
        private final int limit;
        private final ByteArrayOutputStream body = new ByteArrayOutputStream();
        private final java.util.Map<String, java.util.List<String>> headers =
                new java.util.TreeMap<>(String.CASE_INSENSITIVE_ORDER);
        private ServletOutputStream stream;
        private PrintWriter writer;
        private int status = 200;
        private String encoding = StandardCharsets.UTF_8.name();

        BufferedResponse(HttpServletResponse response, int limit) {
            super(response);
            this.limit = limit;
            response.getHeaderNames()
                    .forEach(
                            key ->
                                    headers.put(
                                            key,
                                            new java.util.ArrayList<>(response.getHeaders(key))));
        }

        @Override
        public void setStatus(int value) {
            status = value;
        }

        @Override
        public int getStatus() {
            return status;
        }

        @Override
        public boolean isCommitted() {
            return false;
        }

        @Override
        public void setHeader(String key, String value) {
            if (value == null) headers.remove(key);
            else headers.put(key, new java.util.ArrayList<>(java.util.List.of(value)));
        }

        @Override
        public void addHeader(String key, String value) {
            headers.computeIfAbsent(key, k -> new java.util.ArrayList<>()).add(value);
        }

        @Override
        public String getHeader(String key) {
            var values = headers.get(key);
            return values == null || values.isEmpty() ? null : values.get(0);
        }

        @Override
        public java.util.Collection<String> getHeaders(String key) {
            return java.util.List.copyOf(headers.getOrDefault(key, java.util.List.of()));
        }

        @Override
        public java.util.Collection<String> getHeaderNames() {
            return java.util.Set.copyOf(headers.keySet());
        }

        @Override
        public boolean containsHeader(String key) {
            return headers.containsKey(key);
        }

        @Override
        public void setContentType(String value) {
            setHeader("Content-Type", value);
        }

        @Override
        public String getContentType() {
            return getHeader("Content-Type");
        }

        @Override
        public void setCharacterEncoding(String value) {
            encoding = value;
        }

        @Override
        public String getCharacterEncoding() {
            return encoding;
        }

        @Override
        public void setContentLength(int value) {
            setContentLengthLong(value);
        }

        @Override
        public void setContentLengthLong(long value) {
            setHeader("Content-Length", Long.toString(value));
        }

        @Override
        public void sendError(int value) throws IOException {
            sendError(value, null);
        }

        @Override
        public void sendError(int value, String message) throws IOException {
            resetBuffer();
            status = value;
            if (message != null) getWriter().write(message);
        }

        @Override
        public void sendRedirect(String location) {
            resetBuffer();
            status = 302;
            setHeader("Location", location);
        }

        @Override
        public void resetBuffer() {
            body.reset();
        }

        @Override
        public void reset() {
            resetBuffer();
            headers.clear();
            status = 200;
        }

        @Override
        public void flushBuffer() {
            if (writer != null) writer.flush();
        }

        @Override
        public ServletOutputStream getOutputStream() {
            if (writer != null) throw new IllegalStateException("getWriter was already called");
            return outputStream();
        }

        private ServletOutputStream outputStream() {
            if (stream == null)
                stream =
                        new ServletOutputStream() {
                            @Override
                            public boolean isReady() {
                                return true;
                            }

                            @Override
                            public void setWriteListener(WriteListener listener) {
                                throw new UnsupportedOperationException(
                                        "paid response must be buffered");
                            }

                            @Override
                            public void write(int value) throws IOException {
                                ensure(1);
                                body.write(value);
                            }

                            @Override
                            public void write(byte[] value, int offset, int length)
                                    throws IOException {
                                ensure(length);
                                body.write(value, offset, length);
                            }

                            private void ensure(int length) throws IOException {
                                if ((long) body.size() + length > limit)
                                    throw new IOException("paid response exceeds configured limit");
                            }
                        };
            return stream;
        }

        @Override
        public PrintWriter getWriter() throws IOException {
            if (stream != null && writer == null)
                throw new IllegalStateException("getOutputStream was already called");
            if (writer == null)
                writer = new PrintWriter(new OutputStreamWriter(outputStream(), encoding), false);
            return writer;
        }

        byte[] bytes() throws IOException {
            if (writer != null) {
                writer.flush();
                if (writer.checkError())
                    throw new IOException("business response could not be buffered");
            }
            return body.toByteArray();
        }

        boolean accepted(McpCall call, PayeeMiddleware core) throws IOException {
            if (core.merchantEvidenceHeaderNames().stream().anyMatch(this::containsHeader))
                throw new IllegalArgumentException("handler supplied payment headers");
            boolean accepted = status >= 200 && status < 300;
            if (call == null) return accepted;
            if (getHeader("Content-Encoding") != null
                    && !getHeader("Content-Encoding").equals("identity"))
                throw new IllegalArgumentException("paid message response must be unencoded");
            if (getContentType() == null
                    || !getContentType()
                            .toLowerCase(java.util.Locale.ROOT)
                            .startsWith("application/json"))
                throw new IllegalArgumentException("message response must be application/json");
            var message =
                    com.wl4g.agentvault.sdk.model.A2a.response(JSON.readTree(bytes()), call.id());
            if (call.a2a() != null) return core.a2a().accepted(call.a2a(), message) && accepted;
            if (core.mcpMerchantEvidence(
                            message.has("_meta") ? message.get("_meta") : JSON.createObjectNode())
                    != null)
                throw new IllegalArgumentException("handler supplied root payment metadata");
            if (message.has("error")) return false;
            var result = com.wl4g.agentvault.sdk.model.A2a.object(message.get("result"));
            var meta = result.hasNonNull("_meta") ? result.get("_meta") : JSON.createObjectNode();
            if (core.mcpMerchantEvidence(meta) != null)
                throw new IllegalArgumentException("handler supplied payment metadata");
            if (result.has("isError") && !result.get("isError").isBoolean())
                throw new IllegalArgumentException("invalid MCP execution result");
            return accepted && !result.path("isError").asBoolean(false);
        }

        void commit(byte[] value) throws IOException {
            if (value.length > limit)
                throw new IOException("paid response exceeds configured limit");
            var response = (HttpServletResponse) getResponse();
            response.reset();
            response.setStatus(status);
            headers.forEach(
                    (key, values) -> {
                        if (!key.equalsIgnoreCase("Content-Length"))
                            values.forEach(item -> response.addHeader(key, item));
                    });
            response.setContentLength(value.length);
            response.getOutputStream().write(value);
        }
    }

    private static final class ReplayableRequest extends HttpServletRequestWrapper {
        private final byte[] body;

        private ReplayableRequest(HttpServletRequest request, byte[] body) {
            super(request);
            this.body = body.clone();
        }

        @Override
        public int getContentLength() {
            return body.length;
        }

        @Override
        public long getContentLengthLong() {
            return body.length;
        }

        @Override
        public BufferedReader getReader() {
            return new BufferedReader(
                    new InputStreamReader(getInputStream(), StandardCharsets.UTF_8));
        }

        @Override
        public ServletInputStream getInputStream() {
            ByteArrayInputStream input = new ByteArrayInputStream(body);
            return new ServletInputStream() {
                @Override
                public boolean isFinished() {
                    return input.available() == 0;
                }

                @Override
                public boolean isReady() {
                    return true;
                }

                @Override
                public void setReadListener(ReadListener listener) {
                    throw new UnsupportedOperationException("async body reads are unsupported");
                }

                @Override
                public int read() {
                    return input.read();
                }
            };
        }
    }
}
