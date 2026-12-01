use std::{
    collections::BTreeMap,
    future::{ready, Future},
    sync::{Arc, Mutex},
};

use crate::{
    Error, PayeeConfig, PayeeMiddleware, PayeeOperation, TransportError, TransportRequest, TransportResponse,
    VaultTransport,
};

#[derive(Clone, Default)]
struct RejectingTransport(Arc<Mutex<Vec<String>>>);

impl VaultTransport for RejectingTransport {
    fn send(
        &self,
        request: TransportRequest,
    ) -> impl Future<Output = std::result::Result<TransportResponse, TransportError>> + Send {
        self.0.lock().expect("paths").push(request.path.clone());
        let body = match request.path.as_str() {
            "/api/v1/payee/challenges" => {
                br#"{"scenario_id":"scenario","price_id":"price","resource":"mcp://marketpulse/realtime","protocol":"x402","asset":{"network":"eip155:31337","asset":"USDC","decimals":6},"amount":"1000","recipient":"0x1","nonce":"nonce","challenge_hash":"challenge","expires_at":1,"payload":{"payment_required":{}}}"#.to_vec()
            }
            "/api/v1/payee/verify" => {
                br#"{"intent":{"id":"intent","scenario_id":"scenario","run_id":"run","price_id":"price","direction":"inbound","protocol":"x402","asset":{"network":"eip155:31337","asset":"USDC","decimals":6},"recipient":"0x1","amount":"1000","settled_amount":"0","resource":"mcp://marketpulse/realtime","challenge_hash":"challenge","request_hash":"request-hash","status":"pending_settlement","reservation_status":"reserved","reserved_amount":"1000","created_at":1,"updated_at":1},"valid":false}"#.to_vec()
            }
            other => return ready(Err(TransportError::new(format!("unexpected Vault call: {other}")))),
        };
        ready(Ok(TransportResponse {
            status: 200,
            headers: std::collections::BTreeMap::new(),
            body,
        }))
    }
}

#[test]
fn payee_reuses_the_run_across_all_phases() {
    let operation = PayeeOperation {
        scenario_id: "scenario".to_owned(),
        run_id: "run".to_owned(),
        price_id: "price".to_owned(),
        resource: "mcp://marketpulse/realtime".to_owned(),
        origin: "https://marketpulse.example".to_owned(),
        protocol: "x402".to_owned(),
        request_hash: "hash".to_owned(),
        credential_payload: None,
    };
    assert_eq!(operation.run_id, "run");
}

#[tokio::test]
async fn payee_rejects_invalid_payment_before_settlement() {
    let transport = RejectingTransport::default();
    let paths = Arc::clone(&transport.0);
    let middleware = PayeeMiddleware::new(transport, PayeeConfig::default()).expect("middleware");
    let error = middleware
        .protect(
            &PayeeOperation {
                scenario_id: "scenario".to_owned(),
                run_id: "run".to_owned(),
                price_id: "price".to_owned(),
                resource: "mcp://marketpulse/realtime".to_owned(),
                origin: "https://marketpulse.example".to_owned(),
                protocol: "x402".to_owned(),
                request_hash: "request-hash".to_owned(),
                credential_payload: Some(serde_json::json!({"signature": "present"})),
            },
            |_| async { panic!("invalid verification must not execute business") },
        )
        .await
        .expect_err("invalid payment");
    assert!(matches!(error, Error::Api { status: 402, .. }));
    assert_eq!(
        *paths.lock().expect("paths"),
        vec!["/api/v1/payee/challenges".to_owned(), "/api/v1/payee/verify".to_owned()]
    );
}

