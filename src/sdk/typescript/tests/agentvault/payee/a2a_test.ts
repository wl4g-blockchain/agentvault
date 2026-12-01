import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import type { AddressInfo } from "node:net";
import express from "express";
import { InMemoryTaskStore } from "@a2a-js/sdk/server";
import { Challenge, Credential, Mcp } from "mppx";
import { encodePaymentSignatureHeader } from "@x402/core/http";
import type { PaymentPayload } from "@x402/core/types";
import type { VaultTransport } from "../../../src/agentvault/sdk/transport/transport.js";
import { PayeeMiddleware } from "../../../src/agentvault/sdk/payee/payee.js";
import { PayerMiddleware } from "../../../src/agentvault/sdk/payer/payer.js";
import { PayerRequestContext } from "../../../src/agentvault/sdk/model/payer.js";

test("A2A both roles, both protocols retain native Task and business failure receipt", async () => {
  const carrier = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_a2a.json", import.meta.url),
      "utf8",
    ),
  );
  const fixture = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_mcp.json", import.meta.url),
      "utf8",
    ),
  );
  for (const protocol of ["x402", "mpp"] as const)
    for (const [failed, rejected] of [
      [false, false],
      [true, false],
      [false, true],
    ]) {
      if (rejected && protocol !== "x402") continue;
      const vault = new A2ATestVault(protocol, fixture.protocols[protocol]);
      vault.reject = rejected!;
      const store = new InMemoryTaskStore();
      await store.save({
        kind: "task",
        id: "task-1",
        contextId: "context-1",
        status: { state: "submitted" },
      });
      const app = express();
      let executions = 0;
      const middleware = new PayeeMiddleware(vault, {
        protocols: [protocol],
      }).express([
        {
          method: "POST",
          path: "/a2a",
          scenarioId: "scenario",
          priceId: "price",
          resource: "mcp://marketpulse/realtime",
          origin: "https://merchant.test",
          protocol,
          a2aTaskStore: store,
        },
      ]);
      app.post("/a2a", ...middleware.handlers(), async (req, res) => {
        assert.equal(vault.paths.at(-1), "/api/v1/payee/verify");
        assert.equal(vault.paths.includes("/api/v1/payee/settle"), false);
        executions++;
        assert.equal(req.headers.authorization, "Bearer application-token");
        const call = JSON.parse(req.body.toString());
        assert.equal(call.params.message.taskId, "task-1");
        assert.deepEqual(call.params.message.metadata, {
          "application.label": "keep",
        });
        const task = (await store.load("task-1"))!;
        task.status.state = "completed";
        res.json(
          failed
            ? {
                jsonrpc: "2.0",
                id: call.id,
                error: { code: -32603, message: "business failed" },
              }
            : {
                jsonrpc: "2.0",
                id: call.id,
                result: task,
              },
        );
      });
      const server = app.listen(0, "127.0.0.1");
      await new Promise<void>((resolve) => server.once("listening", resolve));
      vault.origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
      try {
        const payer = new PayerMiddleware(vault, {
          scenarioId: "scenario",
          protocols: [protocol],
        }).standard();
        const response = await payer.request(
          vault.origin + "/a2a",
          {
            method: "POST",
            headers: {
              authorization: "Bearer application-token",
              "content-type": "application/json",
            },
            body: JSON.stringify(carrier.request),
          },
          new PayerRequestContext("run-1"),
        );
        const result = (await response.json()) as any;
        assert.equal(response.status, 200, JSON.stringify(result));
        if (failed) {
          assert.equal(result.error.code, -32603);
          assert.equal(vault.paths.includes("/api/v1/payee/settle"), false);
        } else
          assert.equal(
            result.result.status.state,
            rejected ? "input-required" : "completed",
          );
        if (rejected)
          assert.equal(
            result.result.status.message.metadata["x402.payment.status"],
            "payment-failed",
          );
        assert.equal(executions, rejected ? 0 : 1);
        assert.equal(new Set(vault.requestHashes).size, 1);
        assert.equal(
          vault.paths.filter((path) => path.endsWith("outbound-response"))
            .length,
          rejected || failed ? 0 : 1,
        );
        assert.equal(
          (await store.load("task-1"))?.metadata?.["agentvault.payment.run_id"],
          "run-1",
        );
      } finally {
        await new Promise<void>((resolve, reject) =>
          server.close((error) => (error ? reject(error) : resolve())),
        );
      }
    }
});
class A2ATestVault implements VaultTransport {
  readonly paths: string[] = [];
  readonly requestHashes: string[] = [];
  reject = false;
  origin = "";
  outbound(status: string) {
    return {
      ...this.intent("request-1", "pending_settlement", "0"),
      id: "out-1",
      direction: "outbound",
      wallet_id: "wallet",
      policy_id: "policy",
      resource: this.origin + "/a2a",
      status,
      reservation_status: "reserved",
      reserved_amount: "1000",
    };
  }

  constructor(
    readonly protocol: "x402" | "mpp",
    readonly contract: {
      challenge_response: Record<string, unknown>;
      credential_meta: Record<string, unknown>;
    },
  ) {}

