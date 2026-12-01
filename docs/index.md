# AgentVault documentation / 文档导航

AgentVault provides policy-controlled outbound payments and evidence-based inbound settlement through HTTP SDKs.

AgentVault 通过 HTTP SDK，提供受策略约束的付款和以可信结算证据为依据的收款能力。

## Architecture / 架构

- [Architecture overview — English](architecture/overview.md)
- [架构概览 — 中文](architecture/overview_ZH.md)
- [Payment architecture whitepaper — English](architecture/AgentVault-Payment-Architecture-Whitepaper.md)
- [支付架构白皮书 — 中文](architecture/AgentVault-Payment-Architecture-Whitepaper_ZH.md)
- [Logical architecture](architecture/assets/agentvault-logical-architecture.png)
- [Physical architecture](architecture/assets/agentvault—physical-architecture.png)

The whitepapers define the architecture and interface requirements; the overviews provide the reading entry. Both language editions reference the same English diagrams.

PNG exports support Markdown previews. Editable SVG sources remain alongside them;
when changing a diagram, edit its SVG and regenerate the matching PNG.

白皮书定义正式架构与接口要求，总览提供阅读入口。中英文版本引用同一组英文架构图。

PNG 用于 Markdown 预览，SVG 编辑源保留在同一目录；修改架构图时，编辑 SVG 并重新导出同名 PNG。

## Implementation and operations / 实现与运维

- [Application SDKs and A2A integration](../src/sdk/README.md)
- [Docker deployment](../deploy/docker/README.md)
- [Helm deployment and Secret bootstrap](../deploy/helm/agentvault/README.md)
- [MarketPulse end-to-end verification](../use-cases/marketpulse-feed-subscription/README.md)
- [MarketPulse 端到端验证与验收](../use-cases/marketpulse-feed-subscription/README_CN.md)