#[derive(Clone)]
struct SequenceTransport {
    mode: String,
    contract: serde_json::Value,
    order: Arc<Mutex<Vec<String>>>,
}
impl VaultTransport for SequenceTransport {
    fn send(
        &self,
        request: TransportRequest,
    ) -> impl Future<Output = std::result::Result<TransportResponse, TransportError>> + Send {
        let phase = request.path.rsplit('/').next().unwrap();
        let body = if phase == "challenges" {
            self.contract["challenge"].clone()
        } else {
            self.order.lock().unwrap().push(phase.into());
            if phase == "verify" {
                let mut value = self.contract["verification"].clone();
                value["valid"] = serde_json::json!(self.mode != "verification_rejected");
                value
            } else if self.mode == "settlement_unknown" {
                return ready(Err(TransportError::timeout("settlement response lost")));
            } else {
                self.contract["settlement"].clone()
            }
        };
        ready(Ok(TransportResponse {
            status: 200,
            headers: BTreeMap::new(),
            body: serde_json::to_vec(&body).unwrap(),
        }))
    }
}

// Other Rust tests run concurrently; their measurements must not enter this
// test's provider. The adapter uses the official MeterProvider SPI unchanged.
#[derive(Clone)]
struct OwnerMeter {
    owner: std::thread::ThreadId,
    provider: opentelemetry_sdk::metrics::SdkMeterProvider,
}
impl opentelemetry::metrics::MeterProvider for OwnerMeter {
    fn meter_with_scope(&self, scope: opentelemetry::InstrumentationScope) -> opentelemetry::metrics::Meter {
        if std::thread::current().id() == self.owner {
            self.provider.meter_with_scope(scope)
        } else {
            opentelemetry::metrics::noop::NoopMeterProvider::new().meter_with_scope(scope)
        }
    }
}

#[tokio::test]
async fn verify_execute_settle_export_spans_and_metrics_for_every_outcome() {
    use opentelemetry::global;
    use opentelemetry_sdk::metrics::SdkMeterProvider;
    use opentelemetry_sdk::trace::{InMemorySpanExporter, SdkTracerProvider};
    let document: serde_json::Value =
        serde_json::from_str(include_str!("../../../tests/payment_protocol_a2a.json")).unwrap();
    let mut contract = document["execution"].clone();
    contract["verification"]["intent"]["run_id"] = serde_json::json!("metrics-run");
    contract["settlement"]["intent"]["run_id"] = serde_json::json!("metrics-run");
    for (mode, outcomes) in contract["outcomes"].as_object().unwrap() {
        let exporter = opentelemetry_sdk::metrics::InMemoryMetricExporterBuilder::new()
            .with_temporality(opentelemetry_sdk::metrics::Temporality::Cumulative)
            .build();
        let meter = SdkMeterProvider::builder()
            .with_periodic_exporter(exporter.clone())
            .build();
        global::set_meter_provider(OwnerMeter {
            owner: std::thread::current().id(),
            provider: meter.clone(),
        });
        let spans = InMemorySpanExporter::default();
        let tracer = SdkTracerProvider::builder().with_simple_exporter(spans.clone()).build();
        global::set_tracer_provider(tracer.clone());
        let order = Arc::new(Mutex::new(vec![]));
        let wire = SequenceTransport {
            mode: mode.clone(),
            contract: contract.clone(),
            order: order.clone(),
        };
        let core = PayeeMiddleware::new(wire, PayeeConfig::default()).unwrap();
        let operation = PayeeOperation {
            scenario_id: "scenario".into(),
            run_id: "metrics-run".into(),
            price_id: "price".into(),
            resource: "https://merchant.test/a2a".into(),
            origin: "https://merchant.test".into(),
            protocol: "x402".into(),
            request_hash: "request-1".into(),
            credential_payload: Some(serde_json::json!({"signature":"present"})),
        };
        let result = core
            .protect(&operation, |verification| {
                let order = order.clone();
                let mode = mode.clone();
                async move {
                    assert_eq!(*order.lock().unwrap(), vec!["verify"]);
                    assert_eq!(verification.intent.id, "intent-1");
                    order.lock().unwrap().push("execute".into());
                    if mode == "execution_exception" {
                        return Err(Error::Transport("sensitive execution detail".into()));
                    }
                    Ok(mode != "execution_failed")
                }
            })
            .await;
        assert_eq!(
            result.is_err(),
            matches!(
                mode.as_str(),
                "verification_rejected" | "execution_exception" | "settlement_unknown"
            )
        );
        let expected = if mode == "verification_rejected" {
            vec!["verify"]
        } else if mode.starts_with("execution_") {
            vec!["verify", "execute"]
        } else {
            vec!["verify", "execute", "settle"]
        };
        assert_eq!(*order.lock().unwrap(), expected);
        meter.force_flush().unwrap();
        let finished = exporter.get_finished_metrics().unwrap();
        assert_stage_metrics(&finished, &contract, outcomes);
        assert_stage_spans(&spans, &expected);
        meter.shutdown().unwrap();
        tracer.shutdown().unwrap();
    }
}

