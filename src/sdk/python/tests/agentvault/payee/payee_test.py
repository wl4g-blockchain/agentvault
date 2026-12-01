import unittest

from agentvault.sdk.config import PayeeConfig
from agentvault.sdk.model import PayeeOperation
from agentvault.sdk.payee.payee import PayeeMiddleware


class _RejectingTransport:
    def __init__(self):
        self.paths = []

    def request(self, _method, path, _body=None):
        self.paths.append(path)
        if path == "/api/v1/payee/challenges":
            return {
                "scenario_id": "scenario",
                "price_id": "price",
                "resource": "mcp://marketpulse/realtime",
                "protocol": "x402",
                "asset": {"network": "eip155:31337", "asset": "USDC", "decimals": 6},
                "amount": "1000",
                "recipient": "0x1",
                "nonce": "nonce",
                "challenge_hash": "challenge",
                "expires_at": 1,
                "payload": {"payment_required": {}},
            }
        if path == "/api/v1/payee/verify":
            return {
                "intent": {
                    "id": "intent",
                    "scenario_id": "scenario",
                    "run_id": "run",
                    "price_id": "price",
                    "direction": "inbound",
                    "protocol": "x402",
                    "asset": {
                        "network": "eip155:31337",
                        "asset": "USDC",
                        "decimals": 6,
                    },
                    "recipient": "0x1",
                    "amount": "1000",
                    "settled_amount": "0",
                    "resource": "mcp://marketpulse/realtime",
                    "challenge_hash": "challenge",
                    "request_hash": "request-hash",
                    "status": "pending_settlement",
                    "reservation_status": "reserved",
                    "reserved_amount": "1000",
                    "created_at": 1,
                    "updated_at": 1,
                },
                "valid": False,
            }
        raise AssertionError(
            f"unexpected Vault call after invalid verification: {path}"
        )


