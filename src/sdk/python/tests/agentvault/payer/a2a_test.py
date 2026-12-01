import json
import unittest
from unittest.mock import Mock
from pathlib import Path
from agentvault.sdk.config import PayerConfig
from agentvault.sdk.model import PayerHttpRequest, PayerRequestContext
from agentvault.sdk.payer.payer import PayerMiddleware


class A2APayerMiddlewareTest(unittest.TestCase):
    def test_extension_is_required_before_authorization(self):
        fixture = json.loads(
            (
                Path(__file__).resolve().parents[4] / "tests/payment_protocol_a2a.json"
            ).read_text()
        )
        transport = Mock()
        core = PayerMiddleware(transport, PayerConfig("scenario"))
        request = PayerHttpRequest(
            "POST",
            "https://merchant.test/a2a",
            "https://merchant.test",
            {"content-type": "application/json"},
            json.dumps(fixture["request"]).encode(),
        )
        with self.assertRaisesRegex(ValueError, "acknowledged"):
            core.a2a().authorize(
                request,
                fixture["protocols"]["x402"]["challenge_response"],
                PayerRequestContext("run-1"),
                {},
            )
        transport.request.assert_not_called()
        value = core.a2a().core._protocols.a2a_extensions(fixture["x402_extension"])
        self.assertEqual(value, fixture["x402_extension"])

    def test_a2a_payment_failure_preserves_reservation_and_rejects_http_evidence(self):
        from types import SimpleNamespace
        from agentvault.sdk.model.a2a import A2ACall

        contract = json.loads(
            (
                Path(__file__).resolve().parents[4] / "tests/payment_protocol_a2a.json"
            ).read_text()
        )
        transport = Mock()
        core = PayerMiddleware(transport, PayerConfig("scenario"))
        call = A2ACall.parse(json.dumps(contract["request"]).encode(), 65536)
        response = contract["protocols"]["x402"]["settled_response"]
        response["result"]["status"]["message"]["metadata"] = {
            "x402.payment.status": "payment-failed",
            "x402.payment.receipts": [contract["failed_receipt"]],
        }
        payment = SimpleNamespace(credential=SimpleNamespace(protocol="x402"))
        core.a2a().report(PayerRequestContext("run-1"), payment, call, response, {})
        with self.assertRaisesRegex(ValueError, "conflicts"):
            core.a2a().report(
                PayerRequestContext("run-1"),
                payment,
                call,
                response,
                {"Payment-Response": "conflict"},
            )
        transport.request.assert_not_called()
