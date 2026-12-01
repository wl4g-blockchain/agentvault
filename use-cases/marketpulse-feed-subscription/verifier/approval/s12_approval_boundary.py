from __future__ import annotations

from verifier.context import VerificationContext, payer_identity
from verifier.infra.s00_infrastructure import E2ES00InfrastructureVerifier as Infra


class E2ES12ApprovalBoundaryVerifier:
    @staticmethod
    def deploy(context: VerificationContext) -> None:
        context.require("purchase")

    @staticmethod
    def init(context: VerificationContext) -> None:
        Infra.session(context)

    @staticmethod
    def verify(context: VerificationContext) -> str:
        runtime = Infra.session(context)
        identity = payer_identity(context.payer_language)
        row = (
            runtime._sql(
                context.payer_language,
                context.payee_language,
                "SELECT a.id,i.run_id FROM pay_approval a JOIN pay_intent i ON i.id=a.intent_id WHERE a.status='consumed' LIMIT 1",
            )
            .strip()
            .split("|")
        )
        if len(row) != 2:
            raise RuntimeError(
                "purchase prerequisite did not leave one consumed approval"
            )
        approval_id, run_id = row
        body = {
            "scenario_id": identity.scenario_id,
            "run_id": run_id,
            "approval_id": approval_id,
            "decision": "approve",
            "approved_amount": "1000000",
        }
        snapshot_query = (
            "SELECT a.status,a.approved_amount,i.status,i.reservation_status,i.reserved_amount,"
            "(SELECT count(*) FROM pay_event e WHERE e.intent_id=i.id AND e.event_type='approval_consumed'),"
            "(SELECT count(*) FROM pay_ledger) FROM pay_approval a JOIN pay_intent i ON i.id=a.intent_id "
            f"WHERE a.id='{approval_id}'"
        )
        before = runtime._sql(
            context.payer_language, context.payee_language, snapshot_query
        )
        replay = Infra.request(
            context, "POST", f"/approvals/{approval_id}/decision", body, (200,)
        )
        if (
            replay.get("id") != approval_id
            or replay.get("status") != "consumed"
            or replay.get("run_id") != run_id
        ):
            raise RuntimeError(
                "exact decision replay did not return the original consumed approval"
            )
        for mutation in ({"approved_amount": "1000001"}, {"decision": "reject"}):
            Infra.request(
                context,
                "POST",
                f"/approvals/{approval_id}/decision",
                {**body, **mutation},
                (400, 403, 409),
            )
        Infra.request(
            context,
            "POST",
            f"/approvals/{approval_id}/decision",
            {**body, "run_id": run_id + "-conflict"},
            (400, 403, 409),
        )
        for field in ("principal_id", "approved_by", "approver"):
            Infra.request(
                context,
                "POST",
                f"/approvals/{approval_id}/decision",
                {**body, field: identity.approver_principal},
                (400, 422),
            )
        if (
            runtime._sql(context.payer_language, context.payee_language, snapshot_query)
            != before
        ):
            raise RuntimeError(
                "decision replay changed the grant, reservation, or ledger"
            )
        if (
            runtime._sql(
                context.payer_language,
                context.payee_language,
                "SELECT count(*) FROM pay_approval WHERE status='consumed'",
            ).strip()
            != "1"
        ):
            raise RuntimeError("approval replay changed grant consumption")
        return Infra.api_evidence(
            context,
            [
                "exact decision replay preserves consumed approval and financial state",
                "consumed approval cannot fund another payment",
                "run binding",
                "body cannot impersonate approver",
                "one grant consumption",
            ],
        )