class PayeeMiddlewareTest(unittest.TestCase):
    def test_phases_reuse_the_same_run(self):
        operation = PayeeOperation(
            "scenario",
            "run",
            "price",
            "mcp://marketpulse/realtime",
            "https://marketpulse.example",
            "x402",
            "hash",
        )
        self.assertEqual(operation.challenge_context().run_id, "run")
        self.assertEqual(operation.settlement_context().run_id, "run")

    def test_rejects_invalid_payment_before_settlement(self):
        transport = _RejectingTransport()
        operation = PayeeOperation(
            "scenario",
            "run",
            "price",
            "mcp://marketpulse/realtime",
            "https://marketpulse.example",
            "x402",
            "request-hash",
            {"signature": "present"},
        )
        with self.assertRaises(PermissionError):
            PayeeMiddleware(transport, PayeeConfig()).protect(operation)
        self.assertEqual(
            transport.paths,
            ["/api/v1/payee/challenges", "/api/v1/payee/verify"],
        )

    def test_observability_message_keeps_run_and_intent_identity(self):
        with self.assertLogs("agentvault.sdk", level="INFO") as captured:
            PayeeMiddleware._event(
                "agentvault.sdk.payee.settled", run_id="run-1", intent_id="intent-1"
            )
        self.assertIn("run.id=run-1", captured.output[0])
        self.assertIn("intent.id=intent-1", captured.output[0])

    def test_verify_execute_settle_spans_and_prometheus_metrics(self):
        import copy
        import json
        from pathlib import Path
        from unittest.mock import patch
        from prometheus_client import CollectorRegistry, generate_latest
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )
        from opentelemetry.exporter.prometheus import PrometheusMetricReader

        contract = json.loads(
            (
                Path(__file__).resolve().parents[4] / "tests/payment_protocol_a2a.json"
            ).read_text()
        )["execution"]
        for mode, outcomes in contract["outcomes"].items():
            with self.subTest(mode=mode):
                order = []

                class SequenceTransport:
                    def request(self, _method, path, _body):
                        if path.endswith("/challenges"):
                            return copy.deepcopy(contract["challenge"])
                        phase = path.rsplit("/", 1)[-1]
                        order.append(phase)
                        if phase == "verify":
                            response = copy.deepcopy(contract["verification"])
                            response["valid"] = mode != "verification_rejected"
                            return response
                        if mode == "settlement_unknown":
                            raise TimeoutError("settlement response lost")
                        return copy.deepcopy(contract["settlement"])

                registry = CollectorRegistry()
                reader = InMemoryMetricReader()
                meter = MeterProvider(
                    metric_readers=[reader, PrometheusMetricReader(registry=registry)]
                )
                spans = InMemorySpanExporter()
                tracer = TracerProvider()
                tracer.add_span_processor(SimpleSpanProcessor(spans))
                try:
                    with patch(
                        "opentelemetry.metrics.get_meter",
                        return_value=meter.get_meter("agentvault.sdk"),
                    ), patch(
                        "opentelemetry.trace.get_tracer",
                        return_value=tracer.get_tracer("agentvault.sdk"),
                    ):
                        core = PayeeMiddleware(SequenceTransport(), PayeeConfig())
                        operation = PayeeOperation(
                            "scenario",
                            "run-1",
                            "price",
                            "https://merchant.test/a2a",
                            "https://merchant.test",
                            "x402",
                            "request-1",
                            {"signature": "present"},
                        )

                        def execute(verification):
                            self.assertEqual(order, ["verify"])
                            self.assertEqual(verification.intent.id, "intent-1")
                            order.append("execute")
                            if mode == "execution_exception":
                                raise RuntimeError("sensitive execution detail")
                            return mode != "execution_failed"

                        if mode in (
                            "verification_rejected",
                            "execution_exception",
                            "settlement_unknown",
                        ):
                            with self.assertRaises(Exception):
                                core.protect(operation, execute)
                        else:
                            outcome = core.protect(operation, execute)
                            self.assertEqual(
                                outcome.outcome,
                                "execution_failed"
                                if mode == "execution_failed"
                                else "authorized",
                            )
                    expected = (
                        ["verify"]
                        if mode == "verification_rejected"
                        else ["verify", "execute"]
                        if mode.startswith("execution_")
                        else ["verify", "execute", "settle"]
                    )
                    self.assertEqual(order, expected)
                    data = reader.get_metrics_data()
                    metrics = {
                        metric.name: metric
                        for resource in data.resource_metrics
                        for scope in resource.scope_metrics
                        for metric in scope.metrics
                    }
                    points = metrics[contract["metrics"]["operations"]].data.data_points
                    actual = {
                        point.attributes["phase"]: point.attributes["outcome"]
                        for point in points
                    }
                    self.assertEqual(actual, dict(zip(contract["stages"], outcomes)))
                    for point in points:
                        self.assertEqual(point.value, 1)
                        self.assertEqual(
                            set(point.attributes), {"phase", "protocol", "outcome"}
                        )
                    active = metrics[contract["metrics"]["active"]].data.data_points
                    self.assertTrue(all(point.value == 0 for point in active))
                    completed = spans.get_finished_spans()
                    phase_spans = [
                        span for span in completed if "phase" in span.attributes
                    ]
                    self.assertEqual(
                        [span.attributes["phase"] for span in phase_spans], expected
                    )
                    self.assertEqual(
                        len({span.context.trace_id for span in completed}), 1
                    )
                    self.assertNotIn(
                        "sensitive execution detail",
                        str(
                            [
                                (span.attributes, span.events, span.status.description)
                                for span in completed
                            ]
                        ),
                    )
                    text = generate_latest(registry).decode()
                    self.assertIn("agentvault_sdk_payee_stage_operations", text)
                    self.assertIn("agentvault_sdk_payee_stage_duration", text)
                    self.assertNotIn("run-1", text)
                finally:
                    meter.shutdown()
                    tracer.shutdown()
