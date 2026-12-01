package payee

import (
	"bufio"
	"errors"
	"net"
	"net/http"

	"github.com/gin-gonic/gin"
	"github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk/model"
)

const defaultMaxBodyBytes = int64(1024 * 1024)
const settlementContextKey = "agentvault.settled_payment"
const verificationContextKey = "agentvault.verified_payment"

// Gin reuses the standard HTTP route contract and payment workflow.
type GinPayeeRoute = StandardPayeeRoute

func NewMCPToolRoute(path, tool, scenarioID, priceID, resource, origin string) GinPayeeRoute {
	return NewMCPToolRouteWithProtocol(path, tool, scenarioID, priceID, resource, origin, "x402")
}
func NewMCPToolRouteWithProtocol(path, tool, scenarioID, priceID, resource, origin, protocolName string) GinPayeeRoute {
	return NewStandardMCPToolRouteWithProtocol(path, tool, scenarioID, priceID, resource, origin, protocolName)
}

type GinPayeeMiddleware struct {
	*PayeeMiddleware
	routes       []GinPayeeRoute
	maxBodyBytes int64
}

func NewGinPayeeMiddleware(core *PayeeMiddleware, routes ...GinPayeeRoute) *GinPayeeMiddleware {
	return &GinPayeeMiddleware{PayeeMiddleware: core, routes: routes, maxBodyBytes: defaultMaxBodyBytes}
}
func (middleware *GinPayeeMiddleware) WithMaxBodyBytes(limit int64) *GinPayeeMiddleware {
	middleware.maxBodyBytes = limit
	return middleware
}
func (middleware *GinPayeeMiddleware) Handler() gin.HandlerFunc {
	return func(ctx *gin.Context) {
		protected := false
		for _, route := range middleware.routes {
			if route.Method == ctx.Request.Method && route.Path == ctx.Request.URL.Path {
				protected = true
				break
			}
		}
		if !protected {
			ctx.Next()
			return
		}
		standard := NewStdHttpMiddleware(middleware.PayeeMiddleware, middleware.routes...).WithMaxBodyBytes(middleware.maxBodyBytes)
		next := http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
			original := ctx.Writer
			ctx.Request = request
			if value, ok := standard.VerificationFromRequest(request); ok {
				ctx.Set(verificationContextKey, value)
			}
			ctx.Writer = &ginResponseWriter{ResponseWriter: original, writer: writer}
			defer func() { ctx.Writer = original }()
			ctx.Next()
		})
		standard.Handler(next).ServeHTTP(ctx.Writer, ctx.Request)
		ctx.Abort()
	}
}

// The bridge buffers all Gin writes through the same bounded HTTP capture.
type ginResponseWriter struct {
	gin.ResponseWriter
	writer http.ResponseWriter
	status int
	size   int
}

func (writer *ginResponseWriter) Header() http.Header { return writer.writer.Header() }
func (writer *ginResponseWriter) WriteHeader(status int) {
	writer.status = status
	writer.writer.WriteHeader(status)
}
func (writer *ginResponseWriter) WriteHeaderNow() {
	if writer.status == 0 {
		writer.WriteHeader(200)
	}
}
func (writer *ginResponseWriter) Write(value []byte) (int, error) {
	writer.WriteHeaderNow()
	count, err := writer.writer.Write(value)
	writer.size += count
	return count, err
}
func (writer *ginResponseWriter) WriteString(value string) (int, error) {
	return writer.Write([]byte(value))
}
func (writer *ginResponseWriter) Status() int {
	if writer.status == 0 {
		return 200
	}
	return writer.status
}
func (writer *ginResponseWriter) Size() int     { return writer.size }
func (writer *ginResponseWriter) Written() bool { return writer.status != 0 }
func (writer *ginResponseWriter) Flush() {
	if flusher, ok := writer.writer.(http.Flusher); ok {
		flusher.Flush()
	}
}
func (writer *ginResponseWriter) Hijack() (net.Conn, *bufio.ReadWriter, error) {
	return nil, nil, errors.New("paid response cannot hijack the connection")
}

func (GinPayeeMiddleware) VerificationFromContext(ctx *gin.Context) (*model.PaymentVerification, bool) {
	value, exists := ctx.Get(verificationContextKey)
	if !exists {
		return nil, false
	}
	payment, ok := value.(*model.PaymentVerification)
	return payment, ok
}
func PaymentFromContext(ctx *gin.Context) (*model.SettledIncomingPayment, bool) {
	value, exists := ctx.Get(settlementContextKey)
	if !exists {
		return nil, false
	}
	payment, ok := value.(*model.SettledIncomingPayment)
	return payment, ok
}
