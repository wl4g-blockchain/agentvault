use std::fs;
use std::os::unix::fs::PermissionsExt as _;

use axum::http::HeaderMap;
use axum::http::HeaderValue;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use hmac::Hmac;
use serde_json::json;
use sha2::Sha256;
use tempfile::TempDir;

use super::*;
use crate::config::SecretRefConfig;

const KEY: &[u8] = b"agentvault-authguard-test-context-key-minimum-32-bytes";

struct TlsScopeService;

#[tonic::async_trait]
impl crate::authguard_access_wire::access_context_service_server::AccessContextService for TlsScopeService {
    async fn resolve_scope(
        &self,
        _request: GrpcRequest<String>,
    ) -> std::result::Result<tonic::Response<String>, tonic::Status> {
        let now = PrincipalContext::epoch_seconds();
        Ok(tonic::Response::new(
            URL_SAFE_NO_PAD.encode(
                serde_json::to_vec(&json!({
                    "version": 4, "principal_id": "principal:scope-tls",
                    "issued_at_epoch_seconds": now, "expires_at_epoch_seconds": now + 30
                }))
                .unwrap(),
            ),
        ))
    }
}

#[tokio::test]
async fn scope_grpc_verifies_private_ca_and_service_san() {
    let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
    let identity = rcgen::generate_simple_self_signed(vec!["localhost".to_owned()]).unwrap();
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let (close, stopped) = tokio::sync::oneshot::channel();
    let server_identity =
        tonic::transport::Identity::from_pem(identity.cert.pem(), identity.signing_key.serialize_pem());
    let server = tokio::spawn(async move {
        tonic::transport::Server::builder()
            .tls_config(tonic::transport::ServerTlsConfig::new().identity(server_identity))
            .unwrap()
            .add_service(
                crate::authguard_access_wire::access_context_service_server::AccessContextServiceServer::new(
                    TlsScopeService,
                ),
            )
            .serve_with_incoming_shutdown(tokio_stream::wrappers::TcpListenerStream::new(listener), async {
                let _ = stopped.await;
            })
            .await
            .unwrap();
    });
    let directory = TempDir::new().unwrap();
    let ca = directory.path().join("ca.pem");
    fs::write(&ca, identity.cert.pem()).unwrap();
    fs::set_permissions(&ca, fs::Permissions::from_mode(0o600)).unwrap();
    let mut config = AuthGuardScopeResolverConfig {
        target: format!("https://localhost:{port}"),
        ca_certificate: SecretRefConfig {
            file: ca.to_string_lossy().into_owned(),
            env: String::new(),
        },
        ..Default::default()
    };
    let client = AuthGuardScopeResolver::from_config(&config).unwrap();
    assert_eq!(
        client.resolve("test-scope").await.unwrap().principal_id,
        "principal:scope-tls"
    );
    config.target = format!("https://127.0.0.1:{port}");
    assert_eq!(
        AuthGuardScopeResolver::from_config(&config)
            .unwrap()
            .resolve("test-scope")
            .await
            .err(),
        Some(PrincipalResolutionError::Unavailable)
    );
    let wrong = rcgen::generate_simple_self_signed(vec!["localhost".to_owned()]).unwrap();
    fs::write(&ca, wrong.cert.pem()).unwrap();
    config.target = format!("https://localhost:{port}");
    assert_eq!(
        AuthGuardScopeResolver::from_config(&config)
            .unwrap()
            .resolve("test-scope")
            .await
            .err(),
        Some(PrincipalResolutionError::Unavailable)
    );
    close.send(()).unwrap();
    tokio::time::timeout(std::time::Duration::from_secs(3), server)
        .await
        .unwrap()
        .unwrap();
}

fn authguard_context() -> (TempDir, PrincipalContext) {
    let directory = TempDir::new().unwrap();
    let key_path = directory.path().join("context.key");
    fs::write(&key_path, KEY).unwrap();
    fs::set_permissions(&key_path, fs::Permissions::from_mode(0o600)).unwrap();
    let config = AuthGuardIntegrationConfig {
        enabled: true,
        direct_context_hmac_key: SecretRefConfig {
            file: key_path.to_string_lossy().into_owned(),
            env: String::new(),
        },
        ..AuthGuardIntegrationConfig::default()
    };
    (directory, PrincipalContext::from_config(&config).unwrap())
}

#[test]
fn decodes_token_backed_context_with_the_same_lifetime_rules() {
    let now = PrincipalContext::epoch_seconds();
    let encoded = URL_SAFE_NO_PAD.encode(
        serde_json::to_vec(&json!({
            "version": 4,
            "principal_id": "principal:token-backed",
            "action": "agentvault.api.use",
            "resource_urn": "urn:authguard:prod:agentvault:global:example:api",
            "allow_resource_urns": ["urn:one"],
            "deny_resource_urns": [],
            "policy_revision": 1,
            "issued_at_epoch_seconds": now,
            "expires_at_epoch_seconds": now + 30
        }))
        .unwrap(),
    );

    let context = PrincipalContext::decode_access_context(&encoded, now).unwrap();
    assert_eq!(context.principal_id, "principal:token-backed");
    assert!(PrincipalContext::decode_access_context(&encoded, now + 31).is_none());
}

