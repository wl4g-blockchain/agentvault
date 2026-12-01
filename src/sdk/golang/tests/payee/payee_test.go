package payee_test

import (
	"context"
	"encoding/json"
	"errors"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"go.opentelemetry.io/otel"
	otelprom "go.opentelemetry.io/otel/exporters/prometheus"
	metricnoop "go.opentelemetry.io/otel/metric/noop"
	sdkmetric "go.opentelemetry.io/otel/sdk/metric"
	"go.opentelemetry.io/otel/sdk/metric/metricdata"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
	tracenoop "go.opentelemetry.io/otel/trace/noop"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"

	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/config"
	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/model"
	. "github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/payee"
	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/transport"
)

type payeeTransport func(context.Context, transport.TransportRequest) (transport.TransportResponse, error)

func (function payeeTransport) Do(ctx context.Context, request transport.TransportRequest) (transport.TransportResponse, error) {
	return function(ctx, request)
}

func TestPayeeMiddlewareRejectsInvalidPaymentBeforeSettlement(t *testing.T) {
	paths := make([]string, 0, 2)
	core, err := NewPayeeMiddleware(payeeTransport(func(_ context.Context, request transport.TransportRequest) (transport.TransportResponse, error) {
		paths = append(paths, request.Path)
		switch request.Path {
		case "/api/v1/payee/challenges":
			return transport.TransportResponse{Status: 200, Body: []byte(`{"scenario_id":"scenario","price_id":"price","resource":"mcp://marketpulse/realtime","protocol":"x402","asset":{"network":"eip155:31337","asset":"USDC","decimals":6},"amount":"1000","recipient":"0x1","nonce":"nonce","challenge_hash":"challenge","expires_at":1,"payload":{"payment_required":{}}}`)}, nil
		case "/api/v1/payee/verify":
			return transport.TransportResponse{Status: 200, Body: []byte(`{"intent":{"id":"intent","scenario_id":"scenario","run_id":"run","price_id":"price","direction":"inbound","protocol":"x402","asset":{"network":"eip155:31337","asset":"USDC","decimals":6},"recipient":"0x1","amount":"1000","settled_amount":"0","resource":"mcp://marketpulse/realtime","challenge_hash":"challenge","request_hash":"request-hash","status":"pending_settlement","reservation_status":"reserved","reserved_amount":"1000","created_at":1,"updated_at":1},"valid":false}`)}, nil
		default:
			t.Fatalf("unexpected Vault call after invalid verification: %s", request.Path)
			return transport.TransportResponse{}, nil
		}
	}), config.PayeeConfig{})
	if err != nil {
		t.Fatal(err)
	}
	_, err = core.Protect(context.Background(), model.PayeeOperation{
		ScenarioID: "scenario", RunID: "run", PriceID: "price",
		Resource: "mcp://marketpulse/realtime", Origin: "https://marketpulse.example",
		Protocol: "x402", RequestHash: "request-hash", CredentialPayload: map[string]any{"signature": "present"},
	})
	if !errors.Is(err, ErrInvalidPayment) {
		t.Fatalf("expected invalid payment, got %v", err)
	}
	if len(paths) != 2 || paths[0] != "/api/v1/payee/challenges" || paths[1] != "/api/v1/payee/verify" {
		t.Fatalf("unexpected payee state machine: %#v", paths)
	}
}

func TestPayeeMiddlewareCreatesBoundChallenge(t *testing.T) {
	core, err := NewPayeeMiddleware(payeeTransport(func(_ context.Context, request transport.TransportRequest) (transport.TransportResponse, error) {
		if request.Path != "/api/v1/payee/challenges" {
			t.Fatalf("unexpected path %s", request.Path)
		}
		return transport.TransportResponse{Status: 200, Body: []byte(`{"scenario_id":"scenario","price_id":"price","resource":"mcp://marketpulse/realtime","protocol":"x402","asset":{"network":"eip155:31337","asset":"USDC","decimals":6},"amount":"1000","recipient":"0x1","nonce":"n","challenge_hash":"hash","expires_at":1,"payload":{"payment_required":{}}}`)}, nil
	}), config.PayeeConfig{})
	if err != nil {
		t.Fatal(err)
	}
	challenge, err := core.Challenge(context.Background(), model.PayeeOperation{
		ScenarioID: "scenario", RunID: "run", PriceID: "price",
		Resource: "mcp://marketpulse/realtime", Origin: "https://marketpulse.example",
		Protocol: "x402", RequestHash: "hash",
	})
	if err != nil || challenge.ChallengeHash != "hash" {
		t.Fatalf("challenge failed: %#v %v", challenge, err)
	}
	_ = model.PaymentChallenge{}
}

