import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { PayerMiddleware } from "../../../src/agentvault/sdk/payer/payer.js";
import { PayerRequestContext } from "../../../src/agentvault/sdk/model/payer.js";

test("A2A extension acknowledgement is mandatory before Vault authorization", async () => {
  const fixture = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_a2a.json", import.meta.url),
      "utf8",
    ),
  );
  const core = new PayerMiddleware(
    {
      async request() {
        throw new Error("Vault must not be called");
      },
    },
    { scenarioId: "scenario" },
  );
  await assert.rejects(
    core
      .a2a()
      .authorize(
        {
          method: "POST",
          url: "https://merchant.test/a2a",
          origin: "https://merchant.test",
          headers: new Headers(),
          body: Buffer.from(JSON.stringify(fixture.request)),
          followRedirects: false,
        },
        fixture.protocols.x402.challenge_response,
        new PayerRequestContext("run-1"),
        new Headers(),
      ),
    /acknowledged/,
  );
  assert.equal(
    core.a2a().extensions(fixture.x402_extension),
    fixture.x402_extension,
  );
});

test("A2A payment failure preserves reservation and rejects conflicting HTTP evidence", async () => {
  const contract = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_a2a.json", import.meta.url),
      "utf8",
    ),
  );
  const core = new PayerMiddleware(
    {
      async request() {
        throw new Error("failed payment must not be reported as settled");
      },
    },
    { scenarioId: "scenario" },
  );
  const { A2ACall } = await import("../../../src/agentvault/sdk/model/a2a.js");
  const call = A2ACall.parse(
    Buffer.from(JSON.stringify(contract.request)),
    65536,
  )!;
  const response = structuredClone(contract.protocols.x402.settled_response);
  response.result.status.message.metadata = {
    "x402.payment.status": "payment-failed",
    "x402.payment.receipts": [contract.failed_receipt],
  };
  const payment = { credential: { protocol: "x402" } } as Parameters<
    ReturnType<typeof core.a2a>["report"]
  >[1];
  await core
    .a2a()
    .report(
      new PayerRequestContext("run-1"),
      payment,
      call,
      response,
      new Headers(),
    );
  await assert.rejects(
    core
      .a2a()
      .report(
        new PayerRequestContext("run-1"),
        payment,
        call,
        response,
        new Headers({ "payment-response": "conflict" }),
      ),
    /conflicts/,
  );
});
