# AgentVault

[![构建与测试](https://github.com/wl4g-blockchain/agentvault/actions/workflows/ci.yml/badge.svg?event=pull_request)](https://github.com/wl4g-blockchain/agentvault/actions/workflows/ci.yml)
[![Rust](https://img.shields.io/badge/rust-1.99.1-000000?logo=rust)](https://www.rust-lang.org/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](./LICENSE)
[![x402](https://img.shields.io/badge/payments-x402%20v2-2563EB)](https://github.com/x402-foundation/x402)
[![MPP](https://img.shields.io/badge/payments-MPP%20Tempo-6C5CE7)](https://github.com/tempoxyz/mpp-go)
[![A2A](https://img.shields.io/badge/agents-A2A%200.3-2DD4BF)](https://github.com/google-agentic-commerce/a2a-x402)
[![Helm](https://img.shields.io/badge/deploy-Helm-0F1689?logo=helm)](https://helm.sh/)

面向自主 AI Agent 的 Rust 支付授权与结算平台。
同时支持付款与收款，提供受策略约束的钱包托管、审批、签名和基于独立证据的会计记录。

## 功能

- **付款** — 授权业务采购，选择合规 Wallet，预留预算，按需审批并签发绑定 Intent 的 Credential。
- **收款** — 解析权威 Price、生成 Challenge、验证付款、执行业务，结算后释放成功响应。
- **支付协议** — x402 v2 的 EVM/Solana 支付、MPP Tempo charge，以及 HTTP/MCP/A2A 接入；A2A 支持非流式 0.3 `message/send`。
- **策略与审批** — Client/Scenario 归属、双向限额、共享钱包硬限额，以及绑定单个 Intent、只消费一次的审批 Grant。
- **钱包托管** — SQL 中的版本化 AES-256-GCM 加密密钥；业务应用只取得受约束 Credential，不持有支付钱包私钥。
- **会计与恢复** — 只追加的 Ledger、独立结算证据、持久对账和沿用同一 `run_id` 的幂等重试。
- **管理** — React 运维 Dashboard 与 `agentvault console`，覆盖资源、审批、钱包公开元数据和资金历史。
- **SDK** — 对齐的 Rust、Go、Python、TypeScript、Java SDK，统一 `AgentVault` 入口与原生客户端/服务端适配器。
- **运维与验证** — PostgreSQL/SQLite、可选 Redis、Prometheus/OTel、Docker/Helm，以及 API/UI 端到端验证。

## 架构

![AgentVault 逻辑架构与完整支付时序](docs/architecture/assets/agentvault-logical-architecture.png)

[物理部署图](docs/architecture/assets/agentvault—physical-architecture.png)

[架构总览](docs/architecture/overview_ZH.md) · [English](docs/architecture/overview.md)

[设计规范](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md) · [English](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md)

[职责与资金不变量](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md#specification) · [实现状态](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md#reference-implementation)

[支付生命周期](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md#numbered-calls) · [安全边界](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md#security-considerations)

AuthGuard 与 Envoy 负责可信调用身份和 API 访问；AgentVault 负责支付策略、托管、签名、结算和会计，SQL 是资金状态权威。Memory/Redis 缓存与遥测不参与资金判定。

Payee SDK 遵循 **verify → execute → settle**。异步 Task 的持久化受理计为 execute，后台履约由应用负责。
成功响应在结算后释放，付款方会计记录需要独立证据。应用沿用原始 `run_id`，保留自己的 TaskStore、业务执行和交付幂等状态。

## 快速开始

### 环境要求

- Rust 1.99.1，与本地、CI 和容器固定工具链一致
- Node.js 22+、Go 1.26+、JDK 21 与 Maven、Python 3.12，用于 SDK/UI 构建和验证
- Helm 3.17+、Docker 与 Compose v2；Helm 部署和 Kubernetes E2E 需要 Kubernetes
- 为所选部署准备 SQL、SecretRef、支付适配器和 AuthGuard 访问配置

### 构建与运行

```bash
git clone https://github.com/wl4g-blockchain/agentvault.git
cd agentvault

# 构建后端与全部五语言 SDK。
make build

# 构建 React Dashboard。
(cd web && npm ci && npm run build)

# 使用运营方配置的 YAML 与密钥引用启动。
./target/release/agentvault --config /etc/agentvault/agentvault.yaml serve --role all
```

从 [`etc/agentvault.yaml`](etc/agentvault.yaml) 开始配置。在承载支付前，启用所需 Payer/Payee 适配器，并准备 SQL、托管和访问配置。
仓库 YAML 默认关闭两个角色，`--role` 只筛选已配置角色。详见[配置与密钥](#配置与密钥)。

`make build-sdks` 仅构建 SDK，也可使用 `make build-sdk-typescript` 等单语言目标。
共享开发宿主机建议使用 `CARGO_BUILD_JOBS=2`；Makefile 会在构建前检查两个 Rust target 目录，超过 20 GiB 时清理。

### 测试

```bash
# Rust 工作区格式、静态检查与测试。
make fmt-check
make lint
make guard-target-size
cargo test --workspace --all-targets --locked

# Dashboard 检查。
(cd web && npm ci && npm test && npm run build)
```

工作区、SDK 和 Dashboard 的完整检查以 [CI 流水线](.github/workflows/ci.yml)为准。
执行 E2E 前，按[参考应用说明](use-cases/marketpulse-feed-subscription/README_CN.md)安装依赖：

```bash
# 完整五语言 HTTP 矩阵与真实 Chromium/API 旅程。
python3 use-cases/marketpulse-feed-subscription/runner.py \
  --scenario matrix,live-wallet --e2e-sdk-scope full --reuse-build

# 在 Kubernetes 执行相同验收流程。
python3 use-cases/marketpulse-feed-subscription/runner.py \
  --deployer kubernetes --scenario matrix,live-wallet \
  --e2e-sdk-scope full --reuse-build
```

完整 EVM/MCP 矩阵包含 25 组 HTTP 语言组合，默认 Rust/Go 范围为 4 组。
Solana、MPP Tempo 和 A2A 使用独立场景与证据。Runner 默认保留环境并生成时间戳报告。
环境准备、协议配置、恢复检查、截图和清理方式见 [MarketPulse/QuantStream 参考应用](use-cases/marketpulse-feed-subscription/README_CN.md)。

## 部署

### 发布产物

| 产物 | OCI 地址 | 用途 |
|---|---|---|
| Runtime | `ghcr.io/wl4g-blockchain/agentvault:<version>` | `serve`、`console`；组合或独立的 Payer/Payee 角色 |
| Web UI | `ghcr.io/wl4g-blockchain/agentvault-web:<version>` | 静态 React 运维 Dashboard |
| Helm Chart | `oci://ghcr.io/wl4g-blockchain/agentvault-charts:<version>` | 网关、后端、Dashboard 和中间件依赖 |

Linux AMD64 二进制压缩包见 [Releases](https://github.com/wl4g-blockchain/agentvault/releases)。
PR 每次更新会取消此前 CI，构建 AMD64/ARM64 dirty 镜像和 OCI Chart，
执行单元、集成以及 Docker、Kubernetes E2E 测试。
合并后，[发布流水线](.github/workflows/release.yml) 直接晋升该 PR 最新通过验收的产物，
不重新构建；验证正式产物后，删除该 PR 各次提交的 dirty 镜像索引和 Chart 版本。
清理也覆盖经 GitHub 确认归属于已合并 PR 的历史 dirty 标签。
Runtime、Web 与 Chart 共用一个正式版本号，镜像 `latest` 指向该版本。
`refactor:` 升级主版本，`feat:` 升级次版本，其余 PR 标题升级补丁版本。

镜像命名空间为 `wl4g-blockchain`，工作流使用仓库自带的 `GITHUB_TOKEN`。
活跃 PR 的 dirty 产物保留至晋升成功；正式索引引用的无标签平台清单会保留。

![AgentVault 物理部署](docs/architecture/assets/agentvault—physical-architecture.png)

### 使用 Helm 安装

安装前，从仓库模板准备 `agentvault-secrets`，将密钥载荷保存在仓库外：

```bash
umask 077
export AGENTVAULT_NAMESPACE=agentvault
export AGENTVAULT_SECRET_FILE="$PWD/../agentvault-secrets.env"
cp deploy/helm/agentvault/bootstrap/agentvault-secret.env.example "$AGENTVAULT_SECRET_FILE"
# 将全部占位符替换为生产密钥值。
${EDITOR:-vi} "$AGENTVAULT_SECRET_FILE"
deploy/helm/agentvault/bootstrap/setup-secret-k8s.sh \
  --namespace "$AGENTVAULT_NAMESPACE" --secret-file "$AGENTVAULT_SECRET_FILE"
```

AuthGuard 4.0.0 有独立 Secret 与初始化要求，通过显式的中间件 release 设置
`authguard-middleware.enabled=true` 安装；普通 AgentVault release 保持该值为 `false`。
在部署 values 和 Secret 源中配置实际 Gateway 域名、Application 及双方一致的 context HMAC 密钥。
详见 [Helm 指南](deploy/helm/agentvault/README.md)。

4.0.0 集成采用共享证书签发、后端与 gRPC 的 TLS 校验，以及分离的 AuthN/AuthZ env 凭据。
先准备 Certificate 再安装工作负载；普通私有服务监听保留原有的传输启用选择。

Dashboard 以模块联邦嵌入 AuthGuard 访问管理，共享语言与主题，支持返回业务工作台，
管理凭据仅保存在内存中。Hosted Login、OIDC 与管理 API 复用业务 Gateway 的同一来源。

先将 `AGENTVAULT_VERSION` 设置为 Releases 页面中的已发布版本，再安装：

```bash
helm upgrade --install agentvault oci://ghcr.io/wl4g-blockchain/agentvault-charts \
  --version "${AGENTVAULT_VERSION:?Set AGENTVAULT_VERSION to a published release version}" \
  --namespace "$AGENTVAULT_NAMESPACE" \
  --values "${AGENTVAULT_VALUES_FILE:?Set AGENTVAULT_VALUES_FILE to public deployment settings}" \
  --set agentvault.backend.secrets.kubernetes.existingSecret=agentvault-secrets
```

单机部署见 [Docker Compose 拓扑](deploy/docker/README.md)。部署模式与角色边界见[架构规范](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md#deployment)。

### 配置与密钥

原生配置采用强类型 YAML、`snake_case` 字段和 `AGENTVAULT__...` 标量覆盖，优先级为 defaults < YAML < environment。
复杂 Chart 配置通过 `--set-file agentvault.agentvault-config=agentvault.yaml` 提供。

凭据、Wallet KEK、恢复密钥和审批签名密钥归运营方 Secret 源管理。
运行时字段与 SecretRef 见 [`etc/agentvault.yaml`](etc/agentvault.yaml)，Kubernetes、GCP、AWS、Vault 初始化选项见 [Helm 指南](deploy/helm/agentvault/README.md)。

PostgreSQL、Redis、Jaeger 复用 `deploy/helm/agentvault/charts/` 下的未修改官方压缩包。
已有服务可通过部署开关替换内置实例。健康与指标接口保留在私有 management 监听器。

## 管理与集成

### 配置支付资源与审批

通过 Dashboard 或控制台管理 **Client → Scenario → Policy → Wallet membership**、Price 和 Approver。
共享 Wallet 保留聚合硬限额，审批只绑定一个 Intent，不改写长期 Policy。

```bash
agentvault --config /etc/agentvault/agentvault.yaml console import /path/to/resources
agentvault --config /etc/agentvault/agentvault.yaml console list client
agentvault --config /etc/agentvault/agentvault.yaml console list scenario
agentvault --config /etc/agentvault/agentvault.yaml console wallet create wallet.yaml
agentvault --config /etc/agentvault/agentvault.yaml console wallet list
```

[规范资源导入器](deploy/helm/agentvault/README.md#import-declarative-payment-resources) 支持幂等重放并校验配置漂移。
钱包查询仅暴露公开元数据，托管密钥仅供运行时受约束签名边界使用。

### 保护业务服务

在购买方客户端接入 Payer SDK，在资源服务接入 Payee SDK。
五种语言共享协议契约和统一的 `AgentVault` 入口，原生适配器处理 Challenge、授权后的重试、验证上下文与结算回执。

适配器与 A2A TaskStore 归属见 [SDK 接入指南](src/sdk/README.md)。应用沿用同一 `run_id`，持久化自己的执行和交付状态，包括确认付款后的重试。

### 运维 Dashboard

Dashboard 覆盖付款/收款交易、审批、余额、Ledger、Client、Scenario 和 Wallet 公开元数据。
本地开发、网关路由与钱包加密导入见 [Web 指南](web/README.md)。

## 文档

- [文档导航](docs/index.md) · [English project overview](README.md)
- [支付架构规范](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md) · [English](docs/architecture/AgentVault-Payment-Architecture-Whitepaper.md)
- [Helm 部署](deploy/helm/agentvault/README.md) · [Docker Compose](deploy/docker/README.md)
- [SDK 接入](src/sdk/README.md)
- [MarketPulse/QuantStream 参考应用](use-cases/marketpulse-feed-subscription/README_CN.md) · [English](use-cases/marketpulse-feed-subscription/README.md)
- [架构参考](docs/architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md#references)

## 许可证

AgentVault 使用 [Apache License 2.0](LICENSE)。

## 联系方式

如有问题、建议或支持需求：

- **Issues：** [github.com/wl4g-blockchain/agentvault/issues](https://github.com/wl4g-blockchain/agentvault/issues)

## 致谢

AgentVault 使用以下开源项目与标准：

- [AuthGuard](https://github.com/wl4g/authguard) · [Envoy](https://www.envoyproxy.io/) · [Envoy Gateway](https://gateway.envoyproxy.io/)
- [Tokio](https://tokio.rs/) · [Axum](https://github.com/tokio-rs/axum)
- [x402](https://github.com/x402-foundation/x402) · [A2A x402 extension](https://github.com/google-agentic-commerce/a2a-x402) · [MPP Go](https://github.com/tempoxyz/mpp-go)
- [Alloy](https://github.com/alloy-rs/alloy) · [Solana](https://solana.com/)
- [SQLx](https://github.com/launchbadge/sqlx) · [PostgreSQL](https://www.postgresql.org/) · [Redis](https://redis.io/)
- [React](https://react.dev/) · [Vite](https://vite.dev/)
- [OpenTelemetry](https://opentelemetry.io/) · [Prometheus](https://prometheus.io/)
