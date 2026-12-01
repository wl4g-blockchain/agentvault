use opentelemetry::trace::{FutureExt, Span, Status, TraceContextExt, Tracer};
use opentelemetry::{global, Context, KeyValue};
use std::collections::BTreeMap;
use std::{future::Future, time::Instant};

use serde_json::Value;

use crate::{
    ApiClient, CreateChallengeRequest, Error, OperationContext, PayeeConfig, PayeeOperation, PaymentChallenge,
    PaymentCredential, PaymentPrice, PaymentProtocolFactory, PaymentReceipt, PaymentVerification, ProtectionOutcome,
    ProtocolHttpResponse, ProtocolMcpMetadata, ProtocolMcpPaymentRequired, ProtocolRegistry, ResolvePriceRequest,
    Result, SettlePaymentRequest, SettledIncomingPayment, VaultTransport, VerifyPaymentRequest,
};

struct PaymentStage {
    enabled: bool,
    context: Context,
    phase: &'static str,
    protocol: String,
    started: Instant,
    outcome: &'static str,
}
impl PaymentStage {
    fn new(phase: &'static str, operation: &PayeeOperation, enabled: bool) -> Self {
        let context = if enabled {
            let mut span = global::tracer("agentvault.sdk").start(format!("agentvault.sdk.payee.{phase}"));
            span.set_attribute(KeyValue::new("run_id", operation.run_id.clone()));
            span.set_attribute(KeyValue::new("phase", phase));
            span.set_attribute(KeyValue::new("protocol", operation.protocol.clone()));
            Context::current_with_span(span)
        } else {
            Context::current()
        };
        if enabled {
            global::meter("agentvault.sdk")
                .i64_up_down_counter("agentvault.sdk.payee.stage.active")
                .with_unit("{operation}")
                .build()
                .add(
                    1,
                    &[
                        KeyValue::new("phase", phase),
                        KeyValue::new("protocol", operation.protocol.clone()),
                    ],
                );
        }
        Self {
            enabled,
            context,
            phase,
            protocol: operation.protocol.clone(),
            started: Instant::now(),
            outcome: if phase == "settle" { "unknown" } else { "failure" },
        }
    }
    fn complete(mut self, outcome: &'static str) {
        self.outcome = outcome;
    }
    fn skip(phase: &'static str, operation: &PayeeOperation, enabled: bool) {
        if enabled {
            global::meter("agentvault.sdk")
                .u64_counter("agentvault.sdk.payee.stage.operations")
                .with_unit("{operation}")
                .build()
                .add(
                    1,
                    &[
                        KeyValue::new("phase", phase),
                        KeyValue::new("protocol", operation.protocol.clone()),
                        KeyValue::new("outcome", "skipped"),
                    ],
                );
        }
    }
}
impl Drop for PaymentStage {
    fn drop(&mut self) {
        if !self.enabled {
            return;
        }
        let base = [
            KeyValue::new("phase", self.phase),
            KeyValue::new("protocol", self.protocol.clone()),
        ];
        let labels = [base[0].clone(), base[1].clone(), KeyValue::new("outcome", self.outcome)];
        let meter = global::meter("agentvault.sdk");
        meter
            .u64_counter("agentvault.sdk.payee.stage.operations")
            .with_unit("{operation}")
            .build()
            .add(1, &labels);
        meter
            .f64_histogram("agentvault.sdk.payee.stage.duration")
            .with_unit("s")
            .build()
            .record(self.started.elapsed().as_secs_f64(), &labels);
        meter
            .i64_up_down_counter("agentvault.sdk.payee.stage.active")
            .with_unit("{operation}")
            .build()
            .add(-1, &base);
        let span = self.context.span();
        span.set_attribute(KeyValue::new("outcome", self.outcome));
        span.set_status(if self.outcome == "success" {
            Status::Ok
        } else {
            Status::error("payment stage failed")
        });
        span.end();
    }
}

/// Transport-neutral payee workflow. HTTP framework adapters construct a
/// [`PayeeOperation`], while this type owns challenge, verification, and
/// settlement sequencing.
pub struct PayeeMiddleware<T> {
    api: ApiClient<T>,
    config: PayeeConfig,
    pub(crate) protocols: ProtocolRegistry,
}

pub(crate) enum PayeeProtectionError {
    Sdk(Error),
    Rejected {
        challenge: Box<PaymentChallenge>,
        message: String,
    },
}

impl From<Error> for PayeeProtectionError {
    fn from(error: Error) -> Self {
        Self::Sdk(error)
    }
}

