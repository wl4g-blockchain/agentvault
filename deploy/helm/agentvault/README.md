# AgentVault Helm Chart

The published OCI reference is `oci://ghcr.io/wl4g-blockchain/agentvault-charts`.
Its chart `version`, `appVersion`, runtime image and web image share the same
release version. PR CI publishes `0.1.0-dirty.pr<PR>.g<SHA8>` chart versions with
`appVersion=dirty-pr<PR>-<SHA8>`. Release promotion repackages that tested chart
with formal version metadata; dependencies, templates and values are reused.
The chart remains in `deploy/helm/agentvault/`, and the resource name helper
keeps the `agentvault` workload names and selectors stable.

Templates follow workload ownership rather than Kubernetes-kind flat files:

```text
templates/
├── platform/  # optional runtime ConfigMap, Secret projection, ServiceAccount
├── server/    # AgentVault Deployment, API/management Services, NetworkPolicy, ServiceMonitor
├── gateway/   # protected HTTP API routes
├── web/       # Dashboard Deployment, Service and protected Route
├── _helpers.tpl
└── NOTES.txt
```

This is a packaging boundary only: the split does not change rendered object
names, selectors, ports, routes, security context, checksums or conditions.
`bootstrap/` remains outside templates because runtime Secrets must exist before
the chart is installed; Helm never generates payment keys or stores their values.

AuthGuard **4.0.0** is pinned as the unmodified `authguard-charts` dependency,
aliased to `authguard-middleware`. Its `enabled` flag defaults to `false` and
controls ownership by a separate, explicit middleware release. Normal AgentVault
upgrades cannot upgrade or delete that release. The Gateway authenticates and
authorizes HTTP requests, then delivers a signed `x-authguard-context` or a
short-lived `x-authguard-scope-token` to the AgentVault workload adapter. The
`AGENTVAULT__SERVER__AUTHGUARD__DIRECT_CONTEXT_HMAC_KEY` value in the
AgentVault secret must be identical to
`AG_AUTHZ_SCOPE_HMAC_KEY` in the separate AuthZ role's `env` Secret payload.
AuthN retains the existing `authguard-secrets` name; AuthZ uses
`authguard-authz-secrets`. Canonical/MFA private credentials belong only to AuthN.

Direct contexts are verified locally. Token-backed contexts are resolved over
AuthGuard's internal scope gRPC service; the workload pod carries the
`authguard.io/scope-client=true` label required by the dependency NetworkPolicy.
`authguard-middleware.integration.enabled` controls the application's upstream
identity boundary independently from dependency installation; it defaults to
`true`. Set `authguard-middleware.integration.serviceName` to the AuthGuard
Service name, or its namespace-qualified DNS name for a separate namespace.
The native scope resolver uses that Service's scope gRPC port.

Public business routes are opt-in. Configure the backend/frontend `route.enabled`,
`route.hostnames`, `route.gatewayName` and optional `route.gatewayNamespace`.
The API route carries the protected-route label. A cross-namespace Gateway also
renders a narrowly targeted ReferenceGrant; configure the middleware policy's
namespace selector and ensure its controller watches the application namespace.
Applications and HTTPS return URIs belong under
`authguard-middleware.authguard.applications`. Production defaults do not
invent public domains. Web and `/auth/*` must use the same Gateway origin.

For the middleware-owned HTTPS Gateway, configure
`authguard-middleware.envoy_gateway.ext_authz.gateway.tls.port` and its owning
`gateway.certs` settings. Select the shared platform issuer once through
`global.pki.issuerRef`; keep `certmanager.enabled=false` when the platform owns
the controller. Enable the business backend/frontend `certs.enabled` and bind
their `route.sectionName: https`. Their own Certificates and BackendTLSPolicies
verify Service DNS SANs and issuing CAs, including private management HTTPS and
opaque scope gRPC. No application mTLS is required. Certs stay opt-in for normal
private AgentVault releases. Re-signing stays disabled with the selected HMAC adapter.

AgentVault itself owns only payment-domain checks: Client/Scenario ownership,
Policy, approval, balance, signing, settlement, and Ledger invariants.

`agentvault.payer` and `agentvault.payee` in the native runtime configuration
are independent modes. A
Facilitator or MPP Provider is configured only under its Payee adapter, while
`agentvault.chains` is the shared operator-owned chain/RPC registry used by both
directions. Wallet key management contains KEK references only; encrypted EOA
key versions remain in the authoritative Wallet SQL aggregate.

## Values and environment names

The values file separates these ownership boundaries:

- `global`: settings shared by chart workloads.
- `agentvault.backend`, `agentvault.frontend`, and
  `agentvault.agentvault-config`: backend Kubernetes resources, frontend
  Kubernetes resources, and an optional native `agentvault.yaml` override.
- `authguard-middleware`: the unmodified AuthGuard dependency values contract,
  plus the application's `integration` settings; middleware ownership is opt-in.
