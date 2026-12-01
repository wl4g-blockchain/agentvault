# AgentVault application SDKs


Application imports expose the SDK namespace consistently:

| Language | Public import | Production sources |
| --- | --- | --- |
| Go | `import "github.com/wl4g-blockchain/agentvault/src/sdk/golang/pkg/sdk"` (`sdk.NewFromConfig`) | `golang/pkg/sdk/` |
| Python | `from agentvault.sdk import AgentVault` | `python/agentvault/sdk/` |
| Rust | `use agentvault_sdk::AgentVault;` | `rust/src/sdk/` (`[lib] path = "src/sdk/lib.rs"`) |
| TypeScript | `import { AgentVault } from '@agentvault/sdk'` | `typescript/src/agentvault/sdk/` |
| Java (`com.wl4g:agentvault-sdk`) | `import com.wl4g.agentvault.sdk.AgentVault;` | `java/src/main/java/com/wl4g/` (tests: `java/src/test/java/com/wl4g/`) |

Python's outer `agentvault` package only owns the namespace; it does not duplicate the SDK facade. Rust and TypeScript retain their already explicit SDK package names. Wire routes, protocol-domain separators and telemetry event names are unchanged.

These five SDKs expose the same two integration points and keep payment state
machines out of business code:

| Language | Payer adapter | Payee adapter |
|---|---|---|
| Rust | `ReqwestPayerMiddleware` | `AxumPayeeMiddleware` |
| Go | `StandardPayerMiddleware` (`net/http`) | `GinPayeeMiddleware` / `StdHttpMiddleware` |
| Python | `HttpxPayerMiddleware` | `FastPayeeMiddleware` (ASGI/FastAPI) |
| TypeScript | `FetchPayerMiddleware` | `ExpressPayeeMiddleware` |
| Java | `JdkHttpPayerMiddleware` / `SpringRestPayerMiddleware` (MVC/WebFlux) | `SpringInterceptorPayeeMiddleware` |

Java's Spring adapters use Spring Framework 7.0.9 and Jakarta Servlet 6.1;
the Java examples use Spring Boot 4.0.8.

`PayerMiddleware` owns 402 detection, stable operation identity, approval wait,
credential-origin binding, bounded retry, and settlement-response reporting.
`PayeeMiddleware` owns Price-bound Challenge creation and the single
verify → execute → settle workflow. Framework adapters inject the verified
payment, buffer the business response, and release it with a receipt after
settlement succeeds.

Each language exposes one `AgentVault` facade. Business code selects a
transport once, calls `vault.payer(config)` or `vault.payee(config)`, and then
attaches the ecosystem adapter with `standard()` or its explicitly named framework-specific
method. There are no parallel `PaymentClient`, `PayeeClient`, or
`ApprovalClient` entrypoints; advanced operations remain methods on the role
middleware or the single facade.

All five language SDKs call the standard HTTP/HTTPS JSON API. Configure one
`HttpConfig` with the service base URL, optional AuthGuard bearer, request timeout
and response size limit, then create `AgentVault` through its transport factory.
The native clients reuse connections, bound response bodies and do not follow
redirects with credentials. Rust and TypeScript expose Futures/Promises, Go uses
request contexts, Python uses httpx, and Java exposes native CompletableFutures.

The SDK never accepts a private key, arbitrary digest, caller principal or
`client_id`. Authorization comes from the HTTP identity boundary and durable
Scenario ownership. A timeout does not cancel a committed payment: retain the
same `run_id` across delivery retries, approval waits and recovery queries.
Closing an SDK-created transport is idempotent; injected transports remain
owned by the application.

## A2A automatic payments

All five SDKs intercept A2A **0.3 JSON-RPC `message/send`** in their existing
HTTP adapters. Explicit payer operation context enables payment; ordinary calls
remain unchanged. The same payer orchestration performs authorization, approval,
signing, bounded delivery and receipt reporting for HTTP, MCP and A2A.