  async request<T>(
    _method: "GET" | "POST",
    path: string,
    body?: unknown,
  ): Promise<T> {
    this.paths.push(path);
    const wire = body as Record<string, unknown>;
    if (path === "/api/v1/payments/authorize") {
      const payload =
        this.contract.credential_meta[
          this.protocol === "x402" ? "x402/payment" : Mcp.credentialMetaKey
        ];
      return {
        authorization: { outcome: "authorized", intent_id: "out-1" },
        intent: this.outbound("signed"),
        credential: {
          protocol: this.protocol,
          challenge_hash: "challenge-1",
          credential_hash: "credential-1",
          payload,
          http: {
            bound_origin: this.origin,
            header_name:
              this.protocol === "x402"
                ? "Payment-Signature"
                : "Payment-Authorization",
            header_value:
              this.protocol === "x402"
                ? encodePaymentSignatureHeader(payload as PaymentPayload)
                : Credential.serialize(payload as Credential.Credential),
          },
        },
      } as T;
    }
    if (path === "/api/v1/payments/out-1/outbound-response")
      return {
        intent: this.outbound("pending_settlement"),
        accepted: true,
        replayed: false,
      } as T;
    if (path === "/api/v1/payee/challenges") {
      this.requestHashes.push(wire.request_hash as string);
      return this.challenge() as T;
    }
    if (path === "/api/v1/payee/verify") {
      const intent = this.intent(
        wire.request_hash as string,
        "pending_settlement",
        "0",
      );
      return {
        intent,
        valid: !this.reject,
        ...(!this.reject && { verification_ref: "verification-1" }),
      } as T;
    }
    if (path === "/api/v1/payee/settle") {
      return {
        intent: this.intent(this.requestHashes.at(-1)!, "settled", "1000"),
        receipt: {
          intent_id: "intent-1",
          scenario_id: "scenario",
          direction: "inbound",
          protocol: this.protocol,
          asset: this.asset(),
          recipient: `0x${"11".repeat(20)}`,
          payer: `0x${"33".repeat(20)}`,
          requested_amount: "1000",
          settled_amount: "1000",
          status: "settled",
          tx_hash: "0x1111",
          settlement_ref: "settlement-1",
          evidence_hash: "evidence-1",
          confirmed_at: 2_000_000_000,
        },
      } as T;
    }
    throw new Error(`unexpected AgentVault path: ${path}`);
  }

  private challenge() {
    if (this.protocol === "x402") {
      const response = this.contract.challenge_response as {
        result: { structuredContent: unknown };
      };
      return {
        ...this.challengeBase("nonce-1"),
        payload: { payment_required: response.result.structuredContent },
      };
    }
    const response = this.contract.challenge_response as {
      error: { data: { challenges: Challenge.Challenge[] } };
    };
    const challenge = Challenge.Schema.parse(response.error.data.challenges[0]);
    return {
      ...this.challengeBase(challenge.id),
      payload: {
        mcp_challenge: challenge,
        www_authenticate: Challenge.serialize(challenge),
      },
    };
  }

  private challengeBase(nonce: string) {
    return {
      scenario_id: "scenario",
      price_id: "price",
      resource: "mcp://marketpulse/realtime",
      protocol: this.protocol,
      asset: this.asset(),
      amount: "1000",
      recipient: `0x${"11".repeat(20)}`,
      nonce,
      challenge_hash: "challenge-1",
      expires_at: 2_000_000_060,
    };
  }

  private intent(
    requestHash: string,
    status: "pending_settlement" | "settled",
    settled: string,
  ) {
    return {
      id: "intent-1",
      scenario_id: "scenario",
      run_id: "run-1",
      price_id: "price",
      direction: "inbound",
      protocol: this.protocol,
      asset: this.asset(),
      recipient: `0x${"11".repeat(20)}`,
      amount: "1000",
      settled_amount: settled,
      resource: "mcp://marketpulse/realtime",
      challenge_hash: "challenge-1",
      request_hash: requestHash,
      status,
      reservation_status: "unreserved",
      reserved_amount: "0",
      created_at: 1,
      updated_at: 2,
    };
  }

  private asset() {
    return {
      network: "eip155:42431",
      asset: "USDC",
      decimals: 6,
      token_contract: `0x${"22".repeat(20)}`,
    };
  }
}

test("A2A ordinary task queries bypass payment context and Vault", async () => {
  const vault = new A2ATestVault("x402", {
    challenge_response: {},
    credential_meta: {},
  });
  const app = express();
  let executions = 0;
  const core = new PayeeMiddleware(vault, { protocols: ["x402"] });
  app.post(
    "/a2a",
    ...core
      .express([
        {
          method: "POST",
          path: "/a2a",
          scenarioId: "scenario",
          priceId: "price",
          resource: "feed",
          origin: "https://merchant.test",
          a2aTaskStore: new InMemoryTaskStore(),
        },
      ])
      .handlers(),
    (_req, res) => {
      executions++;
      res.json({ jsonrpc: "2.0", id: 7, result: {} });
    },
  );
  const server = app.listen(0, "127.0.0.1");
  await new Promise<void>((resolve) => server.once("listening", resolve));
  try {
    const response = await fetch(
      `http://127.0.0.1:${(server.address() as AddressInfo).port}/a2a`,
      {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 7,
          method: "tasks/get",
          params: { id: "task-1" },
        }),
      },
    );
    assert.equal(response.status, 200);
    assert.equal(executions, 1);
    assert.deepEqual(vault.paths, []);
  } finally {
    await new Promise<void>((resolve) => server.close(() => resolve()));
  }
});