impl PayeeProtectionError {
    fn into_sdk(self) -> Error {
        match self {
            Self::Sdk(error) => error,
            Self::Rejected { message, .. } => Error::Api {
                status: 402,
                code: "PAYMENT_INVALID".to_owned(),
                message,
            },
        }
    }
}

impl<T> Clone for PayeeMiddleware<T> {
    fn clone(&self) -> Self {
        Self {
            api: self.api.clone(),
            config: self.config.clone(),
            protocols: self.protocols.clone(),
        }
    }
}

impl<T> PayeeMiddleware<T> {
    pub fn new(transport: T, config: PayeeConfig) -> Result<Self> {
        config.validate()?;
        let protocols = PaymentProtocolFactory::new().create(&config.protocols)?;
        Ok(Self {
            api: ApiClient::new(transport),
            config,
            protocols,
        })
    }

    pub(crate) fn from_api(api: ApiClient<T>, config: PayeeConfig) -> Result<Self> {
        config.validate()?;
        let protocols = PaymentProtocolFactory::new().create(&config.protocols)?;
        Ok(Self { api, config, protocols })
    }

    #[must_use]
    pub const fn config(&self) -> &PayeeConfig {
        &self.config
    }

    #[must_use]
    pub fn axum(self, routes: Vec<crate::AxumPayeeRoute>) -> crate::AxumPayeeMiddleware<T> {
        let limit = self.config.max_body_bytes;
        crate::AxumPayeeMiddleware::new(self, routes).with_max_body_bytes(limit)
    }

    #[must_use]
    pub fn standard(self) -> crate::StandardPayeeMiddleware<T> {
        crate::StandardPayeeMiddleware::new(self)
    }

    pub(crate) fn presented_credential(
        &self,
        protocol: &str,
        headers: &BTreeMap<String, String>,
    ) -> Result<Option<Value>> {
        self.protocols.get(protocol)?;
        let selected = self
            .protocols
            .presented_credential(headers, self.config.max_body_bytes)?;
        if selected.as_ref().is_some_and(|(selected, _)| selected != protocol) {
            return Err(Error::InvalidArgument(
                "payment credential protocol does not match the protected route".to_owned(),
            ));
        }
        Ok(selected.map(|(_, payload)| payload))
    }

    pub(crate) fn presented_mcp_credential(&self, protocol: &str, meta: &Value) -> Result<Option<Value>> {
        self.protocols.get(protocol)?;
        let selected = self
            .protocols
            .presented_mcp_credential(meta, self.config.max_body_bytes)?;
        if selected.as_ref().is_some_and(|(selected, _)| selected != protocol) {
            return Err(Error::InvalidArgument(
                "MCP payment credential protocol does not match the protected route".to_owned(),
            ));
        }
        Ok(selected.map(|(_, payload)| payload))
    }

    pub(crate) fn credential_header_names(&self) -> Vec<&'static str> {
        self.protocols.credential_header_names()
    }

    pub(crate) fn merchant_evidence_header_names(&self) -> Vec<&'static str> {
        self.protocols.merchant_evidence_header_names()
    }

    pub(crate) fn mcp_request_metadata_keys(&self) -> Vec<&'static str> {
        self.protocols.mcp_request_metadata_keys()
    }

    pub(crate) fn mcp_root_request_metadata_keys(&self) -> Vec<&'static str> {
        self.protocols.mcp_root_request_metadata_keys()
    }

    pub(crate) fn mcp_receipt_metadata_keys(&self) -> Vec<&'static str> {
        self.protocols.mcp_receipt_metadata_keys()
    }

    pub(crate) fn challenge_response(&self, challenge: &PaymentChallenge) -> Result<ProtocolHttpResponse> {
        self.protocols.get(&challenge.protocol)?.challenge(challenge)
    }

    pub(crate) fn receipt_response(&self, payment: &SettledIncomingPayment) -> Result<ProtocolHttpResponse> {
        self.protocols.get(&payment.receipt.protocol)?.receipt(payment)
    }

    pub(crate) fn mcp_challenge_response(&self, challenge: &PaymentChallenge) -> Result<ProtocolMcpPaymentRequired> {
        self.protocols.get(&challenge.protocol)?.mcp_payment_required(challenge)
    }

    pub(crate) fn mcp_rejection_response(
        &self,
        challenge: &PaymentChallenge,
        message: &str,
    ) -> Result<ProtocolMcpPaymentRequired> {
        self.protocols
            .get(&challenge.protocol)?
            .mcp_payment_rejected(challenge, message)
    }

    pub(crate) fn mcp_receipt(
        &self,
        challenge: &PaymentChallenge,
        payment: &SettledIncomingPayment,
    ) -> Result<ProtocolMcpMetadata> {
        self.protocols
            .get(&payment.receipt.protocol)?
            .mcp_receipt(challenge, payment)
    }
}

