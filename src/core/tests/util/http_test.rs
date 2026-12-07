use super::*;

#[test]
fn http_component_uses_the_configured_service_boundary() {
    let authguard = crate::config::AuthGuardIntegrationConfig {
        enabled: false,
        ..Default::default()
    };
    let server = HttpApiServer::new(
        crate::config::ServerConfig::default(),
        PrincipalContext::from_config(&authguard).unwrap(),
        Router::new(),
        AgentVaultMetrics::default(),
    );
    assert_eq!(RuntimeComponent::name(&server), "HTTP API");
}

#[tokio::test]
async fn https_listener_verifies_identity_rejects_plaintext_and_drains() {
    use crate::config::SecretRefConfig;
    use std::{fs, os::unix::fs::PermissionsExt as _};
    let identity = rcgen::generate_simple_self_signed(vec!["localhost".to_owned()]).unwrap();
    let directory = tempfile::TempDir::new().unwrap();
    let certificate = directory.path().join("server.pem");
    let key = directory.path().join("key.pem");
    fs::write(&certificate, identity.cert.pem()).unwrap();
    fs::write(&key, identity.signing_key.serialize_pem()).unwrap();
    for file in [&certificate, &key] {
        fs::set_permissions(file, fs::Permissions::from_mode(0o600)).unwrap();
    }
    let config = ServerTlsConfig {
        enabled: true,
        certificate: SecretRefConfig {
            file: certificate.to_string_lossy().into_owned(),
            env: String::new(),
        },
        private_key: SecretRefConfig {
            file: key.to_string_lossy().into_owned(),
            env: String::new(),
        },
    };
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let (close, stopped) = tokio::sync::oneshot::channel();
    let server = tokio::spawn(async move {
        HttpListener::serve_bound(
            listener,
            Router::new().route("/healthz", axum::routing::get(|| async { "ready" })),
            &config,
            async move {
                let _ = stopped.await;
            },
        )
        .await
        .unwrap();
    });
    let client = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(3))
        .add_root_certificate(reqwest::Certificate::from_pem(identity.cert.pem().as_bytes()).unwrap())
        .build()
        .unwrap();
    let url = format!("https://localhost:{port}/healthz");
    assert_eq!(client.get(&url).send().await.unwrap().status(), StatusCode::OK);
    assert!(client
        .get(format!("http://localhost:{port}/healthz"))
        .send()
        .await
        .is_err());
    assert!(client
        .get(format!("https://127.0.0.1:{port}/healthz"))
        .send()
        .await
        .is_err());
    assert!(reqwest::Client::builder()
        .no_proxy()
        .build()
        .unwrap()
        .get(&url)
        .send()
        .await
        .is_err());
    close.send(()).unwrap();
    tokio::time::timeout(Duration::from_secs(3), server)
        .await
        .unwrap()
        .unwrap();
}
