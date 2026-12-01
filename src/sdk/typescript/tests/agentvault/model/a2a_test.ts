import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import { A2ACall } from "../../../src/agentvault/sdk/model/a2a.js";
import { PaymentProtocolFactory } from "../../../src/agentvault/sdk/protocol/adapter.js";

test("A2A shared native contract, Cartesian matrix and unsupported carriers", () => {
  const fixture = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_a2a.json", import.meta.url),
      "utf8",
    ),
  );
  const registry = new PaymentProtocolFactory().create(["x402", "mpp"]);
  const expected = new Set(
    ["http"].flatMap((t) =>
      ["x402", "mpp"].flatMap((p) =>
        ["payer", "payee"].map((r) => `${t}/${p}/${r}`),
      ),
    ),
  );
  assert.equal(fixture.matrix.length, 4);
  assert.deepEqual(
    new Set(
      fixture.matrix.map(
        (row: any) => `${row.transport}/${row.protocol}/${row.role}`,
      ),
    ),
    expected,
  );
  for (const [name, value] of Object.entries(fixture.protocols)) {
    const contract = value as any;
    assert.equal(
      registry.a2aChallenge(contract.challenge_response, 65536)?.[0].name,
      name,
    );
    const request = structuredClone(contract.credential_request);
    const call = A2ACall.parse(Buffer.from(JSON.stringify(request)), 65536)!;
    assert.equal(call.params().message.taskId, "task-1");
    assert.equal(registry.a2aCredential(request, 65536)[0], name);
    assert.equal(
      registry.a2aEvidence(contract.settled_response, 65536)[0],
      name,
    );
    registry.a2aStripCredentials(request);
    assert.equal(registry.a2aCredential(request, 65536)[1], undefined);
    assert.deepEqual(request.params.message.metadata, {
      "application.label": "keep",
    });
    assert.throws(() =>
      call.bindTask({
        ...A2ACall.task(contract.settled_response),
        contextId: "wrong",
      }),
    );
  }
  for (const method of [
    "message/stream",
    "SendMessage",
    "SendStreamingMessage",
  ])
    assert.throws(() =>
      A2ACall.parse(
        Buffer.from(JSON.stringify({ ...fixture.request, method })),
        65536,
      ),
    );
  const combined = structuredClone(fixture.protocols.x402.credential_request);
  combined._meta = fixture.protocols.mpp.credential_request._meta;
  assert.throws(() => registry.a2aCredential(combined, 65536));
  const embedded = structuredClone(fixture.protocols.x402.challenge_response);
  delete embedded.result.status.message.metadata["x402.payment.required"];
  assert.throws(() => registry.a2aChallenge(embedded, 65536));
});

test("A2A receipt history preserves failures, deduplicates retries and rejects ambiguity", () => {
  const contract = JSON.parse(
    readFileSync(
      new URL("../../../../tests/payment_protocol_a2a.json", import.meta.url),
      "utf8",
    ),
  );
  const adapter = new PaymentProtocolFactory().create(["x402"]).a2a("x402");
  const response = structuredClone(contract.protocols.x402.settled_response);
  const meta = response.result.status.message.metadata;
  const success = meta["x402.payment.receipts"][0];
  meta["x402.payment.receipts"] = [contract.failed_receipt, success, success];
  assert.ok(adapter.a2aEvidence(response, 65536));
  meta["x402.payment.receipts"].push({ ...success, transaction: "0x2222" });
  assert.throws(() => adapter.a2aEvidence(response, 65536));
  meta["x402.payment.status"] = "payment-failed";
  meta["x402.payment.receipts"] = [contract.failed_receipt];
  assert.equal(adapter.a2aEvidence(response, 65536), undefined);
  meta["x402.payment.receipts"] = [
    { ...contract.failed_receipt, errorReason: "" },
  ];
  assert.throws(() => adapter.a2aEvidence(response, 65536));
});