impl<T: VaultTransport> PayeeMiddleware<T> {
    pub async fn challenge(&self, operation: &PayeeOperation) -> Result<PaymentChallenge> {
        operation.validate()?;
        self.protocols.get(&operation.protocol)?;
        let context = OperationContext::new(operation.scenario_id.clone(), operation.run_id.clone())?;
        let challenge = self
            .create_challenge(&CreateChallengeRequest {
                context,
                price_id: operation.price_id.clone(),
                resource: operation.resource.clone(),
                origin: operation.origin.clone(),
                protocol: operation.protocol.clone(),
                request_hash: operation.request_hash.clone(),
            })
            .await?;
        validate_challenge_binding(operation, &challenge)?;
        Ok(challenge)
    }

    pub async fn protect<F, Fut>(&self, operation: &PayeeOperation, execute: F) -> Result<ProtectionOutcome>
    where
        F: FnOnce(PaymentVerification) -> Fut,
        Fut: Future<Output = Result<bool>>,
    {
        self.protect_with_challenge(operation, execute)
            .await
            .map(|(outcome, _)| outcome)
            .map_err(PayeeProtectionError::into_sdk)
    }

    pub(crate) async fn protect_with_challenge<F, Fut>(
        &self,
        operation: &PayeeOperation,
        execute: F,
    ) -> std::result::Result<(ProtectionOutcome, PaymentChallenge), PayeeProtectionError>
    where
        F: FnOnce(PaymentVerification) -> Fut,
        Fut: Future<Output = Result<bool>>,
    {
        if !self.config.telemetry_enabled {
            return self.protect_flow(operation, execute).await;
        }
        let mut span = global::tracer("agentvault.sdk").start("agentvault.sdk.payee");
        span.set_attribute(KeyValue::new("protocol", operation.protocol.clone()));
        span.set_attribute(KeyValue::new("run_id", operation.run_id.clone()));
        let context = Context::current_with_span(span);
        let result = self
            .protect_flow(operation, execute)
            .with_context(context.clone())
            .await;
        context.span().set_status(
            if matches!(result, Ok((ProtectionOutcome::ExecutionFailed { .. }, _))) || result.is_err() {
                Status::error("payment workflow failed")
            } else {
                Status::Ok
            },
        );
        context.span().end();
        result
    }

    pub(crate) async fn protect_flow<F, Fut>(
        &self,
        operation: &PayeeOperation,
        execute: F,
    ) -> std::result::Result<(ProtectionOutcome, PaymentChallenge), PayeeProtectionError>
    where
        F: FnOnce(PaymentVerification) -> Fut,
        Fut: Future<Output = Result<bool>>,
    {
        tracing::info!(event.name="agentvault.sdk.payee.intercepted",run.id=%operation.run_id,scenario.id=%operation.scenario_id);
        let challenge = self.challenge(operation).await?;
        tracing::info!(event.name="agentvault.sdk.payee.challenge_created",run.id=%operation.run_id,payment.challenge_hash=%challenge.challenge_hash);
        let Some(payload) = operation.credential_payload.clone() else {
            return Ok((
                ProtectionOutcome::PaymentRequired {
                    challenge: Box::new(challenge.clone()),
                },
                challenge,
            ));
        };
        let stage = PaymentStage::new("verify", operation, self.config.telemetry_enabled);
        let result = self
            .verify_challenge(operation, &challenge, payload)
            .with_context(stage.context.clone())
            .await;
        stage.complete(match &result {
            Ok(_) => "success",
            Err(PayeeProtectionError::Rejected { .. }) => "rejected",
            Err(_) => "failure",
        });
        let verification = match result {
            Ok(value) => value,
            Err(error) => {
                PaymentStage::skip("execute", operation, self.config.telemetry_enabled);
                PaymentStage::skip("settle", operation, self.config.telemetry_enabled);
                return Err(error);
            }
        };
        tracing::info!(event.name="agentvault.sdk.payee.verified",run.id=%operation.run_id,payment.intent_id=%verification.intent.id);
        let stage = PaymentStage::new("execute", operation, self.config.telemetry_enabled);
        let result = execute(verification.clone()).with_context(stage.context.clone()).await;
        stage.complete(if matches!(result, Ok(true)) {
            "success"
        } else {
            "failure"
        });
        let accepted = match result {
            Ok(value) => value,
            Err(_error) => {
                PaymentStage::skip("settle", operation, self.config.telemetry_enabled);
                return Err(Error::Transport("business execution failed".into()).into());
            }
        };
        if !accepted {
            PaymentStage::skip("settle", operation, self.config.telemetry_enabled);
            return Ok((
                ProtectionOutcome::ExecutionFailed {
                    challenge: Box::new(challenge.clone()),
                },
                challenge,
            ));
        }
        tracing::info!(event.name="agentvault.sdk.payee.executed",run.id=%operation.run_id,payment.intent_id=%verification.intent.id);
        let stage = PaymentStage::new("settle", operation, self.config.telemetry_enabled);
        let result: Result<SettledIncomingPayment> = async {
            let value = self
                .settle_payment(&SettlePaymentRequest {
                    context: OperationContext::new(operation.scenario_id.clone(), operation.run_id.clone())?,
                    intent_id: verification.intent.id.clone(),
                    verification_ref: verification.verification_ref.clone().unwrap_or_default(),
                })
                .await?;
            validate_settlement_binding(operation, &verification, &value)?;
            Ok(value)
        }
        .with_context(stage.context.clone())
        .await;
        stage.complete(if result.is_ok() { "success" } else { "unknown" });
        let payment = result?;
        tracing::info!(event.name="agentvault.sdk.payee.settled",run.id=%operation.run_id,payment.intent_id=%payment.intent.id);
        Ok((
            ProtectionOutcome::Authorized {
                payment: Box::new(payment),
            },
            challenge,
        ))
    }

