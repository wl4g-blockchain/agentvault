package transport

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/config"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/codes"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/trace"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"sync/atomic"
)

type HttpVaultTransport struct {
	client *http.Client
	config config.HttpConfig
	closed atomic.Bool
}

func NewHttpVaultTransport(settings config.HttpConfig) (*HttpVaultTransport, error) {
	settings.ApplyDefaults()
	if e := settings.Validate(); e != nil {
		return nil, e
	}
	settings.BaseURL = strings.TrimRight(settings.BaseURL, "/")
	return &HttpVaultTransport{config: settings, client: &http.Client{Timeout: settings.RequestTimeout, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}, nil
}
func (t *HttpVaultTransport) Do(ctx context.Context, request TransportRequest) (result TransportResponse, resultErr error) {
	parent := trace.SpanContextFromContext(ctx)
	ctx, span := otel.Tracer("agentvault.sdk").Start(ctx, "agentvault.sdk.transport.http", trace.WithSpanKind(trace.SpanKindClient))
	defer func() {
		if resultErr != nil || result.Status >= 400 {
			span.SetStatus(codes.Error, "Vault HTTP request failed")
		} else {
			span.SetStatus(codes.Ok, "")
		}
		span.SetAttributes(attribute.Int("http.response.status_code", result.Status))
		span.End()
	}()
	if t.closed.Load() {
		return TransportResponse{}, errors.New("AgentVault HTTP transport is closed")
	}
	if !strings.HasPrefix(request.Path, "/api/v1/") || strings.Contains(request.Path, "\\") || len(request.Body) > t.config.MaxResponseBytes {
		return TransportResponse{}, errors.New("invalid AgentVault HTTP request")
	}
	var producer producerTraceContext
	var e error
	current := span.SpanContext()
	if current.IsValid() && (current.SpanID() != parent.SpanID() || span.IsRecording()) {
		headers := map[string]string{}
		for key, value := range request.Headers {
			headers[key] = value
		}
		propagation.TraceContext{}.Inject(ctx, propagation.MapCarrier(headers))
		parentID := ""
		if parent.IsValid() && parent.SpanID() != current.SpanID() {
			parentID = parent.SpanID().String()
		}
		producer = producerTraceContext{traceID: current.TraceID().String(), spanID: current.SpanID().String(), parentSpanID: parentID, headers: headers}
	} else {
		if parent.IsValid() {
			headers := map[string]string{}
			for key, value := range request.Headers {
				headers[key] = value
			}
			propagation.TraceContext{}.Inject(trace.ContextWithSpanContext(ctx, parent), propagation.MapCarrier(headers))
			request.Headers = headers
		}
		producer, e = request.producerTraceContext()
		if e != nil {
			return TransportResponse{}, e
		}
	}
	r, e := http.NewRequestWithContext(ctx, string(request.Method), t.config.BaseURL+request.Path, bytes.NewReader(request.Body))
	if e != nil {
		return TransportResponse{}, e
	}
	for k, v := range producer.headers {
		r.Header.Set(k, v)
	}
	if t.config.AuthguardBearer != "" {
		r.Header.Set("Authorization", "Bearer "+t.config.AuthguardBearer)
	}
	slog.Info("agentvault.sdk.transport.http.produced", "trace_id", producer.traceID, "span_id", producer.spanID, "parent_id", producer.parentSpanID)
	response, e := t.client.Do(r)
	if e != nil {
		return TransportResponse{}, fmt.Errorf("AgentVault HTTP request failed: %w", e)
	}
	defer response.Body.Close()
	body, e := io.ReadAll(io.LimitReader(response.Body, int64(t.config.MaxResponseBytes)+1))
	if e != nil {
		return TransportResponse{}, e
	}
	if len(body) > t.config.MaxResponseBytes {
		return TransportResponse{}, errors.New("AgentVault HTTP response exceeds configured limit")
	}
	headers := map[string]string{}
	for k, v := range response.Header {
		if len(v) > 0 {
			headers[strings.ToLower(k)] = v[0]
		}
	}
	return TransportResponse{Status: response.StatusCode, Headers: headers, Body: body}, nil
}
func (t *HttpVaultTransport) Close() error {
	if !t.closed.Swap(true) {
		t.client.CloseIdleConnections()
	}
	return nil
}

func (t *HttpVaultTransport) String() string {
	return "HttpVaultTransport{Config:" + t.config.String() + "}"
}
func (t *HttpVaultTransport) GoString() string { return t.String() }
