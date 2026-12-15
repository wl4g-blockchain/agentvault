# AgentVault

[![Build & Test](https://github.com/wl4g-blockchain/agentvault/actions/workflows/ci.yml/badge.svg?event=pull_request)](https://github.com/wl4g-blockchain/agentvault/actions/workflows/ci.yml)
[![Rust](https://img.shields.io/badge/rust-1.99.1-000000?logo=rust)](https://www.rust-lang.org/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](./LICENSE)
[![x402](https://img.shields.io/badge/payments-x402%20v2-2563EB)](https://github.com/x402-foundation/x402)
[![MPP](https://img.shields.io/badge/payments-MPP%20Tempo-6C5CE7)](https://github.com/tempoxyz/mpp-go)
[![A2A](https://img.shields.io/badge/agents-A2A%200.3-2DD4BF)](https://github.com/google-agentic-commerce/a2a-x402)
[![Helm](https://img.shields.io/badge/deploy-Helm-0F1689?logo=helm)](https://helm.sh/)

A Rust payment authorization and settlement platform for autonomous AI agents.
Supports both outbound purchases and inbound collection, with policy-controlled
wallet custody, approval, signing, and evidence-based accounting.

## Features

- **Outbound payments** — authorize purchases, select an eligible Wallet, reserve
  budget, obtain approval when needed, and sign an Intent-bound Credential.
- **Inbound collection** — resolve an authoritative Price, issue a Challenge,
  verify payment, execute the business operation, and settle before response release.
- **Payment protocols** — x402 v2 for EVM and Solana, MPP Tempo charge, and
  HTTP/MCP/A2A integration. A2A supports nonstreaming 0.3 `message/send`.
- **Policy and approval** — Client/Scenario ownership, directional limits,
  shared-wallet hard limits, and approval grants consumed once for one Intent.
- **Wallet custody** — versioned AES-256-GCM encrypted keys in SQL; business
  applications receive constrained Credentials and retain no payment-wallet keys.
- **Accounting and recovery** — append-only Ledger, independent settlement
  evidence, persistent reconciliation, and idempotent retries under one `run_id`.
- **Administration** — React operations Dashboard and `agentvault console` for
  resources, approvals, public wallet metadata, and financial history.
- **SDKs** — aligned Rust, Go, Python, TypeScript, and Java SDKs with one
  `AgentVault` facade and native client/server adapters.
- **Operations and verification** — PostgreSQL/SQLite, optional Redis,
  Prometheus/OTel, Docker/Helm, and API/UI end-to-end suites.

## Architecture

![AgentVault logical architecture and complete payment sequence](docs/architecture/assets/agentvault-logical-architecture.png)

[Physical deployment diagram](docs/architecture/assets/agentvault—physical-architecture.png)

[Overview](docs/architecture/overview.md) · [中文](docs/architecture/overview_ZH.md)

[Design specification](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md) · [中文](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md)

[Responsibilities and financial invariants](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md#specification) · [Implementation status](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md#reference-implementation)

[Payment lifecycle](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md#numbered-calls) · [Security boundaries](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md#security-considerations)

AuthGuard and Envoy establish caller identity and API access. AgentVault owns
payment policy, custody, signing, settlement, and accounting; SQL is the financial
authority. Memory/Redis caches and telemetry do not decide payment state.

The Payee SDK follows **verify → execute → settle**. Durable acceptance of an
asynchronous Task completes execute; background fulfillment remains application-owned.
Successful responses are released after settlement, and outbound accounting
requires independent evidence. Applications retain their TaskStore and business
idempotency under the original `run_id`.

## Quick Start

### Requirements

- Rust 1.99.1 for the pinned local, CI, and container toolchain
- Node.js 22+, Go 1.26+, JDK 21 with Maven, and Python 3.12 for SDK/UI builds and verification
- Helm 3.17+ and Docker with Compose v2; Kubernetes for Helm deployment and Kubernetes E2E
- Configured SQL, SecretRefs, payment adapters, and AuthGuard access for the selected deployment

### Build and run

```bash
git clone https://github.com/wl4g-blockchain/agentvault.git
cd agentvault

# Build the backend and all five client SDKs.
make build

# Build the React Dashboard.
(cd web && npm ci && npm run build)

# Start with operator-configured YAML and secret references.
./target/release/agentvault --config /etc/agentvault/agentvault.yaml serve --role all
```

Start from [`etc/agentvault.yaml`](etc/agentvault.yaml). Enable the required
Payer/Payee adapters and configure SQL, custody, and access before serving
payments; both roles are disabled in the checked-in configuration. `--role`
filters configured roles. See [configuration and secrets](#configuration-and-secrets).

`make build-sdks` builds only SDK artifacts. Individual targets such as
`make build-sdk-typescript` are also available. Use `CARGO_BUILD_JOBS=2` on shared
development hosts; the Makefile checks both Rust target directories and cleans
those exceeding 20 GiB before builds.

### Test

```bash
# Rust workspace formatting, lint, and tests.
make fmt-check
make lint
make guard-target-size
cargo test --workspace --all-targets --locked

# Dashboard checks.
(cd web && npm ci && npm test && npm run build)
```

The [CI workflow](.github/workflows/ci.yml) defines the complete workspace, SDK,
and Dashboard checks.
Install the [reference application's dependencies](use-cases/marketpulse-feed-subscription/README.md)
before running E2E:

```bash
# Full five-language HTTP matrix and real Chromium/API journeys.
python3 use-cases/marketpulse-feed-subscription/runner.py \
  --scenario matrix,web,live-wallet --e2e-sdk-scope full --reuse-build

# The same acceptance flow on Kubernetes.
python3 use-cases/marketpulse-feed-subscription/runner.py \
  --deployer kubernetes --scenario matrix,web,live-wallet \
  --e2e-sdk-scope full --reuse-build
```

The full EVM/MCP matrix contains 25 HTTP language pairs; the default Rust/Go
scope contains 4. Solana, MPP Tempo, and A2A have separate scenarios and evidence.
The runner retains the environment by default and generates timestamped reports.
See the [MarketPulse/QuantStream reference application](use-cases/marketpulse-feed-subscription/README.md)
for setup, protocol profiles, recovery checks, screenshots, and cleanup.

## Deployment

### Release artifacts

| Artifact | OCI reference | Purpose |
|---|---|---|
| Runtime | `ghcr.io/wl4g-blockchain/agentvault:<version>` | `serve` and `console`; combined or independent Payer/Payee roles |
| Web UI | `ghcr.io/wl4g-blockchain/agentvault-web:<version>` | Static React operations Dashboard |
| Helm chart | `oci://ghcr.io/wl4g-blockchain/agentvault-charts:<version>` | Gateway, backend, Dashboard, and middleware dependencies |

Linux AMD64 binary archives are available on the [Releases page](https://github.com/wl4g-blockchain/agentvault/releases).
Each PR update cancels its previous CI run, builds AMD64/ARM64 dirty images and
an OCI chart, and runs unit, integration, Docker and Kubernetes E2E tests.
After merge, the [release workflow](.github/workflows/release.yml) promotes the
latest tested PR artifacts without rebuilding, verifies them, then deletes that
PR's dirty image indexes and chart versions, including superseded commits.
Cleanup also removes historical dirty tags whose merged PR ownership GitHub confirms.
Runtime, Web and chart use one release version; image `latest` tags point to it.
`refactor:` increments major, `feat:` minor, and other PR titles patch.

The registry namespace is `wl4g-blockchain`; workflows use the repository's
`GITHUB_TOKEN`. Active PRs retain dirty artifacts until promotion succeeds;
untagged platform manifests referenced by releases are kept.

![AgentVault physical deployment](docs/architecture/assets/agentvault—physical-architecture.png)

### Install with Helm

Prepare `agentvault-secrets` from the checked-in template before installation.
Keep the bootstrap payload outside the checkout:

```bash
umask 077
export AGENTVAULT_NAMESPACE=agentvault
export AGENTVAULT_SECRET_FILE="$PWD/../agentvault-secrets.env"
cp deploy/helm/agentvault/bootstrap/agentvault-secret.env.example "$AGENTVAULT_SECRET_FILE"
# Replace every placeholder with a production secret value.
${EDITOR:-vi} "$AGENTVAULT_SECRET_FILE"
deploy/helm/agentvault/bootstrap/setup-secret-k8s.sh \
  --namespace "$AGENTVAULT_NAMESPACE" --secret-file "$AGENTVAULT_SECRET_FILE"
```

AuthGuard 4.0.1 has its own Secret and bootstrap requirements. Install it through
an explicit middleware release with `authguard-middleware.enabled=true`; normal
AgentVault releases keep that flag `false`. Configure the real Gateway hosts,
Applications and matching context HMAC key in the deployment's values and Secret
sources. See the [Helm chart guide](deploy/helm/agentvault/README.md).

The 4.0.1 integration uses shared certificate issuance, verified backend/gRPC
TLS and separate AuthN/AuthZ env payloads. Prepare Certificates before workloads;
normal private service listeners keep their existing opt-in transport choices.

The dashboard embeds AuthGuard Access Management with shared language/theme
preferences, workspace return and in-memory management credentials. Hosted Login,
OIDC and management APIs share the business Gateway origin.

Set `AGENTVAULT_VERSION` to a published version from the Releases page, then install:

```bash
helm upgrade --install agentvault oci://ghcr.io/wl4g-blockchain/agentvault-charts \
  --version "${AGENTVAULT_VERSION:?Set AGENTVAULT_VERSION to a published release version}" \
  --namespace "$AGENTVAULT_NAMESPACE" \
  --values "${AGENTVAULT_VALUES_FILE:?Set AGENTVAULT_VALUES_FILE to public deployment settings}" \
  --set agentvault.backend.secrets.kubernetes.existingSecret=agentvault-secrets
```

For a single-host deployment, use the [Docker Compose topology](deploy/docker/README.md).
Deployment profiles and role boundaries are defined in the
[architecture specification](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md#deployment).

### Configuration and secrets

The native configuration uses typed YAML with `snake_case` keys and
`AGENTVAULT__...` scalar overrides: defaults < YAML < environment. Set a complex
chart override with `--set-file agentvault.agentvault-config=agentvault.yaml`.

Keep credentials, Wallet KEKs, recovery keys, and approval signing keys in the
operator-managed Secret source. Runtime fields and SecretRefs are defined in
[`etc/agentvault.yaml`](etc/agentvault.yaml); Kubernetes, GCP, AWS, and Vault
bootstrap options are documented in the [Helm guide](deploy/helm/agentvault/README.md).

PostgreSQL, Redis, and Jaeger reuse unmodified official archives under
`deploy/helm/agentvault/charts/`. Existing services can replace the bundled
instances through deployment switches. Health and metrics remain on the private
management listener.

## Administration and Integration

### Configure payment resources and approval

Manage **Client → Scenario → Policy → Wallet membership**, Prices, and Approvers
through the Dashboard or console. Shared Wallets retain aggregate hard limits;
approval decisions bind one Intent without changing long-term Policy.

```bash
agentvault --config /etc/agentvault/agentvault.yaml console import /path/to/resources
agentvault --config /etc/agentvault/agentvault.yaml console list client
agentvault --config /etc/agentvault/agentvault.yaml console list scenario
agentvault --config /etc/agentvault/agentvault.yaml console wallet create wallet.yaml
agentvault --config /etc/agentvault/agentvault.yaml console wallet list
```

The canonical [resource importer](deploy/helm/agentvault/README.md#import-declarative-payment-resources)
is idempotent and validates drift. Wallet reads expose public metadata; custody
keys remain available only to the runtime signing boundary.

### Protect a business service

Attach the Payer SDK to the purchasing client and the Payee SDK to the resource
service. All five languages share the same protocol contracts and expose one
`AgentVault` facade; framework adapters handle challenges, approved retries,
verification context, and settlement receipts.

Use the [SDK integration guide](src/sdk/README.md) for native adapters and A2A
TaskStore ownership. Each application keeps durable execution and delivery state
under the same `run_id`, including retries after confirmed payment.

### Operations Dashboard

The Dashboard covers payer/payee transactions, approvals, balances, Ledger,
Clients, Scenarios, and public Wallet metadata. See the [Web guide](web/README.md)
for local development, gateway routing, and encrypted wallet import.

## Documentation

- [Documentation index](docs/index.md) · [中文项目说明](README_ZH.md)
- [Payment architecture specification](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md) · [中文](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md)
- [Helm deployment](deploy/helm/agentvault/README.md) · [Docker Compose](deploy/docker/README.md)
- [SDK integration](src/sdk/README.md)
- [MarketPulse/QuantStream reference application](use-cases/marketpulse-feed-subscription/README.md) · [中文](use-cases/marketpulse-feed-subscription/README_CN.md)
- [Architecture references](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md#references)

## License

AgentVault is licensed under the [Apache License 2.0](LICENSE).

## Contact

For questions, proposals, and support:

- **Issues:** [github.com/wl4g-blockchain/agentvault/issues](https://github.com/wl4g-blockchain/agentvault/issues)

## Acknowledgments

AgentVault uses these open-source projects and standards:

- [AuthGuard](https://github.com/wl4g/authguard) · [Envoy](https://www.envoyproxy.io/) · [Envoy Gateway](https://gateway.envoyproxy.io/)
- [Tokio](https://tokio.rs/) · [Axum](https://github.com/tokio-rs/axum)
- [x402](https://github.com/x402-foundation/x402) · [A2A x402 extension](https://github.com/google-agentic-commerce/a2a-x402) · [MPP Go](https://github.com/tempoxyz/mpp-go)
- [Alloy](https://github.com/alloy-rs/alloy) · [Solana](https://solana.com/)
- [SQLx](https://github.com/launchbadge/sqlx) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/)
- [React](https://react.dev/) · [Vite](https://vite.dev/)
- [OpenTelemetry](https://opentelemetry.io/) · [Prometheus](https://prometheus.io/)