- x402 uses v2 upstream models and the [A2A x402 v0.2 extension](https://github.com/google-agentic-commerce/a2a-x402/blob/main/spec/v0.2/spec.md):
  `input-required` Task, `x402.payment.required`, message `x402.payment.payload`,
  and status-message `x402.payment.receipts`. The client activates and server
  acknowledges `X-A2A-Extensions`; publish the extension on the AgentCard too.
- MPP uses the upstream JSON-RPC `-32042`/`-32043` challenge and root
  `_meta["org.paymentauth/credential"]` / `_meta["org.paymentauth/receipt"]`.
  It does not reuse the x402 extension or its payload shape. Vault supports the
  configured Tempo charge method; unsupported methods remain rejected.
- A plain HTTP 402 at an A2A endpoint still uses the HTTP provider path. Payment
  never changes protocol or carrier after signing. Bearer authentication remains
  intact; message credentials do not occupy the Authorization header.

The host supplies **its existing TaskStore** and authorizes access to tasks before
the payment middleware. Do not expose another tenant's tasks through that store.
The SDK preserves existing task/context/message IDs and application metadata,
and records the run/scenario/price binding in SDK-owned Task metadata. A task
created by the payment interceptor uses `run_id` as its stable Task ID; existing
Task IDs may differ. The same paid task cannot be rebound to another run or price.
Use a durable host TaskStore for restart recovery. Rust's upstream `a2a-types`
provides wire types only, so implement the SDK's small `A2aTaskStore` port over the
host store; the other languages directly use their upstream TaskStore contract.

The handler receives a credential-stripped request after Vault verification. It
must return the bound native Task. A successful synchronous result, or durable
acceptance of a `submitted`/`working` Task, completes the execute phase. Background
worker completion is a separate application concern. Merely starting an untracked
background coroutine does not establish durable acceptance.

The order in all five SDKs is **verify → execute → settle**. The core `protect`
method takes an execution callback that receives `PaymentVerification` and returns
whether execution succeeded or the task was durably accepted. Business failure or
an exception prevents settlement. HTTP adapters require a bounded, nonstreaming
response; MCP/A2A adapters also validate the native result and SDK-owned metadata
before settlement. They release successful responses with settlement evidence only
after Vault confirms settlement. Native business failures pass through without a
fabricated receipt. The handler can obtain the verification context through:

| SDK | Verified request context |
| --- | --- |
| Go | `adapter.VerificationFromRequest(request)` (standard HTTP) / `adapter.VerificationFromContext(ctx)` (Gin) |
| Rust | Axum `Extension<PaymentVerification>` |
| Python | `FastPayeeMiddleware.verified_payment(scope)` |
| TypeScript | `res.locals.agentvaultVerification` |
| Java | request attribute `SpringInterceptorPayeeMiddleware.VERIFICATION_ATTRIBUTE` |

A2A checkpoints the verified request hash and accepted Task in the host TaskStore
before calling settle. If the settlement response is lost, retry the same run and
request: middleware reuses the accepted Task and the same idempotent settlement,
without enqueueing it again. Preserve the application TaskStore across restarts.
The store must provide the durability/concurrency guarantees of the host task
scheduler; middleware does not make arbitrary external business effects atomic.
HTTP/MCP handlers must similarly persist their own execution result under the
stable `run_id` before returning, so that retries reuse it. A timeout after settle
means an **unknown financial outcome**, not a refund or proof of no charge.

Settlement metadata belongs to middleware. Unchanged payment metadata from its
trusted TaskStore snapshot is accepted; handler-added payment evidence or changed
task/context bindings fail closed. Payer reports confirmed receipts as locators;
Vault still requires independent settlement evidence before accounting.
Verification rejection returns `payment-failed` with a failed receipt, without
reporting successful settlement or releasing the payer reservation. Receipt
history retains failed attempts and deduplicates repeated success evidence.
One Task remains bound to one run/scenario/price; multiple distinct successful
transactions are rejected as ambiguous. Ordinary Task queries pass through
before payment context is required.

### Payment observability

All SDKs use the host application's OpenTelemetry providers. Set
`telemetry_enabled` (`telemetryEnabled` in TypeScript/Java, `TelemetryEnabled` in
Go) in `PayeeConfig`; the default is enabled. Install/configure the host tracer,
meter and OTLP or Prometheus exporter before constructing the middleware. The SDK
does not start a metrics listener or replace a host provider. With no configured
provider the official OpenTelemetry APIs are no-ops.

Each paid flow creates `agentvault.sdk.payee` and child spans `.verify`, `.execute`
and `.settle`, and propagates W3C Trace Context to Vault. Instruments are identical:

| Instrument | Type / unit | Attributes |
| --- | --- | --- |
| `agentvault.sdk.payee.stage.operations` | counter / `{operation}` | `phase`, `protocol`, `outcome` |
| `agentvault.sdk.payee.stage.duration` | histogram / seconds | `phase`, `protocol`, `outcome` |
| `agentvault.sdk.payee.stage.active` | up/down counter | `phase`, `protocol` |

Outcomes distinguish `success`, `failure`, `rejected`, `unknown` and `skipped`.
Skipped downstream phases increment the operations counter without inventing a
latency or span. Settlement transport errors are `unknown`; execute errors never
increment successful settlement. `run_id` is a span/log attribute, never a metrics
label. Credentials, response bodies and raw exception text are excluded. Configure
an official Prometheus exporter/bridge in the host to expose these instruments;
exporters may normalize dots and append unit/counter suffixes.

Streaming (`message/stream`), the A2A 1.0 method names and nested AP2 payments are
explicitly unsupported for automatic payment. They are never replayed or silently
converted into `message/send`. This binding matches the A2A 0.3 integration used
by Flowgent; it does not claim support for every A2A version or transport binding.

### Attach to existing application adapters

Construct `vault` through the SDK's typed `AgentVault.from_config` /
`fromConfig` / `NewFromConfig` entrypoint. In these snippets `store` is the
application's TaskStore, `route` contains its existing scenario, price, resource
and origin, and `request` contains an upstream `MessageSendParams` JSON-RPC body.
The same HTTP transport configuration backs every role adapter.

| SDK | Payee attachment | Payer attachment |
|---|---|---|
| Go | Set `StandardPayeeRoute.A2ATaskStore` or `GinPayeeRoute.A2ATaskStore`; call `core.Standard(route).Handler(handler)` or `core.Gin(route).Handler()` | `core.Standard(nil).Client().Do(payer.WithPayment(request, operation))` |
| Rust | `core.axum(vec![route]).with_a2a_task_store("/a2a", store)`; leave `route.mcp_tool` unset | `core.standard().client()?.post(url).header("content-type", "application/json").body(body).with_payment(operation).send().await` |
| Python | `FastPayeeRoute(..., a2a_task_store=store)` with `core.fast(app, routes)` | `await core.standard().post(url, json=request, operation=operation)` |
| TypeScript | Set `a2aTaskStore: store` on `core.express([route])`; mount its `handlers()` before the application's JSON body parser | `await core.standard().request(url, {method:'POST', headers:{'content-type':'application/json'}, body:JSON.stringify(request)}, operation)` |
| Java | `SpringInterceptorPayeeMiddleware.Route.a2a(path, scenario, price, resource, origin, protocol, store)` through `core.spring(routes)` | `core.jdkHttp().send(request, body, operation)` or the existing Spring Rest/WebFlux adapters |

Use `PayeeMiddleware.A2AAgentCard` (Go), `a2a_agent_card` (Rust), or
`core.a2a().agent_card/agentCard` (Python/TypeScript/Java) to declare the enabled
extension on the application's upstream AgentCard. Authentication and task
ownership stay with the host application.

### Reproducible SDK acceptance

The shared [A2A contract](tests/payment_protocol_a2a.json) defines native x402/MPP
messages and the complete HTTP × protocol × role contract. Mirrored
`model/a2a`, `payer/a2a`, `payee/a2a` tests in each SDK execute both sides through
the actual HTTP adapters. They cover Task continuation, stable operation hashes,
Bearer preservation, extension negotiation, protocol conflicts, unsupported calls
execution failures, accepted-task replay, settlement response loss and phase metrics. Java covers JDK, MVC and WebFlux; Go covers
net/http and Gin. These tests use a controlled Vault port and are **SDK boundary
acceptance**, not proof of chain settlement or new mainnet transactions.

Run them together through the existing E2E entrypoint after installing each SDK's
locked dependencies:

```sh
python3 use-cases/marketpulse-feed-subscription/runner.py -s a2a --timeout 600
```

The separate `mpp-tempo`, `x402-solana` and full MarketPulse scenarios validate
production Vault custody, SQL transactions, local-chain transfers, reconciliation
and balance/gas conservation. Their results must not be replaced by the shared
wire contract or the SDK boundary tests.
