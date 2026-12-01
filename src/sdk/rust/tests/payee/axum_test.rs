use super::AxumRequest;
use crate::AxumPayeeRoute;
use axum::http::Method;

#[test]
fn axum_adapter_binds_an_exact_mcp_tool() {
    let route = AxumPayeeRoute::mcp_tool(
        "/mcp",
        "marketpulse.realtime",
        "scenario",
        "price",
        "mcp://marketpulse/realtime",
        "https://marketpulse.example",
    );
    assert_eq!(route.method, Method::POST);
    assert_eq!(route.mcp_tool.as_deref(), Some("marketpulse.realtime"));
    assert!(AxumRequest::is_mcp_tool_call(
        br#"{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"marketpulse.realtime"}}"#,
        "marketpulse.realtime",
    ));
    assert!(!AxumRequest::is_mcp_tool_call(
        br#"{"jsonrpc":"2.0","method":"tools/call","params":{"name":"marketpulse.yesterday"}}"#,
        "marketpulse.realtime",
    ));
    assert!(!AxumRequest::is_mcp_tool_call(
        br#"{"jsonrpc":"1.0","id":1,"method":"tools/call","params":{"name":"marketpulse.realtime"}}"#,
        "marketpulse.realtime",
    ));
}

#[derive(Clone)]
struct NoopTransport;
impl crate::VaultTransport for NoopTransport {
    fn send(
        &self,
        _: crate::TransportRequest,
    ) -> impl std::future::Future<Output = Result<crate::TransportResponse, crate::TransportError>> + Send {
        std::future::ready(Err(crate::TransportError::new("Vault must not be called")))
    }
}

#[tokio::test]
async fn rejects_encoded_or_forged_execution_before_settlement() {
    use super::{AxumProtocolResponse, McpCall};
    let core = crate::PayeeMiddleware::new(NoopTransport, crate::PayeeConfig::default()).unwrap();
    for kind in ["encoded", "root_evidence"] {
        let mut call = McpCall {
            a2a: None,
            id: serde_json::json!(1),
            meta: serde_json::json!({}),
            canonical_body: vec![],
        };
        let mut message = serde_json::json!({"jsonrpc":"2.0","id":1,"result":{"content":[]}});
        if kind == "root_evidence" {
            message["_meta"] = serde_json::json!({"x402/payment-response":{}});
        }
        let mut response = axum::http::Response::builder().header("content-type", "application/json");
        if kind == "encoded" {
            response = response.header("content-encoding", "gzip");
        }
        let (parts, ()) = response.body(()).unwrap().into_parts();
        assert!(
            AxumProtocolResponse::accepted(&core, Some(&mut call), &parts, &serde_json::to_vec(&message).unwrap())
                .await
                .is_err(),
            "{kind}"
        );
    }
}
