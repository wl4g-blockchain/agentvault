import asyncio
import copy
import json
import unittest
from pathlib import Path

import httpx
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Task, TaskState, TaskStatus, MessageSendParams
from agentvault.sdk.config import PayeeConfig, PayerConfig
from agentvault.sdk.model import PayeeOperation, PayerRequestContext
from agentvault.sdk.payee.fast import FastPayeeRoute, FastPayeeMiddleware
from agentvault.sdk.payee.payee import PayeeMiddleware
from agentvault.sdk.payer.payer import PayerMiddleware
from tests.agentvault.payee.fast_test import _McpPayeeTransport
from tests.agentvault.payer.standard_test import _McpTransport


class _A2ATransport(_McpTransport):
    def _intent(self, status):
        value = super()._intent(status)
        value["resource"] = "https://merchant.test/a2a"
        return value


class A2APayeeMiddlewareTest(unittest.IsolatedAsyncioTestCase):
    async def test_both_roles_native_tasks_bearer_and_receipt_after_business_error(
        self,
    ):
        root = Path(__file__).resolve().parents[4] / "tests"
        carrier = json.loads((root / "payment_protocol_a2a.json").read_text())
        protocols = json.loads((root / "payment_protocol_mcp.json").read_text())[
            "protocols"
        ]
        for protocol in protocols:
            for failure, rejected in ((False, False), (True, False), (False, True)):
                if rejected and protocol != "x402":
                    continue
                with self.subTest(protocol=protocol, failure=failure):
                    store = InMemoryTaskStore()
                    await store.save(
                        Task(
                            id="task-1",
                            context_id="context-1",
                            status=TaskStatus(state="submitted"),
                        )
                    )
                    transport = _McpPayeeTransport(protocol, protocols[protocol])
                    transport.reject = rejected
                    payee = PayeeMiddleware(
                        transport, PayeeConfig(protocols=(protocol,))
                    )
                    payer_transport = _A2ATransport(protocol, protocols[protocol])
                    payer = PayerMiddleware(
                        payer_transport, PayerConfig("scenario", protocols=(protocol,))
                    )
                    calls = []

                    async def app(scope, receive, send):
                        message = json.loads((await receive())["body"])
                        params = MessageSendParams.model_validate(message["params"])
                        self.assertEqual(params.message.task_id, "task-1")
                        self.assertEqual(
                            params.message.metadata, {"application.label": "keep"}
                        )
                        self.assertEqual(
                            dict(scope["headers"])[b"authorization"],
                            b"Bearer application-token",
                        )
                        self.assertEqual(transport.calls[-1][0], "/api/v1/payee/verify")
                        self.assertNotIn(
                            "/api/v1/payee/settle",
                            [path for path, _ in transport.calls],
                        )
                        calls.append(message)
                        task = await store.get(params.message.task_id)
                        if failure:
                            response = {
                                "jsonrpc": "2.0",
                                "id": message["id"],
                                "error": {"code": -32603, "message": "business failed"},
                            }
                        else:
                            task.status.state = TaskState.completed
                            response = {
                                "jsonrpc": "2.0",
                                "id": message["id"],
                                "result": task.model_dump(
                                    by_alias=True, exclude_none=True
                                ),
                            }
                        await send(
                            {
                                "type": "http.response.start",
                                "status": 200,
                                "headers": [(b"content-type", b"application/json")],
                            }
                        )
                        await send(
                            {
                                "type": "http.response.body",
                                "body": json.dumps(response).encode(),
                            }
                        )

                    protected = payee.fast(
                        app,
                        [
                            FastPayeeRoute(
                                "POST",
                                "/a2a",
                                "scenario",
                                "price",
                                "mcp://marketpulse/realtime",
                                "https://marketpulse.example",
                                protocol,
                                a2a_task_store=store,
                            )
                        ],
                    )
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(protected)
                    ) as http:
                        client = payer.standard(client=http)
                        result = await client.post(
                            "https://merchant.test/a2a",
                            operation=PayerRequestContext("run-1"),
                            headers={"authorization": "Bearer application-token"},
                            json=copy.deepcopy(carrier["request"]),
                        )
                    self.assertEqual(result.status_code, 200, result.text)
                    if failure:
                        self.assertEqual(result.json()["error"]["code"], -32603)
                        self.assertNotIn(
                            "/api/v1/payee/settle",
                            [path for path, _ in transport.calls],
                        )
                    else:
                        self.assertEqual(
                            result.json()["result"]["status"]["state"],
                            "input-required" if rejected else "completed",
                        )
                    if rejected:
                        self.assertEqual(
                            result.json()["result"]["status"]["message"]["metadata"][
                                "x402.payment.status"
                            ],
                            "payment-failed",
                        )
                    self.assertEqual(len(calls), 0 if rejected else 1)
                    self.assertEqual(len(set(transport.request_hashes)), 1)
                    self.assertEqual(
                        len(payer_transport.calls), 1 if rejected or failure else 2
                    )
                    stored = await store.get("task-1")
                    self.assertEqual(
                        stored.metadata["agentvault.payment.run_id"], "run-1"
                    )
                    self.assertEqual(stored.context_id, "context-1")
                    if not rejected and not failure:
                        report = payer_transport.calls[-1][2]
                        self.assertEqual(report.get("protocol", "x402"), protocol)

    async def test_existing_task_rejects_another_payment_run(self):
        root = Path(__file__).resolve().parents[4] / "tests"
        carrier = json.loads((root / "payment_protocol_a2a.json").read_text())
        protocol = json.loads((root / "payment_protocol_mcp.json").read_text())[
            "protocols"
        ]["x402"]
        store = InMemoryTaskStore()
        await store.save(
            Task(
                id="task-1",
                context_id="context-1",
                status=TaskStatus(state="submitted"),
                metadata={"agentvault.payment.run_id": "other-run"},
            )
        )
        core = PayeeMiddleware(_McpPayeeTransport("x402", protocol), PayeeConfig())
        operation = PayeeOperation(
            "scenario",
            "run-1",
            "price",
            "feed",
            "https://merchant.test",
            "x402",
            "request-hash",
        )
        with self.assertRaisesRegex(ValueError, "payment scope"):
            await core.a2a().prepare(
                json.dumps(carrier["request"]).encode(),
                operation,
                store,
                {"x-a2a-extensions": carrier["x402_extension"]},
            )

    async def test_a2a_ordinary_task_queries_bypass_payment_context_and_vault(self):
        transport = _McpPayeeTransport("x402", {})
        core = PayeeMiddleware(transport, PayeeConfig())
        calls = []

        async def app(scope, receive, send):
            calls.append(json.loads((await receive())["body"]))
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {
                    "type": "http.response.body",
                    "body": b'{"jsonrpc":"2.0","id":7,"result":{}}',
                }
            )

        protected = core.fast(
            app,
            [
                FastPayeeRoute(
                    "POST",
                    "/a2a",
                    "scenario",
                    "price",
                    "feed",
                    "https://merchant.test",
                    "x402",
                    a2a_task_store=InMemoryTaskStore(),
                )
            ],
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(protected)
        ) as client:
            response = await client.post(
                "https://merchant.test/a2a",
                json={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tasks/get",
                    "params": {"id": "task-1"},
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(calls), 1)
        self.assertEqual(transport.calls, [])

    async def test_async_acceptance_is_replayed_after_settlement_response_loss(self):
        from agentvault.sdk.transport import APIError

        root = Path(__file__).resolve().parents[4] / "tests"
        carrier = json.loads((root / "payment_protocol_a2a.json").read_text())
        contract = json.loads((root / "payment_protocol_mcp.json").read_text())[
            "protocols"
        ]["x402"]

        class UncertainTransport(_McpPayeeTransport):
            submitted = 0
            lost = False

            def request(self, method, path, body=None):
                if path == "/api/v1/payee/settle":
                    if not self.submitted:
                        self.submitted = 1
                    if not self.lost:
                        self.lost = True
                        self.calls.append((path, body))
                        raise APIError(
                            503, "SETTLEMENT_UNKNOWN", "settlement response lost"
                        )
                return super().request(method, path, body)

        for state in (TaskState.submitted, TaskState.working):
            with self.subTest(state=state):
                store = InMemoryTaskStore()
                await store.save(
                    Task(
                        id="task-1",
                        context_id="context-1",
                        status=TaskStatus(state="submitted"),
                    )
                )
                backend = UncertainTransport("x402", contract)
                core = PayeeMiddleware(backend, PayeeConfig(protocols=("x402",)))
                payer_backend = _A2ATransport("x402", contract)
                payer = PayerMiddleware(
                    payer_backend, PayerConfig("scenario", protocols=("x402",))
                )
                accepted = []

                async def app(scope, receive, send):
                    self.assertIsNotNone(FastPayeeMiddleware.verified_payment(scope))
                    self.assertEqual(backend.submitted, 0)
                    accepted.append("enqueue")
                    task = await store.get("task-1")
                    task.status = TaskStatus(state=state)
                    await store.save(task)
                    call = json.loads((await receive())["body"])
                    response = {
                        "jsonrpc": "2.0",
                        "id": call["id"],
                        "result": task.model_dump(by_alias=True, exclude_none=True),
                    }
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 200,
                            "headers": [(b"content-type", b"application/json")],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": json.dumps(response).encode(),
                        }
                    )

                protected = core.fast(
                    app,
                    [
                        FastPayeeRoute(
                            "POST",
                            "/a2a",
                            "scenario",
                            "price",
                            "mcp://marketpulse/realtime",
                            "https://marketpulse.example",
                            "x402",
                            a2a_task_store=store,
                        )
                    ],
                )
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(protected)
                ) as http:
                    client = payer.standard(client=http)
                    first = await client.post(
                        "https://merchant.test/a2a",
                        json=copy.deepcopy(carrier["request"]),
                        operation=PayerRequestContext("run-1"),
                    )
                    self.assertEqual(first.status_code, 503, first.text)
                    checkpoint = await store.get("task-1")
                    self.assertTrue(
                        checkpoint.metadata["agentvault.payment.execution_accepted"]
                    )
                    for _ in range(2):
                        response = await client.post(
                            "https://merchant.test/a2a",
                            json=copy.deepcopy(carrier["request"]),
                            operation=PayerRequestContext("run-1"),
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(
                            response.json()["result"]["status"]["state"], state
                        )
                self.assertEqual(accepted, ["enqueue"])
                self.assertEqual(backend.submitted, 1)
                self.assertEqual(len(set(backend.request_hashes)), 1)
