use crate::{A2aCall, PayeeMiddleware, PaymentChallenge, ProtocolMcpPaymentRequired, Result, SettledIncomingPayment};
use a2a_types::{AgentCard, AgentExtension, Task, TaskState, TaskStatus};
use async_trait::async_trait;
use serde_json::{json, Value};
use std::{collections::BTreeMap, sync::Arc};

/// Adapt the application's task store using upstream Task values; no SDK-owned task database.
#[async_trait]
pub trait A2aTaskStore: Send + Sync {
    async fn get(&self, id: &str) -> Result<Option<Task>>;
    async fn save(&self, task: &Task) -> Result<()>;
}
#[derive(Clone)]
pub struct A2aPaymentCall {
    pub call: A2aCall,
    pub task: Task,
    pub credential: Option<Value>,
    store: Arc<dyn A2aTaskStore>,
}
impl A2aPaymentCall {
    const SCOPE: [&'static str; 3] = [
        "agentvault.payment.run_id",
        "agentvault.payment.scenario_id",
        "agentvault.payment.price_id",
    ];
    fn task_metadata(&self, task: &mut Task) -> Result<()> {
        let target = task.metadata.get_or_insert_default();
        if let Some(trusted) = &self.task.metadata {
            for (key, value) in target.iter() {
                if key.starts_with("agentvault.payment.") && trusted.get(key) != Some(value) {
                    return Err(A2aCall::invalid("handler changed payment scope"));
                }
            }
            for (key, value) in trusted {
                if key.starts_with("agentvault.payment.") {
                    target.insert(key.clone(), value.clone());
                }
            }
        }
        Ok(())
    }
    async fn persist(&self, mut task: Task) -> Result<()> {
        if self.task.id != task.id || self.task.context_id != task.context_id {
            return Err(A2aCall::invalid("A2A response changed task/context"));
        }
        self.task_metadata(&mut task)?;
        self.store.save(&task).await
    }
}
impl<T> PayeeMiddleware<T> {
    pub fn a2a_agent_card(&self, card: &mut AgentCard) -> Result<()> {
        let mut value = serde_json::to_value(&*card).map_err(|e| A2aCall::invalid(&e.to_string()))?;
        let caps = &mut value["capabilities"];
        if caps["extensions"].is_null() {
            caps["extensions"] = json!([]);
        }
        let extensions = caps["extensions"]
            .as_array_mut()
            .ok_or_else(|| A2aCall::invalid("invalid AgentCard extensions"))?;
        for uri in self.protocols.a2a_extensions("").split(", ").filter(|s| !s.is_empty()) {
            if !extensions.iter().any(|e| e["uri"] == uri) {
                let extension: AgentExtension = serde_json::from_value(json!({"uri":uri,"required":true}))
                    .map_err(|e| A2aCall::invalid(&e.to_string()))?;
                extensions.push(serde_json::to_value(extension).map_err(|e| A2aCall::invalid(&e.to_string()))?);
            }
        }
        *card = serde_json::from_value(value).map_err(|e| A2aCall::invalid(&e.to_string()))?;
        Ok(())
    }
    pub fn a2a_extension(&self, protocol: &str) -> Result<&'static str> {
        Ok(self.protocols.get(protocol)?.a2a_extension())
    }
    pub async fn prepare_a2a(
        &self,
        body: &[u8],
        operation: &crate::PayeeOperation,
        store: Arc<dyn A2aTaskStore>,
        headers: &BTreeMap<String, String>,
    ) -> Result<Option<A2aPaymentCall>> {
        let Some(mut call) = A2aCall::parse(body, self.config().max_body_bytes)? else {
            return Ok(None);
        };
        if operation.run_id.is_empty() {
            return Err(A2aCall::invalid("A2A requires run_id"));
        }
        let adapter = self.protocols.get(&operation.protocol)?;
        let extension = adapter.a2a_extension();
        if !extension.is_empty()
            && !adapter
                .header(headers, "x-a2a-extensions")
                .unwrap_or_default()
                .split(',')
                .any(|s| s.trim() == extension)
        {
            return Err(A2aCall::invalid("A2A extension not activated"));
        }
        let credential = self
            .protocols
            .a2a_credential(&call.wire, self.config().max_body_bytes)?;
        if credential.as_ref().is_some_and(|(name, _)| name != &operation.protocol) {
            return Err(A2aCall::invalid("A2A credential protocol mismatch"));
        }
        self.protocols.a2a_strip_credentials(&mut call.wire)?;
        let message = call.params()?.message;
        let id = message.task_id.clone().unwrap_or_else(|| operation.run_id.clone());
        let mut task = if let Some(task) = store.get(&id).await? {
            task
        } else {
            if credential.is_some() || message.task_id.is_some() {
                return Err(A2aCall::invalid(
                    "A2A task must exist before credential or continuation",
                ));
            }
            Task {
                kind: "task".into(),
                id,
                context_id: message
                    .context_id
                    .clone()
                    .unwrap_or_else(|| uuid::Uuid::new_v4().to_string()),
                status: TaskStatus {
                    state: TaskState::Submitted,
                    message: None,
                    timestamp: None,
                },
                history: vec![message],
                artifacts: vec![],
                metadata: None,
            }
        };
        let meta = task.metadata.get_or_insert_default();
        for (key, value) in
            A2aPaymentCall::SCOPE
                .into_iter()
                .zip([&operation.run_id, &operation.scenario_id, &operation.price_id])
        {
            if meta.get(key).is_some_and(|v| v != value) || (credential.is_some() && !meta.contains_key(key)) {
                return Err(A2aCall::invalid("A2A task belongs to another payment scope"));
            }
            meta.insert(key.into(), json!(value));
        }
        call.bind(&task)?;
        store.save(&task).await?;
        Ok(Some(A2aPaymentCall {
            call,
            task,
            credential: credential.map(|(_, v)| v),
            store,
        }))
    }
    pub async fn a2a_challenge(
        &self,
        call: &A2aPaymentCall,
        challenge: &PaymentChallenge,
        rejected: bool,
    ) -> Result<ProtocolMcpPaymentRequired> {
        let wire = self
            .protocols
            .get(&challenge.protocol)?
            .a2a_payment_required(challenge, &call.task, rejected)?;
        if let ProtocolMcpPaymentRequired::Result(result) = &wire {
            let accepted = call
                .task
                .metadata
                .as_ref()
                .is_some_and(|meta| meta.get("agentvault.payment.execution_accepted") == Some(&Value::Bool(true)));
            if !accepted || rejected {
                let mut task = A2aCall::task(&json!({"result":result}))?;
                if accepted {
                    task.status.state = call.task.status.state.clone();
                }
                call.persist(task).await?;
            }
        }
        Ok(wire)
    }
    pub async fn a2a_executing(
        &self,
        call: &mut A2aPaymentCall,
        verification: &crate::PaymentVerification,
    ) -> Result<Option<Task>> {
        let meta = call.task.metadata.as_ref();
        let previous = meta.and_then(|value| value.get("agentvault.payment.execution_hash"));
        if previous.is_some_and(|value| value != &verification.intent.request_hash) {
            return Err(A2aCall::invalid("A2A execution belongs to another request"));
        }
        let terminal = matches!(
            call.task.status.state,
            TaskState::Completed | TaskState::Failed | TaskState::Canceled | TaskState::Rejected
        );
        if previous.is_none() && terminal {
            return Err(A2aCall::invalid("terminal A2A Task has no execution binding"));
        }
        if previous.is_some()
            && (terminal
                || meta.is_some_and(|value| {
                    value.get("agentvault.payment.execution_accepted") == Some(&Value::Bool(true))
                }))
        {
            return Ok(Some(call.task.clone()));
        }
        let mut task = self
            .protocols
            .get(&verification.intent.protocol)?
            .a2a_verified(&call.task)?;
        let meta = task.metadata.get_or_insert_default();
        meta.insert(
            "agentvault.payment.execution_hash".into(),
            json!(verification.intent.request_hash),
        );
        meta.insert("agentvault.payment.execution_accepted".into(), json!(false));
        call.task = task.clone();
        call.persist(task).await?;
        Ok(None)
    }

    pub async fn a2a_accepted(&self, call: &mut A2aPaymentCall, message: &Value) -> Result<bool> {
        A2aCall::response(message, &call.call.wire["id"])?;
        if message.get("error").is_some() {
            return Ok(false);
        }
        let mut task = A2aCall::task(message)?;
        let mut bound = call.call.clone();
        bound.bind(&task)?;
        self.protocols.a2a_validate_response(message, &call.task)?;
        call.task_metadata(&mut task)?;
        let accepted = matches!(
            task.status.state,
            TaskState::Submitted | TaskState::Working | TaskState::Completed
        );
        if accepted {
            task.metadata
                .get_or_insert_default()
                .insert("agentvault.payment.execution_accepted".into(), json!(true));
        }
        call.task = task.clone();
        call.persist(task).await?;
        Ok(accepted)
    }

    pub async fn a2a_receipt(
        &self,
        call: &A2aPaymentCall,
        mut message: Value,
        challenge: &PaymentChallenge,
        payment: &SettledIncomingPayment,
    ) -> Result<Value> {
        A2aCall::response(&message, &call.call.wire["id"])?;
        if let Some(error) = message.as_object_mut().and_then(|m| m.remove("error")) {
            let mut task = serde_json::to_value(&call.task).map_err(|e| A2aCall::invalid(&e.to_string()))?;
            task["status"] = json!({"state":"failed","message":{"kind":"message","role":"agent","messageId":uuid::Uuid::new_v4().to_string(),"taskId":call.task.id,"contextId":call.task.context_id,"parts":[{"kind":"data","data":{"jsonrpc_error":error}}]}});
            message["result"] = task;
        }
        let mut bound = call.call.clone();
        bound.bind(&A2aCall::task(&message)?)?;
        self.protocols.get(&payment.receipt.protocol)?.a2a_inject_receipt(
            &mut message,
            challenge,
            payment,
            Some(&call.task),
        )?;
        self.protocols.a2a_evidence(&message, self.config().max_body_bytes)?;
        if call
            .task
            .metadata
            .as_ref()
            .is_some_and(|meta| meta.get("agentvault.payment.execution_accepted") == Some(&Value::Bool(true)))
        {
            if message["result"]["metadata"].is_null() {
                message["result"]["metadata"] = json!({});
            }
            message["result"]["metadata"]["agentvault.payment.execution_accepted"] = json!(true);
        }
        call.persist(A2aCall::task(&message)?).await?;
        Ok(message)
    }
}
#[cfg(test)]
#[path = "../../../tests/payee/a2a_test.rs"]
mod tests;
