import assert from "node:assert/strict";
import test from "node:test";
import type { VaultTransport } from "../../../src/agentvault/sdk/transport/transport.js";
import {
  InvalidPaymentError,
  PayeeMiddleware,
} from "../../../src/agentvault/sdk/payee/payee.js";

test("PayeeMiddleware creates a challenge when no credential is present", async () => {
  const transport: VaultTransport = {
    async request<T>(_method, path): Promise<T> {
      assert.equal(path, "/api/v1/payee/challenges");
      return {
        scenario_id: "scenario-1",
        price_id: "price-1",
        resource: "mcp://marketpulse/realtime",
        protocol: "x402",
        asset: { network: "eip155:1", asset: "USDC", decimals: 6 },
        amount: "100",
        recipient: "recipient-1",
        nonce: "nonce-1",
        challenge_hash: "challenge-1",
        payload: {},
        expires_at: 1,
      } as T;
    },
  };
  const outcome = await new PayeeMiddleware(transport).protect({
    scenarioId: "scenario-1",
    runId: "run-1",
    priceId: "price-1",
    resource: "mcp://marketpulse/realtime",
    origin: "https://marketpulse.test",
    protocol: "x402",
    requestHash: "request-hash",
  });
  assert.equal(outcome.outcome, "payment_required");
});

test("PayeeMiddleware rejects invalid payment before settlement", async () => {
  const paths: string[] = [];
  const transport: VaultTransport = {
    async request<T>(_method, path): Promise<T> {
      paths.push(path);
      if (path === "/api/v1/payee/challenges") {
        return {
          scenario_id: "scenario",
          price_id: "price",
          resource: "mcp://marketpulse/realtime",
          protocol: "x402",
          asset: { network: "eip155:31337", asset: "USDC", decimals: 6 },
          amount: "1000",
          recipient: "0x1",
          nonce: "nonce",
          challenge_hash: "challenge",
          expires_at: 1,
          payload: { payment_required: {} },
        } as T;
      }
      if (path === "/api/v1/payee/verify") {
        return {
          intent: {
            id: "intent",
            scenario_id: "scenario",
            run_id: "run",
            price_id: "price",
            direction: "inbound",
            protocol: "x402",
            asset: { network: "eip155:31337", asset: "USDC", decimals: 6 },
            recipient: "0x1",
            amount: "1000",
            settled_amount: "0",
            resource: "mcp://marketpulse/realtime",
            challenge_hash: "challenge",
            request_hash: "request-hash",
            status: "pending_settlement",
            reservation_status: "reserved",
            reserved_amount: "1000",
            created_at: 1,
            updated_at: 1,
          },
          valid: false,
        } as T;
      }
      throw new Error(
        `unexpected Vault call after invalid verification: ${path}`,
      );
    },
  };
  await assert.rejects(
    () =>
      new PayeeMiddleware(transport).protect({
        scenarioId: "scenario",
        runId: "run",
        priceId: "price",
        resource: "mcp://marketpulse/realtime",
        origin: "https://marketpulse.example",
        protocol: "x402",
        requestHash: "request-hash",
        credentialPayload: { signature: "present" },
      }),
    InvalidPaymentError,
  );
  assert.deepEqual(paths, ["/api/v1/payee/challenges", "/api/v1/payee/verify"]);
});