    async fn verify_challenge(
        &self,
        operation: &PayeeOperation,
        challenge: &PaymentChallenge,
        payload: Value,
    ) -> std::result::Result<PaymentVerification, PayeeProtectionError> {
        let value = self
            .verify_payment(&VerifyPaymentRequest {
                context: OperationContext::new(operation.scenario_id.clone(), operation.run_id.clone())?,
                challenge_hash: challenge.challenge_hash.clone(),
                request_hash: operation.request_hash.clone(),
                credential: PaymentCredential {
                    protocol: operation.protocol.clone(),
                    challenge_hash: challenge.challenge_hash.clone(),
                    credential_hash: "untrusted".into(),
                    payload,
                    http: None,
                },
            })
            .await?;
        if !value.valid {
            return Err(PayeeProtectionError::Rejected {
                challenge: Box::new(challenge.clone()),
                message: "AgentVault rejected the presented payment".into(),
            });
        }
        if value.verification_ref.as_deref().is_none_or(str::is_empty) {
            return Err(Error::Decode("valid verification omitted verification_ref".into()).into());
        }
        validate_verification_binding(operation, challenge, &value)?;
        Ok(value)
    }

    pub async fn resolve_price(&self, request: &ResolvePriceRequest) -> Result<PaymentPrice> {
        crate::model_base::validate_required("scenario_id", &request.scenario_id)?;
        crate::model_base::validate_required("resource", &request.resource)?;
        self.api.post(crate::paths::RESOLVE_PRICE.to_owned(), request).await
    }

    async fn create_challenge(&self, request: &CreateChallengeRequest) -> Result<PaymentChallenge> {
        request.context.validate()?;
        crate::model_base::validate_required("price_id", &request.price_id)?;
        crate::model_base::validate_required("resource", &request.resource)?;
        crate::model_base::validate_required("origin", &request.origin)?;
        crate::model_base::validate_required("protocol", &request.protocol)?;
        crate::model_base::validate_required("request_hash", &request.request_hash)?;
        self.api.post(crate::paths::CREATE_CHALLENGE.to_owned(), request).await
    }

    async fn verify_payment(&self, request: &VerifyPaymentRequest) -> Result<PaymentVerification> {
        request.context.validate()?;
        crate::model_base::validate_required("challenge_hash", &request.challenge_hash)?;
        crate::model_base::validate_required("request_hash", &request.request_hash)?;
        crate::model_base::validate_required("credential.protocol", &request.credential.protocol)?;
        crate::model_base::validate_required("credential.challenge_hash", &request.credential.challenge_hash)?;
        crate::model_base::validate_required("credential.credential_hash", &request.credential.credential_hash)?;
        if request.challenge_hash != request.credential.challenge_hash {
            return Err(Error::InvalidArgument(
                "credential challenge_hash does not match the request".to_owned(),
            ));
        }
        self.api.post(crate::paths::VERIFY_PAYMENT.to_owned(), request).await
    }