func TestVerifyExecuteSettleSpansAndPrometheusMetrics(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/payment_protocol_a2a.json")
	if err != nil {
		t.Fatal(err)
	}
	var contract struct {
		Execution struct {
			Stages       []string            `json:"stages"`
			Outcomes     map[string][]string `json:"outcomes"`
			Metrics      map[string]string   `json:"metrics"`
			Challenge    json.RawMessage     `json:"challenge"`
			Verification json.RawMessage     `json:"verification"`
			Settlement   json.RawMessage     `json:"settlement"`
		} `json:"execution"`
	}
	if err := json.Unmarshal(raw, &contract); err != nil {
		t.Fatal(err)
	}
	for mode, expected := range contract.Execution.Outcomes {
		t.Run(mode, func(t *testing.T) {
			registry := prometheus.NewRegistry()
			exporter, err := otelprom.New(otelprom.WithRegisterer(registry))
			if err != nil {
				t.Fatal(err)
			}
			reader := sdkmetric.NewManualReader()
			meter := sdkmetric.NewMeterProvider(sdkmetric.WithReader(reader), sdkmetric.WithReader(exporter))
			spans := tracetest.NewInMemoryExporter()
			tracer := sdktrace.NewTracerProvider(sdktrace.WithSyncer(spans))
			otel.SetMeterProvider(meter)
			otel.SetTracerProvider(tracer)
			defer func() {
				meter.Shutdown(context.Background())
				tracer.Shutdown(context.Background())
				otel.SetMeterProvider(metricnoop.NewMeterProvider())
				otel.SetTracerProvider(tracenoop.NewTracerProvider())
			}()
			order := []string{}
			wire := payeeTransport(func(_ context.Context, request transport.TransportRequest) (transport.TransportResponse, error) {
				if strings.HasSuffix(request.Path, "/challenges") {
					return transport.TransportResponse{Status: 200, Body: contract.Execution.Challenge}, nil
				}
				phase := request.Path[strings.LastIndex(request.Path, "/")+1:]
				order = append(order, phase)
				if phase == "verify" {
					var value map[string]any
					json.Unmarshal(contract.Execution.Verification, &value)
					value["valid"] = mode != "verification_rejected"
					body, _ := json.Marshal(value)
					return transport.TransportResponse{Status: 200, Body: body}, nil
				}
				if mode == "settlement_unknown" {
					return transport.TransportResponse{}, errors.New("settlement response lost")
				}
				return transport.TransportResponse{Status: 200, Body: contract.Execution.Settlement}, nil
			})
			core, err := NewPayeeMiddleware(wire, config.PayeeConfig{})
			if err != nil {
				t.Fatal(err)
			}
			outcome, err := core.Protect(context.Background(), model.PayeeOperation{ScenarioID: "scenario", RunID: "run-1", PriceID: "price", Resource: "https://merchant.test/a2a", Origin: "https://merchant.test", Protocol: "x402", RequestHash: "request-1", CredentialPayload: map[string]any{"signature": "present"}}, func(_ context.Context, verification *model.PaymentVerification) (bool, error) {
				if !reflect.DeepEqual(order, []string{"verify"}) || verification.Intent.ID != "intent-1" {
					t.Fatal("execute preceded verification")
				}
				order = append(order, "execute")
				if mode == "execution_exception" {
					return false, errors.New("sensitive execution detail")
				}
				return mode != "execution_failed", nil
			})
			wantsError := mode == "verification_rejected" || mode == "execution_exception" || mode == "settlement_unknown"
			if (err != nil) != wantsError {
				t.Fatalf("unexpected outcome: %#v %v", outcome, err)
			}
			wantedOrder := []string{"verify", "execute", "settle"}
			if mode == "verification_rejected" {
				wantedOrder = wantedOrder[:1]
			} else if strings.HasPrefix(mode, "execution_") {
				wantedOrder = wantedOrder[:2]
			}
			if !reflect.DeepEqual(order, wantedOrder) {
				t.Fatalf("unexpected sequence: %v", order)
			}
			var collected metricdata.ResourceMetrics
			if err := reader.Collect(context.Background(), &collected); err != nil {
				t.Fatal(err)
			}
			actual := map[string]string{}
			for _, scope := range collected.ScopeMetrics {
				for _, metric := range scope.Metrics {
					if metric.Name == contract.Execution.Metrics["operations"] {
						for _, point := range metric.Data.(metricdata.Sum[int64]).DataPoints {
							phase, _ := point.Attributes.Value("phase")
							result, _ := point.Attributes.Value("outcome")
							actual[phase.AsString()] = result.AsString()
							if point.Value != 1 || point.Attributes.Len() != 3 {
								t.Fatal("metric cardinality or count drifted")
							}
						}
					}
					if metric.Name == contract.Execution.Metrics["active"] {
						for _, point := range metric.Data.(metricdata.Sum[int64]).DataPoints {
							if point.Value != 0 {
								t.Fatal("active operation leaked")
							}
						}
					}
				}
			}
			for index, phase := range contract.Execution.Stages {
				if actual[phase] != expected[index] {
					t.Fatalf("%s: %s != %s", phase, actual[phase], expected[index])
				}
			}
			phaseSpans := []string{}
			traceIDs := map[string]bool{}
			for _, span := range spans.GetSpans() {
				traceIDs[span.SpanContext.TraceID().String()] = true
				for _, item := range span.Attributes {
					if string(item.Key) == "phase" {
						phaseSpans = append(phaseSpans, item.Value.AsString())
					}
					if strings.Contains(item.Value.Emit(), "sensitive execution detail") {
						t.Fatal("sensitive span data")
					}
				}
			}
			if !reflect.DeepEqual(phaseSpans, wantedOrder) || len(traceIDs) != 1 {
				t.Fatalf("span hierarchy drifted: %v", phaseSpans)
			}
			response := httptest.NewRecorder()
			promhttp.HandlerFor(registry, promhttp.HandlerOpts{}).ServeHTTP(response, httptest.NewRequest("GET", "/metrics", nil))
			text := response.Body.String()
			if !strings.Contains(text, "agentvault_sdk_payee_stage_operations") || !strings.Contains(text, "agentvault_sdk_payee_stage_duration") || strings.Contains(text, "run-1") {
				t.Fatal("Prometheus export drifted")
			}
		})
	}
}