- `postgres`, `redis`, `jaeger`: default-on dependencies sourced from unmodified
  official archives in `deploy/helm/agentvault/charts/`. PostgreSQL uses the
  `postgres` dependency alias. MarketPulse reuses the same archives with E2E overrides.

An empty cluster receives independent AgentVault PostgreSQL, Redis and Jaeger
services. PostgreSQL uses a persistent PVC by default. Supply `POSTGRES_PASSWORD`
and `REDIS_PASSWORD` in the pre-created `agentvault-secrets` Secret, and use those
same passwords in the runtime URL keys. Default connection hosts are
`<release>-postgres:5432`, `<release>-redis-master:6379` and `<release>-jaeger:4317`.
AuthGuard keeps its own database/cache dependencies and Secret.

Install the middleware explicitly, using operator-provided public settings and
pre-created Secrets. `AGENTVAULT_VALUES_FILE` must contain no secret values:

The cert-manager controller must be ready first. Before each workload upgrade,
render the same release/namespace/values and pipe them through
`python3 deploy/helm/agentvault/bootstrap/prepare-certificates.py --namespace "$AGENTVAULT_NAMESPACE" --release <release>`
(requires PyYAML). It applies only Helm-owned PKI and waits for real issuance;
stop if preparation fails. Renewed file-loading identities require a controlled
rollout; overlap CA trust during issuer rotation.

```bash
helm upgrade --install agentvault-authguard deploy/helm/agentvault \
  --namespace "$AGENTVAULT_NAMESPACE" \
  --values "$AGENTVAULT_VALUES_FILE" \
  --set authguard-middleware.enabled=true \
  --set agentvault.backend.enabled=false \
  --set agentvault.frontend.enabled=false \
  --set postgres.enabled=false --set redis.enabled=false --set jaeger.enabled=false \
  --atomic --wait

helm upgrade --install agentvault deploy/helm/agentvault \
  --namespace "$AGENTVAULT_NAMESPACE" \
  --values "$AGENTVAULT_VALUES_FILE" \
  --set authguard-middleware.enabled=false \
  --set agentvault.backend.enabled=true --set agentvault.frontend.enabled=true \
  --atomic --wait
```

Enable `authguard-middleware.envoy_gateway.enabled` only when this middleware
release owns the controller. The dashboard lazy-loads the official ESM management
remote at `/auth/assets/authguard-remoteEntry.js`; `/auth/management/api/*` belongs
to AuthGuard, while `/api/v1/*` remains AgentVault's API. Management credentials
are supplied by the operator and kept only in memory. Hosted Login owns OIDC
Authorization Code + PKCE and the HttpOnly browser cookie. Workloads use the
AuthGuard SDK's `AUTHGUARD__SDK__AUTHN__*` configuration and `private_key_jwt`.

The local `authguard` scenario exercises real TLS Gateway login, JWT/PDP denial,
the native SDK and the federated UI with `agentvault.test`. Its application,
middleware releases and per-run SQL databases are isolated from payment cases.

For existing middleware, set `postgres.enabled=false`, `redis.enabled=false`
and/or `jaeger.enabled=false`. Supply external PostgreSQL/Redis URLs through the
runtime Secret and set
`agentvault.backend.env.AGENTVAULT__MGMT__OTEL__ENDPOINT` for an external OTLP
collector, or set `AGENTVAULT__MGMT__OTEL__ENABLED="false"` in that env map.
Jaeger's default all-in-one trace store is bounded memory; use an external
collector/storage deployment for retained traces. No password is stored in values.

By default the chart does not duplicate or mount runtime defaults: the process
uses the canonical `etc/agentvault.yaml` embedded in the runtime image. Set
`agentvault.agentvault-config` only when a deployment needs a complex native
YAML override; a non-empty YAML block creates and mounts a ConfigMap.
Runtime precedence is built-in defaults < selected native YAML < process
environment. Every scalar AgentVault override uses the canonical field path
with double underscores; for example
`AGENTVAULT__SERVER__REQUEST__TIMEOUT=15s`. Single underscores remain part of a
snake_case field and unknown fields are rejected.

Sensitive leaves use that same canonical name. For example,
`storage.postgres.url.env` names `AGENTVAULT__STORAGE__POSTGRES__URL`, and the
matching Kubernetes Secret key contains the actual PostgreSQL URL. The loader excludes
that value from the serializable `AppConfig` and resolves it only through the
configured `SecretRef`. There is no second helper/slot naming convention and
no legacy alias fallback. Wallet encryption keys, recovery keys, approval
signing keys and provider credentials follow the same rule.

`agentvault.backend.env` is reserved for deployment-specific scalar overrides.
Complex maps and lists may be supplied as native YAML through
`agentvault.agentvault-config`.
Secret values must never be placed in Helm values because Helm stores release
values.

## Import declarative payment resources

`agentvault --config PATH console import FILE_OR_DIRECTORY...` imports canonical
`{consoleVersion, kind, metadata, data}` Client, Wallet, Scenario, Policy,
Price, and Approver resources into the configured SQL authority. Each YAML
document or JSON file describes exactly one resource. Local-wallet documents
contain only a narrowly scoped `private_key_env` reference; key bytes are read
at command execution and persisted only through the versioned wallet-key
envelope encryption boundary.