fn assert_stage_metrics(
    finished: &[opentelemetry_sdk::metrics::data::ResourceMetrics],
    contract: &serde_json::Value,
    outcomes: &serde_json::Value,
) {
    use opentelemetry_sdk::metrics::data::{AggregatedMetrics, MetricData};
    let mut actual = std::collections::BTreeMap::new();
    for resource in finished {
        for scope in resource.scope_metrics() {
            for metric in scope.metrics() {
                if metric.name() == contract["metrics"]["operations"].as_str().unwrap() {
                    let AggregatedMetrics::U64(MetricData::Sum(sum)) = metric.data() else {
                        panic!("operations must be a counter")
                    };
                    for point in sum.data_points() {
                        let labels: std::collections::BTreeMap<_, _> = point
                            .attributes()
                            .map(|item| (item.key.as_str().to_owned(), item.value.to_string()))
                            .collect();
                        assert_eq!(labels.len(), 3);
                        assert_eq!(point.value(), 1);
                        actual.insert(labels["phase"].clone(), labels["outcome"].clone());
                    }
                }
                if metric.name() == contract["metrics"]["active"].as_str().unwrap() {
                    let AggregatedMetrics::I64(MetricData::Sum(sum)) = metric.data() else {
                        panic!("active must be an up/down counter")
                    };
                    assert!(sum.data_points().all(|point| point.value() == 0));
                }
                if metric.name() == contract["metrics"]["duration"].as_str().unwrap() {
                    let AggregatedMetrics::F64(MetricData::Histogram(histogram)) = metric.data() else {
                        panic!("duration must be a histogram")
                    };
                    assert!(histogram
                        .data_points()
                        .all(|point| point.count() == 1 && point.sum() >= 0.0));
                }
            }
        }
    }
    for (index, phase) in contract["stages"].as_array().unwrap().iter().enumerate() {
        assert_eq!(actual[phase.as_str().unwrap()], outcomes[index].as_str().unwrap());
    }
}

fn assert_stage_spans(spans: &opentelemetry_sdk::trace::InMemorySpanExporter, expected: &[&str]) {
    let completed = spans.get_finished_spans().unwrap();
    let completed: Vec<_> = completed
        .iter()
        .filter(|span| {
            span.attributes
                .iter()
                .any(|item| item.key.as_str() == "run_id" && item.value.to_string() == "metrics-run")
        })
        .collect();
    let phases: Vec<_> = completed
        .iter()
        .filter_map(|span| {
            span.attributes
                .iter()
                .find(|item| item.key.as_str() == "phase")
                .map(|item| item.value.to_string())
        })
        .collect();
    assert_eq!(phases, expected);
    assert_eq!(
        completed
            .iter()
            .map(|span| span.span_context.trace_id())
            .collect::<std::collections::HashSet<_>>()
            .len(),
        1
    );
    assert!(!format!("{completed:?}").contains("sensitive execution detail"));
}