fn signed_context(principal: &str, issued_at: u64, expires_at: u64) -> String {
    let payload = URL_SAFE_NO_PAD.encode(
        serde_json::to_vec(&json!({
            "version": 4,
            "principal_id": principal,
            "action": "agentvault.api.use",
            "resource_urn": "urn:authguard:prod:agentvault:global:example:api",
            "allow_resource_urns": [],
            "deny_resource_urns": [],
            "policy_revision": 1,
            "issued_at_epoch_seconds": issued_at,
            "expires_at_epoch_seconds": expires_at
        }))
        .unwrap(),
    );
    let input = format!("agctx1.{payload}");
    let mut mac = Hmac::<Sha256>::new_from_slice(KEY).unwrap();
    mac.update(input.as_bytes());
    format!("{input}.{}", URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes()))
}

#[tokio::test]
async fn requires_a_valid_signed_authguard_context_when_enabled() {
    let (_directory, context) = authguard_context();
    assert_eq!(context.resolve_request(&HeaderMap::new()).await.unwrap(), None);

    let now = PrincipalContext::epoch_seconds();
    let signed = signed_context("principal:marketpulse", now, now + 30);
    let mut headers = HeaderMap::new();
    headers.insert(ACCESS_CONTEXT_HEADER, HeaderValue::from_str(&signed).unwrap());
    assert_eq!(
        context.resolve_request(&headers).await.unwrap().unwrap().as_str(),
        "principal:marketpulse"
    );

    headers.insert(
        ACCESS_CONTEXT_HEADER,
        HeaderValue::from_static("agctx1.forged.signature"),
    );
    assert_eq!(
        context.resolve_request(&headers).await,
        Err(PrincipalResolutionError::Invalid)
    );
}

#[tokio::test]
async fn rejects_expired_or_future_authguard_contexts() {
    let (_directory, context) = authguard_context();
    let now = PrincipalContext::epoch_seconds();
    for signed in [
        signed_context("principal:marketpulse", now.saturating_sub(60), now),
        signed_context("principal:marketpulse", now + 31, now + 60),
    ] {
        let mut headers = HeaderMap::new();
        headers.insert(ACCESS_CONTEXT_HEADER, HeaderValue::from_str(&signed).unwrap());
        assert_eq!(
            context.resolve_request(&headers).await,
            Err(PrincipalResolutionError::Invalid)
        );
    }
}

#[tokio::test]
async fn rejects_conflicting_or_malformed_authguard_delivery() {
    let (_directory, context) = authguard_context();
    let now = PrincipalContext::epoch_seconds();
    let mut headers = HeaderMap::new();
    headers.insert(
        ACCESS_CONTEXT_HEADER,
        HeaderValue::from_str(&signed_context("principal:marketpulse", now, now + 30)).unwrap(),
    );
    headers.insert(
        SCOPE_TOKEN_HEADER,
        HeaderValue::from_static("ags_abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"),
    );
    assert_eq!(
        context.resolve_request(&headers).await,
        Err(PrincipalResolutionError::Invalid)
    );

    headers.remove(ACCESS_CONTEXT_HEADER);
    headers.insert(SCOPE_TOKEN_HEADER, HeaderValue::from_static("malformed"));
    assert_eq!(
        context.resolve_request(&headers).await,
        Err(PrincipalResolutionError::Invalid)
    );
}

#[tokio::test]
async fn disabled_authguard_is_explicitly_unrestricted() {
    let context = PrincipalContext::from_config(&AuthGuardIntegrationConfig {
        enabled: false,
        ..AuthGuardIntegrationConfig::default()
    })
    .unwrap();
    assert_eq!(
        context
            .resolve_request(&HeaderMap::new())
            .await
            .unwrap()
            .unwrap()
            .as_str(),
        UNRESTRICTED_PRINCIPAL
    );
}

fn signed_entitlement_context(principal: &str, issued_at: u64, expires_at: u64) -> String {
    let payload = URL_SAFE_NO_PAD.encode(
        serde_json::to_vec(&json!({
            "version": 4,
            "principal_id": principal,
            "issued_at_epoch_seconds": issued_at,
            "expires_at_epoch_seconds": expires_at,
            "entitlement": [
                {
                    "urn": "urn:iam:e2e:global:agentvault:agentvault-e2e:client/abc",
                    "scope": "client.read",
                    "method": "GET",
                    "resource_filter": {
                        "table": "pay_client",
                        "field_map": {"client": "id"}
                    }
                },
                {
                    "urn": "urn:iam:e2e:global:agentvault:agentvault-e2e:client/def",
                    "scope": "client.read",
                    "method": "GET",
                    "resource_filter": {
                        "table": "pay_client",
                        "field_map": {"client": "id"}
                    }
                }
            ]
        }))
        .unwrap(),
    );
    let input = format!("agctx1.{payload}");
    let mut mac = Hmac::<Sha256>::new_from_slice(KEY).unwrap();
    mac.update(input.as_bytes());
    format!("{input}.{}", URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes()))
}

#[tokio::test]
async fn compiles_granted_entitlement_urns_into_driver_bound_row_predicates() {
    let (_directory, context) = authguard_context();
    let now = PrincipalContext::epoch_seconds();
    let signed = signed_entitlement_context("principal:marketpulse", now, now + 30);
    let mut headers = HeaderMap::new();
    headers.insert(ACCESS_CONTEXT_HEADER, HeaderValue::from_str(&signed).unwrap());
    let principal = context.resolve_request(&headers).await.unwrap().unwrap();
    assert_eq!(principal.as_str(), "principal:marketpulse");

    let scope = principal.compile_entitlement_scope("pay_client").unwrap();
    assert_eq!(
        scope.where_clause,
        "(id = $1) OR (id = $2)"
    );
    assert_eq!(scope.args, vec!["abc".to_owned(), "def".to_owned()]);
    assert!(principal.compile_entitlement_scope("pay_scenario").is_none());
}