test("A2A trusted payment snapshot is isolated from mutable host task storage", async () => {
  const contract = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_a2a.json", import.meta.url),
      "utf8",
    ),
  );
  const core = new PayeeMiddleware(
    new A2ATestVault("x402", { challenge_response: {}, credential_meta: {} }),
    { protocols: ["x402"] },
  );
  const store = new InMemoryTaskStore();
  await store.save(contract.protocols.x402.challenge_response.result);
  const call = (await core
    .a2a()
    .prepare(
      Buffer.from(JSON.stringify(contract.request)),
      {
        runId: "run-1",
        scenarioId: "scenario",
        priceId: "price",
        resource: "feed",
        origin: "https://merchant.test",
        protocol: "x402",
        requestHash: "request-1",
      },
      store,
      new Headers({ "x-a2a-extensions": contract.x402_extension }),
    ))!;
  const task = (await store.load("task-1"))!;
  task.status.message!.metadata!["x402.payment.error"] = "forged";
  assert.equal(
    call.task.status.message!.metadata!["x402.payment.error"],
    undefined,
  );
  await assert.rejects(
    core
      .a2a()
      .receipt(
        call,
        { jsonrpc: "2.0", id: contract.request.id, result: task },
        {} as Parameters<ReturnType<typeof core.a2a>["receipt"]>[2],
        { receipt: { protocol: "x402" } } as Parameters<
          ReturnType<typeof core.a2a>["receipt"]
        >[3],
      ),
    /changed payment metadata/,
  );
});

test("async A2A acceptance is replayed after settlement response loss", async () => {
  const { ApiError } = await import(
    "../../../src/agentvault/sdk/transport/transport.js"
  );
  const carrier = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_a2a.json", import.meta.url),
      "utf8",
    ),
  );
  const contract = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_mcp.json", import.meta.url),
      "utf8",
    ),
  ).protocols.x402;
  class UncertainVault extends A2ATestVault {
    submitted = 0;
    lost = false;
    override async request<T>(
      method: "GET" | "POST",
      path: string,
      body?: unknown,
    ): Promise<T> {
      if (path === "/api/v1/payee/settle") {
        if (!this.submitted) this.submitted = 1;
        if (!this.lost) {
          this.lost = true;
          this.paths.push(path);
          throw new ApiError(
            503,
            "SETTLEMENT_UNKNOWN",
            "settlement response lost",
          );
        }
      }
      return super.request<T>(method, path, body);
    }
  }
  for (const state of ["submitted", "working"] as const) {
    const vault = new UncertainVault("x402", contract),
      store = new InMemoryTaskStore();
    await store.save({
      kind: "task",
      id: "task-1",
      contextId: "context-1",
      status: { state: "submitted" },
    });
    const core = new PayeeMiddleware(vault, { protocols: ["x402"] });
    let accepted = 0;
    const app = express();
    app.post(
      "/a2a",
      ...core
        .express([
          {
            method: "POST",
            path: "/a2a",
            scenarioId: "scenario",
            priceId: "price",
            resource: "mcp://marketpulse/realtime",
            origin: "https://merchant.test",
            protocol: "x402",
            a2aTaskStore: store,
          },
        ])
        .handlers(),
      async (req, res) => {
        assert.ok(res.locals.agentvaultVerification);
        assert.equal(vault.submitted, 0);
        accepted++;
        const task = (await store.load("task-1"))!;
        task.status = { state };
        await store.save(task);
        res.json({
          jsonrpc: "2.0",
          id: JSON.parse(req.body.toString()).id,
          result: task,
        });
      },
    );
    const server = app.listen(0, "127.0.0.1");
    await new Promise<void>((resolve) => server.once("listening", resolve));
    vault.origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
    try {
      const payer = new PayerMiddleware(vault, {
        scenarioId: "scenario",
        protocols: ["x402"],
      }).standard();
      const send = () =>
        payer.request(
          vault.origin + "/a2a",
          {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify(carrier.request),
          },
          new PayerRequestContext("run-1"),
        );
      const first = await send();
      assert.equal(first.status, 503, await first.text());
      assert.equal(
        (await store.load("task-1"))?.metadata?.[
          "agentvault.payment.execution_accepted"
        ],
        true,
      );
      for (let attempt = 0; attempt < 2; attempt++) {
        const response = await send(),
          value = (await response.json()) as {
            result?: { status: { state: string } };
          };
        assert.equal(response.status, 200, JSON.stringify(value));
        assert.equal(value.result?.status.state, state);
      }
      assert.equal(accepted, 1);
      assert.equal(vault.submitted, 1);
      assert.equal(new Set(vault.requestHashes).size, 1);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
  }
});
