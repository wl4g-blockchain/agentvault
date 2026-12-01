from __future__ import annotations
import json
import logging
import secrets
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode
import httpx
from typing import Any, Mapping
from ..config import HttpConfig
from .transport import APIError

_LOG = logging.getLogger("agentvault.sdk.transport.http")


class HttpVaultTransport:
    def __init__(self, config: HttpConfig) -> None:
        self.config = config
        self._client = httpx.Client(timeout=config.timeout, follow_redirects=False)

    def __repr__(self) -> str:
        return f"HttpVaultTransport(config={self.config!r})"

    def request(
        self, method: str, path: str, body: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        parent = trace.get_current_span().get_span_context()
        with trace.get_tracer("agentvault.sdk").start_as_current_span(
            "agentvault.sdk.transport.http",
            kind=SpanKind.CLIENT,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                result = self._request(method, path, body, span, parent)
                span.set_status(Status(StatusCode.OK))
                return result
            except Exception as error:
                span.set_attribute("error.type", type(error).__name__)
                span.set_status(Status(StatusCode.ERROR, "Vault HTTP request failed"))
                raise

    def _request(self, method: str, path: str, body, span, parent) -> dict[str, Any]:
        if (
            method not in ("GET", "POST")
            or not path.startswith("/api/v1/")
            or "\\" in path
        ):
            raise ValueError("invalid AgentVault HTTP request")
        payload = (
            b""
            if body is None
            else json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
        )
        if len(payload) > self.config.max_response_bytes:
            raise ValueError("AgentVault HTTP request exceeds configured limit")
        context = span.get_span_context()
        actual = context.is_valid and (
            context.span_id != parent.span_id or span.is_recording()
        )
        trace_id, span_id = (
            (f"{context.trace_id:032x}", f"{context.span_id:016x}")
            if actual
            else (
                f"{parent.trace_id:032x}" if parent.is_valid else secrets.token_hex(16),
                secrets.token_hex(8),
            )
        )
        parent_id = (
            f"{parent.span_id:016x}"
            if parent.is_valid and f"{parent.span_id:016x}" != span_id
            else ""
        )
        flags = f"{int(context.trace_flags):02x}" if context.is_valid else "01"
        headers = {
            "accept": "application/json",
            "accept-encoding": "identity",
            "traceparent": f"00-{trace_id}-{span_id}-{flags}",
        }
        if body is not None:
            headers["content-type"] = "application/json"
        if self.config.authguard_bearer:
            headers["authorization"] = "Bearer " + self.config.authguard_bearer
        _LOG.info(
            "agentvault.sdk.transport.http.produced trace_id=%s span_id=%s parent_id=%s",
            trace_id,
            span_id,
            parent_id,
            extra={
                "event_name": "agentvault.sdk.transport.http.produced",
                "trace_id": trace_id,
                "span_id": span_id,
                "parent_id": parent_id,
            },
        )
        with self._client.stream(
            method,
            self.config.base_url.rstrip("/") + path,
            content=payload,
            headers=headers,
        ) as response:
            data = bytearray()
            for chunk in response.iter_raw():
                if len(data) + len(chunk) > self.config.max_response_bytes:
                    raise RuntimeError(
                        "AgentVault HTTP response exceeds configured limit"
                    )
                data.extend(chunk)
            if not 200 <= response.status_code < 300:
                try:
                    detail = json.loads(data).get("error", {})
                except (ValueError, AttributeError):
                    detail = {}
                if not isinstance(detail, dict):
                    detail = {}
                raise APIError(
                    response.status_code,
                    str(detail.get("code", "TRANSPORT_ERROR")),
                    str(detail.get("message", "AgentVault HTTP request failed")),
                )
            value = json.loads(data)
            if not isinstance(value, dict):
                raise RuntimeError("invalid AgentVault HTTP response")
            return value

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> HttpVaultTransport:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
