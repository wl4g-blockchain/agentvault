use crate::{PayeeMiddleware, PayeeOperation, ProtectionOutcome, Result, VaultTransport};

#[derive(Clone, Debug, PartialEq)]
pub struct StandardPayeeRequest {
    pub operation: PayeeOperation,
}

/// Framework-neutral adapter for custom Rust HTTP/MCP servers.
#[derive(Clone)]
pub struct StandardPayeeMiddleware<T> {
    core: PayeeMiddleware<T>,
}

impl<T> StandardPayeeMiddleware<T> {
    #[must_use]
    pub const fn new(core: PayeeMiddleware<T>) -> Self {
        Self { core }
    }
}

impl<T: VaultTransport> StandardPayeeMiddleware<T> {
    pub async fn handle<F, Fut>(&self, request: &StandardPayeeRequest, execute: F) -> Result<ProtectionOutcome>
    where
        F: FnOnce(crate::PaymentVerification) -> Fut,
        Fut: std::future::Future<Output = Result<bool>>,
    {
        self.core.protect(&request.operation, execute).await
    }
}

#[cfg(test)]
#[path = "../../../tests/payee/standard_test.rs"]
mod tests;
