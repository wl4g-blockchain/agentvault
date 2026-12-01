package payer_test

import (
	"context"
	"encoding/json"
	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/config"
	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/model"
	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/payer"
	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/transport"
	"os"
	"strings"
	"testing"
)

func TestA2ARequiresAcknowledgementAndPreservesChallengeExpiry(t *testing.T) {
	raw, err := os.ReadFile("../../../tests/payment_protocol_a2a.json")
	if err != nil {
		t.Fatal(err)
	}
	var fixture struct {
		Request   json.RawMessage `json:"request"`
		Extension string          `json:"x402_extension"`
		Protocols map[string]struct {
			Challenge json.RawMessage `json:"challenge_response"`
		} `json:"protocols"`
	}
	if err = json.Unmarshal(raw, &fixture); err != nil {
		t.Fatal(err)
	}
	core, err := payer.NewPayerMiddleware(payerTransport(func(context.Context, transport.TransportRequest) (transport.TransportResponse, error) {
		t.Fatal("Vault must not be called")
		return transport.TransportResponse{}, nil
	}), config.PayerConfig{ScenarioID: "scenario"})
	if err != nil {
		t.Fatal(err)
	}
	_, err = core.AuthorizeA2A(context.Background(), model.PayerHTTPRequest{Method: "POST", URL: "https://merchant.test/a2a", Origin: "https://merchant.test", Body: fixture.Request}, model.PayerHTTPResponse{Status: 200, Body: fixture.Protocols["x402"].Challenge}, model.PayerRequestContext{RunID: "run-1"})
	if err == nil || !strings.Contains(err.Error(), "acknowledged") {
		t.Fatal("missing extension accepted", err)
	}
	if core.A2AExtensions(fixture.Extension) != fixture.Extension {
		t.Fatal("duplicate extension")
	}
	called := false
	core, err = payer.NewPayerMiddleware(payerTransport(func(_ context.Context, request transport.TransportRequest) (transport.TransportResponse, error) {
		called = true
		var body model.AuthorizePaymentRequest
		if err := json.Unmarshal(request.Body, &body); err != nil {
			t.Fatal(err)
		}
		if body.Challenge.ExpiresAt != "2000000000" || body.Challenge.Headers["payment-expires-at"] != "2000000000" {
			t.Fatal("A2A authorization lost the advertised challenge expiry")
		}
		return transport.TransportResponse{Status: 409, Body: []byte(`{"error":{"code":"PAYMENT_CONFLICT","message":"conflict"}}`)}, nil
	}), config.PayerConfig{ScenarioID: "scenario"})
	if err != nil {
		t.Fatal(err)
	}
	_, err = core.AuthorizeA2A(context.Background(), model.PayerHTTPRequest{Method: "POST", URL: "https://merchant.test/a2a", Origin: "https://merchant.test", Body: fixture.Request}, model.PayerHTTPResponse{
		Status: 200, Body: fixture.Protocols["x402"].Challenge,
		Headers: map[string]string{"X-A2A-Extensions": fixture.Extension, "Payment-Expires-At": "2000000000"},
	}, model.PayerRequestContext{RunID: "run-1"})
	if err == nil || !called {
		t.Fatalf("acknowledged A2A challenge did not reach authorization: %v", err)
	}
}