test("verify execute settle export spans and Prometheus metrics for every outcome", async () => {
  const { readFileSync } = await import("node:fs");
  const { createServer } = await import("node:http");
  const { context, trace, metrics } = await import("@opentelemetry/api");
  const { AsyncHooksContextManager } = await import(
    "@opentelemetry/context-async-hooks"
  );
  const {
    MeterProvider,
    PeriodicExportingMetricReader,
    InMemoryMetricExporter,
  } = await import("@opentelemetry/sdk-metrics");
  const { BasicTracerProvider, SimpleSpanProcessor, InMemorySpanExporter } =
    await import("@opentelemetry/sdk-trace-base");
  const { PrometheusExporter } = await import(
    "@opentelemetry/exporter-prometheus"
  );
  const contract = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_a2a.json", import.meta.url),
      "utf8",
    ),
  ).execution;
  for (const [mode, outcomes] of Object.entries(contract.outcomes)) {
    const order: string[] = [];
    const transport: VaultTransport = {
      async request<T>(_method, path): Promise<T> {
        if (path.endsWith("/challenges"))
          return structuredClone(contract.challenge) as T;
        const phase = path.split("/").at(-1)!;
        order.push(phase);
        if (phase === "verify")
          return {
            ...structuredClone(contract.verification),
            valid: mode !== "verification_rejected",
          } as T;
        if (mode === "settlement_unknown")
          throw new Error("settlement response lost");
        return structuredClone(contract.settlement) as T;
      },
    };
    const spans = new InMemorySpanExporter();
    const tracer = new BasicTracerProvider({
      spanProcessors: [new SimpleSpanProcessor(spans)],
    });
    const memory = new InMemoryMetricExporter();
    const prometheus = new PrometheusExporter({ preventServerStart: true });
    const meter = new MeterProvider({
      readers: [
        prometheus,
        new PeriodicExportingMetricReader({
          exporter: memory,
          exportIntervalMillis: 60000,
        }),
      ],
    });
    context.setGlobalContextManager(new AsyncHooksContextManager().enable());
    trace.setGlobalTracerProvider(tracer);
    metrics.setGlobalMeterProvider(meter);
    const server = createServer((request, response) =>
      prometheus.getMetricsRequestHandler(request, response),
    );
    server.listen(0, "127.0.0.1");
    await new Promise<void>((resolve) => server.once("listening", resolve));
    try {
      const core = new PayeeMiddleware(transport);
      const invoke = () =>
        core.protect(
          {
            scenarioId: "scenario",
            runId: "run-1",
            priceId: "price",
            resource: "https://merchant.test/a2a",
            origin: "https://merchant.test",
            protocol: "x402",
            requestHash: "request-1",
            credentialPayload: { signature: "present" },
          },
          (verification) => {
            assert.deepEqual(order, ["verify"]);
            assert.equal(verification.intent.id, "intent-1");
            order.push("execute");
            if (mode === "execution_exception")
              throw new Error("sensitive execution detail");
            return mode !== "execution_failed";
          },
        );
      if (
        [
          "verification_rejected",
          "execution_exception",
          "settlement_unknown",
        ].includes(mode)
      )
        await assert.rejects(invoke);
      else
        assert.equal(
          (await invoke()).outcome,
          mode === "execution_failed" ? "execution_failed" : "authorized",
        );
      const expected =
        mode === "verification_rejected"
          ? ["verify"]
          : mode.startsWith("execution_")
            ? ["verify", "execute"]
            : ["verify", "execute", "settle"];
      assert.deepEqual(order, expected);
      await meter.forceFlush();
      const collected = memory
        .getMetrics()
        .at(-1)!
        .scopeMetrics.flatMap((scope) => scope.metrics);
      const operations = collected.find(
        (metric) => metric.descriptor.name === contract.metrics.operations,
      )!;
      assert.deepEqual(
        Object.fromEntries(
          operations.dataPoints.map((point) => [
            point.attributes.phase,
            point.attributes.outcome,
          ]),
        ),
        Object.fromEntries(
          contract.stages.map((phase: string, index: number) => [
            phase,
            (outcomes as string[])[index],
          ]),
        ),
      );
      for (const point of operations.dataPoints) {
        assert.equal(point.value, 1);
        assert.deepEqual(Object.keys(point.attributes).sort(), [
          "outcome",
          "phase",
          "protocol",
        ]);
      }
      const active = collected.find(
        (metric) => metric.descriptor.name === contract.metrics.active,
      )!;
      assert.ok(active.dataPoints.every((point) => point.value === 0));
      const completed = spans.getFinishedSpans();
      assert.deepEqual(
        completed
          .filter((span) => span.attributes.phase)
          .map((span) => span.attributes.phase),
        expected,
      );
      assert.equal(
        new Set(completed.map((span) => span.spanContext().traceId)).size,
        1,
      );
      assert.equal(
        JSON.stringify(
          completed.map((span) => [span.attributes, span.events, span.status]),
        ).includes("sensitive execution detail"),
        false,
      );
      const port = (server.address() as import("node:net").AddressInfo).port;
      const text = await (
        await fetch(`http://127.0.0.1:${port}/metrics`)
      ).text();
      assert.ok(text.includes("agentvault_sdk_payee_stage_operations"));
      assert.ok(text.includes("agentvault_sdk_payee_stage_duration"));
      assert.equal(text.includes("run-1"), false);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
      await meter.shutdown();
      await tracer.shutdown();
      metrics.disable();
      trace.disable();
      context.disable();
    }
  }
});
