from __future__ import annotations

import asyncio
import hashlib
import json
import math
from opentelemetry import context as otel_context, trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Mapping, MutableMapping

from ..model import (
    PayeeOperation,
    PaymentChallenge,
    PaymentVerification,
    SettledIncomingPayment,
)
from ..protocol import PaymentProtocol
from ..transport import APIError
from a2a.server.tasks import TaskStore
from ..model.a2a import A2ACall
from .a2a import A2APaymentCall

from .payee import PayeeMiddleware, PaymentRejectedError

ASGIApp = Callable[
    [
        MutableMapping[str, Any],
        Callable[[], Awaitable[Mapping[str, Any]]],
        Callable[[Mapping[str, Any]], Awaitable[None]],
    ],
    Awaitable[None],
]


@dataclass(frozen=True)
class FastPayeeRoute:
    method: str
    path: str
    scenario_id: str
    price_id: str
    resource: str
    origin: str
    protocol: str = "x402"
    mcp_tool_name: str | None = None
    a2a_task_store: TaskStore | None = None

    @classmethod
    def mcp_tool(
        cls,
        path: str,
        tool: str,
        scenario_id: str,
        price_id: str,
        resource: str,
        origin: str,
    ) -> "FastPayeeRoute":
        return cls.mcp_tool_with_protocol(
            path, tool, scenario_id, price_id, resource, origin, "x402"
        )

    @classmethod
    def mcp_tool_with_protocol(
        cls,
        path: str,
        tool: str,
        scenario_id: str,
        price_id: str,
        resource: str,
        origin: str,
        protocol: str,
    ) -> "FastPayeeRoute":
        return cls(
            "POST", path, scenario_id, price_id, resource, origin, protocol, tool
        )


@dataclass(frozen=True)
class _McpCall:
    id: str | int
    credential: object | None
    canonical_body: bytes


class _InvalidPaidResponse(RuntimeError):
    pass