    async fn settle_payment(&self, request: &SettlePaymentRequest) -> Result<SettledIncomingPayment> {
        request.context.validate()?;
        crate::model_base::validate_required("intent_id", &request.intent_id)?;
        crate::model_base::validate_required("verification_ref", &request.verification_ref)?;
        self.api.post(crate::paths::SETTLE_PAYMENT.to_owned(), request).await
    }

    pub async fn get_receipt(&self, scenario_id: &str, intent_id: &str) -> Result<PaymentReceipt> {
        crate::model_base::validate_required("scenario_id", scenario_id)?;
        crate::model_base::validate_required("intent_id", intent_id)?;
        self.api
            .get(format!(
                "{}/{intent_id}/receipt?scenario_id={scenario_id}",
                crate::paths::PAYMENTS,
                intent_id = crate::TransportRequest::percent_encode(intent_id),
                scenario_id = crate::TransportRequest::percent_encode(scenario_id)
            ))
            .await
    }
}

fn validate_challenge_binding(operation: &PayeeOperation, challenge: &PaymentChallenge) -> Result<()> {
    if challenge.scenario_id != operation.scenario_id
        || challenge.price_id.as_deref() != Some(operation.price_id.as_str())
        || challenge.resource != operation.resource
        || challenge.protocol != operation.protocol
    {
        return Err(Error::Decode(
            "AgentVault challenge is not bound to the protected operation".to_owned(),
        ));
    }
    for (name, value) in [
        ("challenge.asset.network", challenge.asset.network.as_str()),
        ("challenge.asset.asset", challenge.asset.asset.as_str()),
        ("challenge.amount", challenge.amount.as_str()),
        ("challenge.recipient", challenge.recipient.as_str()),
        ("challenge.nonce", challenge.nonce.as_str()),
        ("challenge.challenge_hash", challenge.challenge_hash.as_str()),
    ] {
        crate::model_base::validate_required(name, value)?;
    }
    Ok(())
}

fn validate_verification_binding(
    operation: &PayeeOperation,
    challenge: &PaymentChallenge,
    verification: &PaymentVerification,
) -> Result<()> {
    let intent = &verification.intent;
    if intent.id.is_empty()
        || intent.direction != crate::PaymentDirection::Inbound
        || intent.scenario_id != operation.scenario_id
        || intent.price_id.as_deref() != Some(operation.price_id.as_str())
        || intent.resource != operation.resource
        || intent.protocol != operation.protocol
        || intent.challenge_hash.as_deref() != Some(challenge.challenge_hash.as_str())
        || intent.request_hash != operation.request_hash
        || intent.asset != challenge.asset
        || intent.amount != challenge.amount
        || intent.recipient != challenge.recipient
    {
        return Err(Error::Decode(
            "AgentVault verification is not bound to the protected operation".to_owned(),
        ));
    }
    Ok(())
}

fn validate_settlement_binding(
    operation: &PayeeOperation,
    verification: &PaymentVerification,
    payment: &SettledIncomingPayment,
) -> Result<()> {
    let verified = &verification.intent;
    if payment.intent.id != verified.id
        || payment.intent.direction != crate::PaymentDirection::Inbound
        || payment.intent.scenario_id != verified.scenario_id
        || payment.intent.price_id != verified.price_id
        || payment.intent.resource != verified.resource
        || payment.intent.protocol != verified.protocol
        || payment.intent.challenge_hash != verified.challenge_hash
        || payment.intent.request_hash != verified.request_hash
        || payment.intent.asset != verified.asset
        || payment.intent.amount != verified.amount
        || payment.intent.recipient != verified.recipient
        || payment.intent.status != crate::PaymentStatus::Settled
        || payment.receipt.intent_id != payment.intent.id
        || payment.receipt.scenario_id != operation.scenario_id
        || payment.receipt.direction != crate::PaymentDirection::Inbound
        || payment.receipt.protocol != operation.protocol
        || payment.receipt.asset != payment.intent.asset
        || payment.receipt.recipient != payment.intent.recipient
        || payment.receipt.requested_amount != payment.intent.amount
        || payment.receipt.settled_amount != payment.intent.settled_amount
        || payment.receipt.status != crate::PaymentStatus::Settled
    {
        return Err(Error::Decode("invalid AgentVault settlement response".to_owned()));
    }
    Ok(())
}

#[cfg(test)]
#[path = "../../../tests/payee/payee_test.rs"]
mod tests;
