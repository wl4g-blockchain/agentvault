use std::{fmt, time::Duration};

use crate::{Error, Result};

const DEFAULT_APPROVAL_TIMEOUT: Duration = Duration::from_mins(2);
const DEFAULT_APPROVAL_POLL_INTERVAL: Duration = Duration::from_secs(1);
const DEFAULT_MAX_CHALLENGE_BYTES: usize = 256 * 1024;
const DEFAULT_MAX_RESPONSE_BYTES: usize = 2 * 1024 * 1024;

struct ProtocolDefaults;

impl ProtocolDefaults {
    fn values() -> Vec<String> {
        vec!["x402".to_owned(), "mpp".to_owned()]
    }

    fn validate(protocols: &[String]) -> Result<()> {
        if protocols.is_empty()
            || protocols.iter().any(|protocol| {
                protocol.is_empty()
                    || protocol.len() > 32
                    || protocol != &protocol.to_ascii_lowercase()
                    || !protocol
                        .bytes()
                        .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
            })
            || protocols
                .iter()
                .enumerate()
                .any(|(index, protocol)| protocols[..index].contains(protocol))
        {
            return Err(Error::InvalidArgument(
                "payment protocols must be a non-empty, unique list of safe lowercase names".to_owned(),
            ));
        }
        Ok(())
    }
}

#[derive(Clone)]
pub struct HttpConfig {
    pub base_url: String,
    pub authguard_bearer: Option<String>,
    pub request_timeout: Duration,
    pub max_response_bytes: usize,
}
impl HttpConfig {
    #[must_use]
    pub fn new(base_url: impl Into<String>) -> Self {
        Self {
            base_url: base_url.into(),
            authguard_bearer: None,
            request_timeout: Duration::from_secs(30),
            max_response_bytes: DEFAULT_MAX_RESPONSE_BYTES,
        }
    }
    #[must_use]
    pub fn with_authguard_bearer(mut self, token: impl Into<String>) -> Self {
        self.authguard_bearer = Some(token.into());
        self
    }
}
impl fmt::Debug for HttpConfig {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("HttpConfig")
            .field("base_url", &self.base_url)
            .field(
                "authguard_bearer",
                &self.authguard_bearer.as_ref().map(|_| "<redacted>"),
            )
            .field("request_timeout", &self.request_timeout)
            .field("max_response_bytes", &self.max_response_bytes)
            .finish()
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PayerConfig {
    pub scenario_id: String,
    pub approval_timeout: Duration,
    pub approval_poll_interval: Duration,
    pub delivery_retries: u8,
    pub max_challenge_bytes: usize,
    pub protocols: Vec<String>,
}

impl PayerConfig {
    pub fn new(scenario_id: impl Into<String>) -> Result<Self> {
        let config = Self {
            scenario_id: scenario_id.into(),
            approval_timeout: DEFAULT_APPROVAL_TIMEOUT,
            approval_poll_interval: DEFAULT_APPROVAL_POLL_INTERVAL,
            delivery_retries: 0,
            max_challenge_bytes: DEFAULT_MAX_CHALLENGE_BYTES,
            protocols: ProtocolDefaults::values(),
        };
        config.validate()?;
        Ok(config)
    }

    #[must_use]
    pub const fn with_approval_wait(mut self, timeout: Duration, poll_interval: Duration) -> Self {
        self.approval_timeout = timeout;
        self.approval_poll_interval = poll_interval;
        self
    }

    #[must_use]
    pub const fn with_delivery_retries(mut self, retries: u8) -> Self {
        self.delivery_retries = retries;
        self
    }

    #[must_use]
    pub const fn with_max_challenge_bytes(mut self, max_challenge_bytes: usize) -> Self {
        self.max_challenge_bytes = max_challenge_bytes;
        self
    }

    #[must_use]
    pub fn with_protocols(mut self, protocols: impl IntoIterator<Item = impl Into<String>>) -> Self {
        self.protocols = protocols.into_iter().map(Into::into).collect();
        self
    }

    pub(crate) fn validate(&self) -> Result<()> {
        if self.scenario_id.trim().is_empty() {
            return Err(Error::InvalidArgument("scenario_id cannot be blank".to_owned()));
        }
        if self.approval_timeout.is_zero()
            || self.approval_poll_interval.is_zero()
            || self.approval_poll_interval > self.approval_timeout
            || self.delivery_retries > 3
            || self.max_challenge_bytes == 0
        {
            return Err(Error::InvalidArgument(
                "payer middleware retry, timeout, or challenge limits are invalid".to_owned(),
            ));
        }
        ProtocolDefaults::validate(&self.protocols)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PayeeConfig {
    pub telemetry_enabled: bool,
    pub max_body_bytes: usize,
    pub protocols: Vec<String>,
}

impl Default for PayeeConfig {
    fn default() -> Self {
        Self {
            telemetry_enabled: true,
            max_body_bytes: 1024 * 1024,
            protocols: ProtocolDefaults::values(),
        }
    }
}

impl PayeeConfig {
    #[must_use]
    pub fn with_protocols(mut self, protocols: impl IntoIterator<Item = impl Into<String>>) -> Self {
        self.protocols = protocols.into_iter().map(Into::into).collect();
        self
    }

    pub(crate) fn validate(&self) -> Result<()> {
        if self.max_body_bytes == 0 {
            return Err(Error::InvalidArgument(
                "payee middleware body limit must be positive".to_owned(),
            ));
        }
        ProtocolDefaults::validate(&self.protocols)
    }
}

#[cfg(test)]
#[path = "../../../tests/config/config_test.rs"]
mod tests;
