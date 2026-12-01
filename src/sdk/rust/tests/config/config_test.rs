use std::time::Duration;

use super::*;

#[test]
fn role_configuration_validates_limits_and_redacts_edge_secrets() {
    let config = PayerConfig::new("scenario")
        .expect("valid payer configuration")
        .with_approval_wait(Duration::from_secs(5), Duration::from_secs(1));
    assert!(config.validate().is_ok());
    assert!(config.with_delivery_retries(4).validate().is_err());
    assert!(PayerConfig::new("scenario")
        .expect("config")
        .with_protocols(["x402", "x402"])
        .validate()
        .is_err());
    assert!(PayeeConfig {
        telemetry_enabled: true,
        max_body_bytes: 0,
        ..PayeeConfig::default()
    }
    .validate()
    .is_err());

    let http = HttpConfig::new("https://vault.example").with_authguard_bearer("edge-secret");
    assert!(!format!("{http:?}").contains("edge-secret"));
}