With `agentvault.backend.resourceImport.enabled=true`, the chart runs the same
command in a `resource-import` init container before `serve`. Exact replays are
idempotent and drift fails closed. Import never submits a payment, mints or
funds an asset, or resets Ledger state. Chain fixtures remain separate jobs.

The chart defaults to `agentvault.backend.resourceImport.enabled=false`.
Operators may point it at an operator-owned ConfigMap or run the console command
separately. This is a management/import facility, not service provisioning.

## Bootstrap runtime secrets

Create one single-line `KEY=VALUE` payload from the checked-in template. The
wallet KEK, recovery-envelope key, and approval JWT key are independent
unpadded base64url encodings of 32 random bytes.

```bash
cp deploy/helm/agentvault/bootstrap/agentvault-secret.env.example agentvault-secrets.env
${EDITOR:-vi} agentvault-secrets.env
```

The AuthGuard context HMAC value must equal the corresponding value in the
separately managed AuthGuard Secret. AgentVault does not provision or read
AuthGuard's JWT, provider, PostgreSQL, or Redis credentials.

Kubernetes Secret is the default provider:

```bash
deploy/helm/agentvault/bootstrap/setup-secret-k8s.sh \
  --secret-file "$PWD/agentvault-secrets.env"
```

Managed providers store exactly the same payload and produce a non-secret Helm
| Source | Setup command | Generated values |
| --- | --- | --- |
| GCP | `setup-secret-gcp.sh --project PROJECT --account ACCOUNT --secret-file FILE` | `agentvault-gcp-values.yaml` |
| AWS | `setup-secret-aws.sh --cluster EKS_CLUSTER --secret-file FILE` | `agentvault-aws-values.yaml` |
| Vault | `setup-secret-vault.sh --secret-file FILE` | `agentvault-vault-values.yaml` |

GCP and AWS require the Secrets Store CSI driver and matching provider. Vault
requires the Vault Agent Injector and preconfigured Kubernetes auth mount. The
setup scripts create only application-scoped secrets, reader identities,
policies and bindings; cluster-wide trust remains platform-owned. Use
`--skip-kubernetes-mirror` when the managed provider must remain the only copy.

Install the default Kubernetes-backed chart with:

```bash
helm upgrade --install agentvault deploy/helm/agentvault \
  --namespace agentvault --create-namespace \
  --set agentvault.backend.secrets.kubernetes.existingSecret=agentvault-secrets
```

Append `-f agentvault-<provider>-values.yaml` for GCP, AWS, or Vault. Never put
secret values in Helm `--set` arguments or values files.

To intentionally deploy without HTTP identity enforcement:

```bash
helm upgrade --install agentvault deploy/helm/agentvault \
  --set authguard-middleware.integration.enabled=false \
  --set agentvault.backend.route.enabled=false \
  --set agentvault.frontend.route.enabled=false \
  --set agentvault.backend.service.type=LoadBalancer
```

That mode is fully open on the API Service by design; the chart's NetworkPolicy
opens only HTTP API ingress, while management remains limited to
the configured Envoy/monitoring selectors.

`/healthz` is process liveness only. `/readyz` performs a bounded probe against
the authoritative SQL adapter (`mgmt.health.probe_timeout`, default `1s`)
and returns 503 on failure or timeout. Redis is deliberately not a readiness
gate because it is a non-authoritative acceleration layer.

`agentvault.backend.role` selects `payer`, `payee` or `all` (default).
Independent role releases expose their own HTTP routes and use the same shared
configuration and SQL providers. The payee process does not load wallet custody
keys; each role's reconciliation worker leases only its own payment direction.


Middleware archives are vendored directly into `deploy/helm/agentvault/charts/`:
PostgreSQL 15.5.38 (PostgreSQL 16), Redis 23.1.3 (Redis 8.2.1), and the official
Jaeger project chart 4.20.0 (Jaeger 2.23.0). `Chart.yaml` pins their upstream
repositories and `Chart.lock` pins resolution. The AuthGuard OCI archive remains
an independent dependency. There are no sibling middleware charts or symlinked
chart directories. Pass the upstream values contracts through the corresponding
subtrees; Redis runs standalone and Jaeger uses a bounded in-memory trace store.

Bootstrap `agentvault-secrets` before installation. PostgreSQL uses
`POSTGRES_PASSWORD` for its admin/user secret keys; Redis uses `REDIS_PASSWORD`.
The archived PostgreSQL/Redis images are pinned under the publisher's
`bitnamilegacy` namespace. The PostgreSQL major version stays at 16. Existing
installations must review Bitnami's container UID and volume layout before a
Helm upgrade; this chart does not migrate a database volume. Redis is a cache
with persistence disabled by default. Jaeger 2 uses native `userconfig` values,
with OTLP gRPC/HTTP on 4317/4318 and query HTTP on 16686.