class FastPayeeMiddleware:
    """Pure ASGI middleware, directly compatible with FastAPI.add_middleware."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        middleware: PayeeMiddleware,
        routes: list[FastPayeeRoute],
        max_body_bytes: int = 1024 * 1024,
    ) -> None:
        if middleware is None or max_body_bytes <= 0:
            raise ValueError("payee middleware and body limit are required")
        self.app = app
        self.middleware = middleware
        if any(route.mcp_tool_name and route.a2a_task_store for route in routes):
            raise ValueError("MCP and A2A routes are mutually exclusive")
        self.routes = {(route.method.upper(), route.path): route for route in routes}
        self.max_body_bytes = max_body_bytes

    async def __call__(
        self,
        scope: MutableMapping[str, Any],
        receive: Callable[[], Awaitable[Mapping[str, Any]]],
        send: Callable[[Mapping[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        route = self.routes.get(
            (str(scope.get("method", "")).upper(), str(scope.get("path", "")))
        )
        if route is None:
            await self.app(scope, receive, send)
            return
        try:
            body = await self._read_body(receive)
        except ValueError as error:
            await self._error(send, 413, "REQUEST_TOO_LARGE", str(error))
            return
        try:
            headers = self._headers(scope.get("headers", []))
        except ValueError as error:
            await self._error(send, 400, "PAYMENT_INVALID", str(error))
            return
        try:
            if (
                route.a2a_task_store is not None
                and A2ACall.parse(body, self.max_body_bytes) is None
            ):
                await self.app(scope, self._body_receiver(body), send)
                return
            call = (
                self._mcp_call(body, route) if route.mcp_tool_name is not None else None
            )
        except ValueError as error:
            await self._error(send, 400, "PAYMENT_INVALID", str(error))
            return
        if route.mcp_tool_name is not None and call is None:
            await self.app(scope, self._body_receiver(body), send)
            return
        run_id = headers.get("x-run-id", "").strip()
        if not run_id:
            await self._error(
                send, 400, "PAYMENT_CONTEXT_REQUIRED", "x-run-id is required"
            )
            return
        try:
            operation = PayeeOperation(
                route.scenario_id,
                run_id,
                route.price_id,
                route.resource,
                route.origin,
                route.protocol,
                self._request_hash(route.method, route.path, body),
            )
            if route.a2a_task_store is not None:
                call = await self.middleware.a2a().prepare(
                    body,
                    operation,
                    route.a2a_task_store,
                    headers,
                    scope.get("state", {}).get("a2a_context"),
                )
                if call is None:
                    await self.app(scope, self._body_receiver(body), send)
                    return
            adapter = self.middleware.protocol(route.protocol)
            http_credential = self.middleware.presented_credential(
                route.protocol, headers
            )
            if call is not None and http_credential is not None:
                raise ValueError(
                    "MCP payment credentials must use protocol metadata, not HTTP headers"
                )
            credential = call.credential if call is not None else http_credential
            hash_body = call.canonical_body if call is not None else body
            operation = replace(
                operation,
                request_hash=self._request_hash(route.method, route.path, hash_body),
                credential_payload=credential,
            )
            captured: dict[str, Any] = {}
            loop = asyncio.get_running_loop()

            async def execute_business(verification):
                scope.setdefault("state", {})["agentvault_verification"] = verification
                if isinstance(call, A2APaymentCall):
                    replay = await self.middleware.a2a().executing(call, verification)
                    if replay is not None:
                        message = {
                            "jsonrpc": "2.0",
                            "id": call.id,
                            "result": replay.model_dump(
                                by_alias=True, exclude_none=True
                            ),
                        }
                        captured.update(
                            status=200,
                            headers=[(b"content-type", b"application/json")],
                            message=message,
                            body=json.dumps(message, separators=(",", ":")).encode(),
                        )
                        return (
                            replay.metadata.get("agentvault.payment.execution_accepted")
                            is True
                            or replay.status.state == "completed"
                        )
                return await self._capture_result(scope, hash_body, call, captured)

            def execute(verification):
                return asyncio.run_coroutine_threadsafe(
                    execute_business(verification), loop
                ).result()

            parent = (
                otel_context.get_current()
                if trace.get_current_span().get_span_context().is_valid
                else TraceContextTextMapPropagator().extract(headers)
            )

            def protect():
                token = otel_context.attach(parent)
                try:
                    return self.middleware.protect(operation, execute)
                finally:
                    otel_context.detach(token)

            outcome = await asyncio.to_thread(protect)
        except PaymentRejectedError as error:
            if call is not None:
                await self._send_mcp_challenge(send, call, error.challenge, True)
            else:
                await self._send_http_challenge(send, adapter, error.challenge)
            return
        except APIError as error:
            await self._error(send, error.status, error.code, str(error))
            return
        except ValueError as error:
            await self._error(send, 400, "PAYMENT_INVALID", str(error))
            return
        except Exception as error:
            await self._error(send, 502, "AGENTVAULT_UNAVAILABLE", str(error))
            return
        if outcome.outcome == "payment_required" and outcome.challenge is not None:
            if call is not None:
                await self._send_mcp_challenge(send, call, outcome.challenge, False)
            else:
                await self._send_http_challenge(send, adapter, outcome.challenge)
            return
        if outcome.outcome == "execution_failed":
            await self._release(send, captured)
            return
        payment = outcome.payment
        if outcome.outcome != "authorized" or payment is None:
            await self._error(
                send,
                502,
                "SETTLEMENT_INVALID",
                "AgentVault returned an invalid protection outcome",
            )
            return
        scope.setdefault("state", {})["agentvault_payment"] = payment
        try:
            if call is not None:
                message = captured["message"]
                if isinstance(call, A2APaymentCall):
                    message = await self.middleware.a2a().receipt(
                        call, message, outcome.challenge, payment
                    )
                else:
                    receipt = self.middleware.mcp_receipt(outcome.challenge, payment)
                    message["result"].setdefault("_meta", {})[
                        receipt.key
                    ] = receipt.value
                captured["body"] = json.dumps(message, separators=(",", ":")).encode()
            else:
                receipt = adapter.receipt(payment)
                captured["headers"].extend(
                    (key.lower().encode("ascii"), value.encode("ascii"))
                    for key, value in receipt.headers.items()
                )
            if len(captured["body"]) > self.max_body_bytes:
                raise ValueError("paid response exceeds configured limit")
            await self._release(send, captured)
        except (TypeError, ValueError) as error:
            await self._error(send, 502, "SETTLEMENT_EVIDENCE_INVALID", str(error))
            return
        PayeeMiddleware._event(
            "agentvault.sdk.payee.resource_released",
            run_id=run_id,
            intent_id=payment.intent.id,
        )

    def _mcp_call(self, body: bytes, route: FastPayeeRoute) -> _McpCall | None:
        try:
            message = json.loads(body)
        except (UnicodeDecodeError, ValueError):
            return None
        if (
            not isinstance(message, dict)
            or message.get("jsonrpc") != "2.0"
            or message.get("method") != "tools/call"
            or not isinstance(message.get("params"), dict)
            or message["params"].get("name") != route.mcp_tool_name
        ):
            return None
        call_id = message.get("id")
        if (
            not isinstance(call_id, (str, int, float))
            or isinstance(call_id, bool)
            or (isinstance(call_id, float) and not math.isfinite(call_id))
        ):
            raise ValueError(
                "paid MCP tools/call requires a string or numeric JSON-RPC id"
            )
        nested_meta = message["params"].get("_meta", {})
        if not isinstance(nested_meta, dict):
            raise ValueError("MCP params._meta must be an object")
        meta = dict(nested_meta)
        root_meta = message.get("_meta", {})
        if not isinstance(root_meta, dict):
            raise ValueError("JSON-RPC root _meta must be an object")
        for key in self.middleware.mcp_root_request_metadata_keys():
            if key in root_meta:
                if key in meta:
                    raise ValueError("duplicate MCP payment credential metadata")
                meta[key] = root_meta[key]
        credential = self.middleware.presented_mcp_credential(route.protocol, meta)
        for key in self.middleware.mcp_request_metadata_keys():
            nested_meta.pop(key, None)
        if nested_meta:
            message["params"]["_meta"] = nested_meta
        else:
            message["params"].pop("_meta", None)
        for key in self.middleware.mcp_root_request_metadata_keys():
            root_meta.pop(key, None)
        if "_meta" in message and not root_meta:
            message.pop("_meta")
        canonical = json.dumps(message, separators=(",", ":"), sort_keys=True).encode()
        return _McpCall(call_id, credential, canonical)

    async def _send_http_challenge(
        self,
        send: Callable[[Mapping[str, Any]], Awaitable[None]],
        adapter: PaymentProtocol,
        challenge: PaymentChallenge,
    ) -> None:
        try:
            wire = adapter.challenge(challenge)
            headers = [
                (name.lower().encode("ascii"), value.encode("ascii"))
                for name, value in wire.headers.items()
            ]
            headers.extend(
                [
                    (
                        b"content-type",
                        (wire.content_type or "application/json").encode("ascii"),
                    ),
                    (b"payment-protocol", challenge.protocol.encode("ascii")),
                    (b"payment-expires-at", str(challenge.expires_at).encode("ascii")),
                ]
            )
        except (UnicodeError, ValueError) as error:
            await self._error(send, 502, "CHALLENGE_INVALID", str(error))
            return
        await send({"type": "http.response.start", "status": 402, "headers": headers})
        await send({"type": "http.response.body", "body": wire.body})

    async def _send_mcp_challenge(
        self,
        send: Callable[[Mapping[str, Any]], Awaitable[None]],
        call: _McpCall,
        challenge: PaymentChallenge,
        rejected: bool,
    ) -> None:
        try:
            wire = (
                await self.middleware.a2a().challenge(call, challenge, rejected)
                if isinstance(call, A2APaymentCall)
                else self.middleware.mcp_payment_required(challenge, rejected)
            )
            message: dict[str, object] = {"jsonrpc": "2.0", "id": call.id}
            if wire.result is not None:
                message["result"] = wire.result
            elif wire.error is not None:
                message["error"] = wire.error
            else:
                raise ValueError("protocol returned no MCP challenge")
            body = json.dumps(message, separators=(",", ":")).encode()
            if len(body) > self.max_body_bytes:
                raise ValueError("MCP payment challenge exceeds configured limit")
        except (TypeError, ValueError) as error:
            await self._error(send, 502, "CHALLENGE_INVALID", str(error))
            return
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"payment-protocol", challenge.protocol.encode("ascii")),
                    (b"payment-expires-at", str(challenge.expires_at).encode("ascii")),
                    *(
                        [
                            (
                                b"x-a2a-extensions",
                                self.middleware.protocol(challenge.protocol)
                                .a2a_extension()
                                .encode("ascii"),
                            )
                        ]
                        if isinstance(call, A2APaymentCall)
                        and self.middleware.protocol(challenge.protocol).a2a_extension()
                        else []
                    ),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def _capture_result(self, scope, body, call, captured) -> bool:
        events = []
        size = 0

        async def capture(event):
            nonlocal size
            if event.get("type") == "http.response.body":
                chunk = event.get("body", b"")
                if not isinstance(chunk, bytes):
                    raise ValueError("handler returned an invalid response body")
                size += len(chunk)
                if size > self.max_body_bytes or (
                    call is not None and event.get("more_body") is True
                ):
                    raise ValueError("paid response must be bounded and non-streaming")
            events.append(event)

        await self.app(scope, self._body_receiver(body), capture)
        starts = [
            event for event in events if event.get("type") == "http.response.start"
        ]
        bodies = [
            event for event in events if event.get("type") == "http.response.body"
        ]
        if len(starts) != 1 or not bodies or bodies[-1].get("more_body") is True:
            raise ValueError("handler returned an incomplete response")
        headers = list(starts[0].get("headers", []))
        normalized = self._headers(headers)
        if any(
            name.lower() in normalized
            for name in self.middleware.merchant_evidence_header_names()
        ):
            raise ValueError("handler attempted to supply settlement evidence")
        captured.update(
            status=int(starts[0]["status"]),
            headers=headers,
            body=b"".join(event.get("body", b"") for event in bodies),
        )
        accepted = 200 <= captured["status"] < 300
        if call is None:
            return accepted
        if normalized.get("content-encoding", "identity") != "identity":
            raise ValueError("paid message response must be unencoded")
        if (
            not normalized.get("content-type", "")
            .lower()
            .startswith("application/json")
        ):
            raise ValueError("paid message response must be application/json")
        message = A2ACall.response(json.loads(captured["body"]), call.id)
        captured["message"] = message
        if isinstance(call, A2APaymentCall):
            return await self.middleware.a2a().accepted(call, message) and accepted
        if (
            self.middleware.mcp_merchant_evidence(message.get("_meta", {}))[1]
            is not None
        ):
            raise ValueError("handler supplied root payment metadata")
        if "error" in message:
            return False
        result = message["result"]
        if not isinstance(result, dict):
            raise ValueError("paid MCP response requires a result object")
        if (
            self.middleware.mcp_merchant_evidence(result.get("_meta", {}))[1]
            is not None
        ):
            raise ValueError("handler attempted to supply settlement metadata")
        if "isError" in result and type(result["isError"]) is not bool:
            raise ValueError("invalid MCP execution result")
        return accepted and result.get("isError") is not True

    @staticmethod
    async def _release(send, captured):
        headers = [
            (key, value)
            for key, value in captured["headers"]
            if bytes(key).lower() != b"content-length"
        ]
        await send(
            {
                "type": "http.response.start",
                "status": captured["status"],
                "headers": headers,
            }
        )
        await send({"type": "http.response.body", "body": captured["body"]})

    def _headers(self, raw: object) -> dict[str, str]:
        result: dict[str, str] = {}
        payment_headers = {
            name.lower() for name in self.middleware.credential_header_names()
        }
        for name, value in raw if isinstance(raw, list) else []:
            decoded_name = bytes(name).decode("latin-1").lower()
            if decoded_name in result and decoded_name in payment_headers:
                raise ValueError(
                    f"duplicate payment request header is not allowed: {decoded_name}"
                )
            result[decoded_name] = bytes(value).decode("latin-1")
        return result

    async def _read_body(
        self,
        receive: Callable[[], Awaitable[Mapping[str, Any]]],
    ) -> bytes:
        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                continue
            chunk = message.get("body", b"")
            if not isinstance(chunk, bytes):
                raise ValueError("invalid ASGI request body")
            body.extend(chunk)
            if len(body) > self.max_body_bytes:
                raise ValueError("protected request body exceeds configured limit")
            if not message.get("more_body", False):
                return bytes(body)

    @staticmethod
    def _body_receiver(
        body: bytes,
    ) -> Callable[[], Awaitable[Mapping[str, Any]]]:
        delivered = False

        async def receive() -> Mapping[str, Any]:
            nonlocal delivered
            if delivered:
                return {"type": "http.request", "body": b"", "more_body": False}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        return receive

    @staticmethod
    def _request_hash(method: str, path: str, body: bytes) -> str:
        digest = hashlib.sha256()
        digest.update(b"agentvault.payee.http.v1\0")
        digest.update(method.upper().encode())
        digest.update(b"\0")
        digest.update(path.encode())
        digest.update(b"\0")
        digest.update(body)
        return digest.hexdigest()

    @staticmethod
    async def _error(
        send: Callable[[Mapping[str, Any]], Awaitable[None]],
        status: int,
        code: str,
        message: str,
    ) -> None:
        body = json.dumps(
            {"error": {"code": code, "message": message}}, separators=(",", ":")
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    def verified_payment(scope: Mapping[str, Any]) -> PaymentVerification | None:
        value = scope.get("state", {}).get("agentvault_verification")
        return value if isinstance(value, PaymentVerification) else None

    @staticmethod
    def settled_payment(scope: Mapping[str, Any]) -> SettledIncomingPayment | None:
        state = scope.get("state")
        value = state.get("agentvault_payment") if isinstance(state, dict) else None
        return value if isinstance(value, SettledIncomingPayment) else None
