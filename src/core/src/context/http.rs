//! HTTP listener and identity/timeout middleware over pre-registered API routes.
use crate::{
    apm::trace_http_request,
    apm::AgentVaultMetrics,
    config::{ServerConfig, ServerTlsConfig},
    util::api_error::ApiError,
    util::principal_context::PrincipalContext,
    util::principal_context::PrincipalResolutionError,
    util::runtime::RuntimeComponent,
    util::runtime::Shutdown,
    util::secret::SecretReader,
};
use anyhow::Context as _;
use async_trait::async_trait;
use axum::{
    body::Body, extract::DefaultBodyLimit, extract::MatchedPath, extract::Request, extract::State, http::StatusCode,
    middleware, middleware::Next, response::IntoResponse, response::Response, Router,
};
use std::{future::Future, time::Duration};
#[derive(Clone)]
struct ApiMiddlewareState {
    principal_context: PrincipalContext,
    timeout: Duration,
    metrics: AgentVaultMetrics,
}

pub struct HttpApiServer {
    config: ServerConfig,
    router: Router,
}

impl HttpApiServer {
    #[must_use]
    pub fn new(
        config: ServerConfig,
        principal_context: PrincipalContext,
        endpoints: Router,
        metrics: AgentVaultMetrics,
    ) -> Self {
        let middleware_state = ApiMiddlewareState {
            principal_context,
            timeout: config.request.timeout,
            metrics,
        };
        let routes = if config.context_path == "/" {
            endpoints
        } else {
            Router::new().nest(&config.context_path, endpoints)
        }
        .layer(DefaultBodyLimit::max(config.request.max_body_bytes))
        .layer(middleware::from_fn(trace_http_request))
        .layer(middleware::from_fn_with_state(
            middleware_state,
            ApiMiddlewareState::enforce_api_policy,
        ));
        Self { config, router: routes }
    }

    async fn serve(self, shutdown: Shutdown) -> anyhow::Result<()> {
        let address = std::net::SocketAddr::new(self.config.host, self.config.port);
        HttpListener::serve(address, self.router, &self.config.tls, shutdown).await
    }
}

/// Shared API/management transport. TLS authenticates the server, without client certificates.
pub(crate) struct HttpListener;

impl HttpListener {
    pub(crate) async fn serve(
        address: std::net::SocketAddr,
        router: Router,
        tls: &ServerTlsConfig,
        mut shutdown: Shutdown,
    ) -> anyhow::Result<()> {
        let listener = tokio::net::TcpListener::bind(address)
            .await
            .with_context(|| format!("bind HTTP listener {address}"))?;
        Self::serve_bound(listener, router, tls, async move { shutdown.cancelled().await }).await
    }

    async fn serve_bound(
        listener: tokio::net::TcpListener,
        router: Router,
        tls: &ServerTlsConfig,
        shutdown: impl Future<Output = ()> + Send + 'static,
    ) -> anyhow::Result<()> {
        tracing::info!(server.address = %listener.local_addr()?, tls.enabled = tls.enabled, "AgentVault listener bound");
        if !tls.enabled {
            return axum::serve(listener, router)
                .with_graceful_shutdown(shutdown)
                .await
                .context("serve HTTP");
        }
        let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
        let certificate = SecretReader::read_ref(&tls.certificate, "TLS certificate", 64 * 1024)?;
        let key = SecretReader::read_ref(&tls.private_key, "TLS private key", 64 * 1024)?;
        let identity =
            axum_server::tls_rustls::RustlsConfig::from_pem(certificate.as_bytes().to_vec(), key.as_bytes().to_vec())
                .await
                .context("load HTTPS identity")?;
        let handle = axum_server::Handle::new();
        let server = axum_server::from_tcp_rustls(listener.into_std()?, identity)?
            .handle(handle.clone())
            .serve(router.into_make_service());
        tokio::pin!(server);
        tokio::select! {
            result = &mut server => result.context("serve HTTPS"),
            () = shutdown => {
                handle.graceful_shutdown(None);
                server.await.context("drain HTTPS")
            }
        }
    }
}

#[async_trait]
impl RuntimeComponent for HttpApiServer {
    fn name(&self) -> &'static str {
        "HTTP API"
    }

    async fn run(self: Box<Self>, shutdown: Shutdown) -> anyhow::Result<()> {
        self.serve(shutdown).await
    }
}

#[cfg(test)]
#[path = "../../tests/util/http_test.rs"]
mod tests;

impl ApiMiddlewareState {
    async fn enforce_api_policy(
        State(state): State<ApiMiddlewareState>,
        request: Request<Body>,
        next: Next,
    ) -> Response {
        let route = request
            .extensions()
            .get::<MatchedPath>()
            .map_or_else(|| request.uri().path().to_owned(), |path| path.as_str().to_owned());
        let method = request.method().as_str().to_owned();
        let principal = match state.principal_context.resolve_request(request.headers()).await {
            Ok(Some(principal)) => principal,
            Ok(None) | Err(PrincipalResolutionError::Invalid) => {
                let response = ApiError::unauthorized().into_response();
                state.metrics.record_http(&route, &method, response.status().as_u16());
                return response;
            }
            Err(PrincipalResolutionError::Unavailable) => {
                let response = ApiError::dependency_unavailable().into_response();
                state.metrics.record_http(&route, &method, response.status().as_u16());
                return response;
            }
        };
        let mut request = request;
        request.extensions_mut().insert(principal);
        let response = match tokio::time::timeout(state.timeout, next.run(request)).await {
            Ok(response) => response,
            Err(_) => (StatusCode::REQUEST_TIMEOUT, "request timed out").into_response(),
        };
        state.metrics.record_http(&route, &method, response.status().as_u16());
        response
    }
}
