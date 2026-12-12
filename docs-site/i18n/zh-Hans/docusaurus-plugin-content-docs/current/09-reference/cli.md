---
title: "CLI 参考"
sidebar_position: 1
---

`arx-runner` 是 runner 的控制台接口。在源码仓库使用 `uv run arx-runner`，或在已激活环境中直接使用 `arx-runner`。`python -m custos` 已停用。runner 不提供 HTTP 管理 API。

## 命令索引

| 命令 | 用途 |
|---|---|
| `enroll` | 获取 ARX 认证的机器身份 |
| `credential verify/rotate/revoke` | 管理注册后的凭据 |
| `identity standalone` | 创建离线使用的本地未认证身份 |
| `vault put/verify/list` | 存储和检查本地交易所凭据 |
| `nats bootstrap` | 通过 `--profile standalone` 初始化自有离线 stream |
| `deployment validate/publish/schema` | 校验或发布 `OfflineDeploymentSpec`（仅限 sandbox/testnet），或输出其接受的 spec 版本与 schema |
| `nats-transport enroll/rotate/revoke/resume/verify` | 管理签名通道传输授权 |
| `publish-capability` | 使用已注册身份发布签名能力版本 |
| `release-policy generate-development-authority/issue` | 创建本地发布信任策略材料；开发 authority 不构成生产批准 |
| `start` | 启动所选通道 |
| `health` | 读取本地就绪文档 |

## 启动 runner

签名部署消费要求 `--reconcile`、已注册身份、能力与信任输入，以及至少一个 `--enabled-mode`。重复该参数可增加签名传输会话。Nautilus 宿主仍在同一 event loop 上只允许一个活动 node。

离线操作要求 `--reconcile-strategy-id`、已有本地身份和 `--nats-url`。它从 spec 读取模式，用 `--offline-state` 保存独立数据库，并以 `--runner-label` 报告状态，默认 label 为 runner UUID。离线通道拒绝 live。`--production-state-root` 用于签名通道，不能选择离线组合。

签名 sandbox/testnet 通道的实验性外部来源接收，需要同时提供三个 `--external-source-*` 参数、正在运行且已准入的 Nautilus 部署，以及独立预配置的 NATS 凭据。该功能默认关闭，不用于 live 或离线通道。若来源授权或传输失效，新的来源入场将停止，已有仓位继续受本地保护；可查看 runner 的来源订阅故障日志。

详见[签名 sandbox](/getting-started/first-sandbox-run)、[独立 sandbox](/getting-started/standalone-sandbox)和[配置参考](/reference/configuration)。

## 发布能力

`publish-capability` 先把发布进程观测到的 `runtime`（`distribution`、`image_digest`、`source_revision`、`engine`、`engine_version`）加进清单，再签名。清单里不要写 `runtime`；与观测不一致的会被拒绝。在镜像中运行时，为该命令和 `start` 都设置 `CUSTOS_RUNTIME_IMAGE_DIGEST`，取值为发布版本的索引摘要。从源码仓库运行时不设置：运行时为 `development`，可以跑 sandbox，但永远不能作为实盘晋升的运行时依据。两个命令都需要安装 Nautilus extra，因为引擎版本取自已安装的包。

能力回执声明的运行时与当前运行的不一致时，`start` 拒绝启动签名通道。更换镜像或引擎之后，在新的运行环境里重新发布能力并重启。详见[运行时身份](/operator-guide/production-preparation#runtime-identity)。

### 首次发布镜像能力

已接入但尚无部署实例的 testnet Runner 使用 `publish-capability --initial-onboarding TENANT RUNNER REVISION`。三个参数依次为租户、Runner 标识和镜像源码的完整提交号。按普通发布方式设置镜像索引摘要，在同一状态根下使用默认文件名。该选项与清单、代次和幂等参数互斥。

首次发布声明开账放行通道，实例绑定和已合格账户模型均为空。能力版本固定为 1。进程丢失响应时，重试沿用同一组操作标识。本地回执完全匹配时返回 `state=existing`，不再发请求。回执不符时停止。首次发布和续跑均需另行核对后端重启及消费者就绪。不要删除已有回执来申请新版本。

重启后只读核对时，在 `--initial-onboarding` 后加 `--existing-only`。回执缺失时命令失败，不会重新发布。首次发布和普通发布使用同一把目录排他锁，已有发布操作时应等其结束后再试。

## 首次接入 testnet 传输

确认后端重启后，在 `nats-transport enroll` 命令中加上 `--initial-onboarding TENANT RUNNER`，使用接入时记录的同一个 HTTPS 地址和已批准的首次签发授权编号。该选项要求标准状态路径和支持开账放行、尚未绑定实例的第一代镜像能力。它不适用于轮换、撤销或 live 模式。

中断后重复原命令。只有同一授权编号、租户、Runner 和 testnet 模式的首次签发才能续跑。第一代已经生效时只返回本地状态 `existing`，不提交本次提供的授权编号。不能据此认定新的授权已被消费。须另行向运维人员核对当前代次并执行下方的只读检查。另两种成功状态为首次签发 `issued` 和续跑完成 `resumed`。

返回的传输配置无法承载已声明的开账通道时，本机保留原来的待办。停止接入，请运维人员向服务端核对同一笔授权的状态。不要删除待办或再次发起签发。如果服务端已完成，须先由运维人员处理两侧差异，再决定何时继续原操作。

## 核对本机接入状态

在 testnet 镜像中执行 `nats-transport verify` 时加上 `--onboarding-readback`，可以核对本机身份、能力回执、实际镜像运行时和当前传输状态。使用同一状态根下的 `runner.toml`、`vault/runner-machine.enc`、`runner-capability.json` 和 `vault/runner-nats-transport`，镜像索引摘要设置须与发布能力时一致。

成功时输出一行 JSON，包含 `tenant_id`、`runner_id`、`capability_version`、`enabled_mode` 和 `nats_credential_generation`。状态不一致或传输操作尚未完成时失败，不输出摘要。该命令只在本机核对，不连接控制面，也不启动 Runner。启动前应另行取得控制面的读回结果并逐项比较。

## 配置要点

- `vault put` 要求选择一种秘密输入方式。优先使用 `--api-secret-stdin`，命令行秘密可能出现在进程列表和历史记录中。
- `--scope-digest` 绑定签名通道的凭据范围。离线 spec 引用本地 key id，并单独派生宿主范围。
- `deployment --mode` 断言 spec 模式，不转换模式。`--strategy-dir` 在内存中绑定或校验目录摘要，不改写 spec 文件。
- `credential rotate/revoke` 要求 `--reason`。独立身份不能使用这些远端生命周期操作。
- 发布信任策略签发需要匹配的 authority key 和 Sigstore 身份/根，详见[部署指南](/operator-guide/deployment)。

## 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 命令成功；`health` 判定通过 |
| `1` | 操作失败或健康状态未就绪 |
| `2` | Parser 用法错误或使用了已停用入口 |

## Parser 参考

下表从实际 parser 生成，显示清除可选环境覆盖后的默认值。路径中的 `~` 表示当前用户主目录。运行时可能增加条件，例如签名通道要求 `--enabled-mode`；请结合具体命令的帮助和上方指南使用。

<!-- generated:cli -->

### breaker

### breaker status

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--deployment-instance-id` | 必填 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |
| `--json` | 可选 | `False` | — |

### breaker clear

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--deployment-instance-id` | 必填 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |
| `--operator` | 必填 | — | — |
| `--reason` | 必填 | — | — |

### credential

### credential verify

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |

### credential rotate

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--reason` | 必填 | — | — |
| `--age-recipient` | 可选 | — | — |

### credential revoke

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--reason` | 必填 | — | — |
| `--authority-path` | 可选 | `~/.arx/runner-capability.json` | — |
| `--ready-file` | 可选 | `~/.arx/state/runner-ready.json` | — |

### deployment

### deployment validate

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--spec-file` | 必填 | — | — |
| `--strategy-dir` | 可选 | — | — |
| `--mode` | 可选 | — | — |

### deployment publish

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--spec-file` | 必填 | — | — |
| `--tenant-id` | 必填 | — | — |
| `--strategy-id` | 必填 | — | — |
| `--nats-url` | 可选 | `nats://localhost:4222` | — |
| `--strategy-dir` | 可选 | — | — |
| `--mode` | 可选 | — | — |

### deployment schema

### enroll

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--token-file` | 必填 | — | — |
| `--backend` | 必填 | — | — |
| `--tenant-id` | 必填 | — | — |
| `--runner-id` | 必填 | — | — |
| `--agent-version` | 可选 | — | — |
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | `~/.arx/vault/runner-machine.enc` | — |
| `--age-recipient` | 可选 | — | — |

### publish-capability

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--manifest` | 同组选一 | — | — |
| `--initial-onboarding` | 同组选一 | — | — |
| `--existing-only` | 可选 | `False` | — |
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--authority-path` | 可选 | `~/.arx/runner-capability.json` | — |
| `--idempotency-key` | 可选 | — | — |
| `--capability-version-id` | 可选 | — | — |
| `--capability-version` | 可选 | — | — |

### release-policy

### release-policy generate-development-authority

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--private-key-output` | 必填 | — | — |
| `--public-key-output` | 必填 | — | — |
| `--receipt-output` | 必填 | — | — |

### release-policy issue

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--authority-private-key` | 必填 | — | — |
| `--authority-public-key` | 必填 | — | — |
| `--sigstore-trusted-root` | 必填 | — | — |
| `--policy-id` | 必填 | — | — |
| `--version` | 必填 | — | — |
| `--not-before` | 必填 | — | — |
| `--expires-at` | 必填 | — | — |
| `--issuer` | 必填 | — | —; 可重复 |
| `--workflow-identity` | 必填 | — | —; 可重复 |
| `--source-repository` | 必填 | — | —; 可重复 |
| `--envelope-output` | 必填 | — | — |
| `--receipt-output` | 必填 | — | — |
| `--environment-output` | 必填 | — | — |

### health

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--ready-file` | 可选 | `~/.arx/state/runner-ready.json` | — |
| `--json` | 可选 | `False` | — |

### identity

### identity standalone

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--tenant-id` | 必填 | — | — |
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | `~/.arx/vault/runner-machine.enc` | — |
| `--age-recipient` | 可选 | — | — |
| `--valid-days` | 可选 | `365` | — |

### local

### local prepare

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--strategy-wheel` | 必填 | — | — |
| `--strategy-manifest` | 必填 | — | — |
| `--release-bom` | 必填 | — | — |
| `--effective-config` | 必填 | — | — |
| `--toolkit-identity` | 可选 | `/usr/local/share/custos/toolkit-identity.json` | — |

### local authorize

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--authorization-epoch` | 必填 | — | — |
| `--not-before-utc` | 可选 | — | — |
| `--expires-at-utc` | 必填 | — | — |
| `--exit-until-utc` | 必填 | — | — |

### local authorize-handoff

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--authorization-epoch` | 必填 | — | — |
| `--transfer-id` | 必填 | — | — |
| `--target-run-id` | 必填 | — | — |
| `--target-descriptor-sha256` | 必填 | — | — |

### local simulation-init

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--state-root` | 必填 | — | — |

### local start

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--strategy-wheel` | 必填 | — | — |
| `--strategy-manifest` | 必填 | — | — |
| `--release-bom` | 必填 | — | — |
| `--effective-config` | 必填 | — | — |
| `--toolkit-identity` | 可选 | `/usr/local/share/custos/toolkit-identity.json` | — |
| `--state-root` | 必填 | — | — |
| `--permit` | 必填 | — | — |
| `--operator-public-key` | 必填 | — | — |
| `--simulation-session-file` | 必填 | — | — |
| `--operator-id` | 必填 | — | — |
| `--simulation-origin` | 必填 | — | — |

### local production-status

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |

### local production-handoff-check

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--chain-check` | 可选 | `False` | — |

### local production-handoff-verify-flat

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-handoff-export

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-handoff-verify-prepared

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |
| `--prepared-receipt` | 必填 | — | — |

### local production-handoff-commit

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |
| `--prepared-receipt` | 必填 | — | — |

### local production-handoff-export-commit

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-handoff-export-opening

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-handoff-export-return-source

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--deployment-instance-id` | 必填 | — | — |

### local production-handoff-return-commit

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |
| `--return-authorization` | 必填 | — | — |

### local production-preflight

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--strategy-wheel` | 必填 | — | — |
| `--strategy-manifest` | 必填 | — | — |
| `--release-bom` | 必填 | — | — |
| `--effective-config` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-start

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--strategy-wheel` | 必填 | — | — |
| `--strategy-manifest` | 必填 | — | — |
| `--release-bom` | 必填 | — | — |
| `--effective-config` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local cex-seal

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--credential-id` | 必填 | — | — |
| `--connector` | 必填 | — | `okx_perpetual`, `binance_perpetual` |
| `--pair` | 必填 | — | — |
| `--region` | 可选 | `global` | `global`, `eea`, `us` |
| `--age-recipient` | 必填 | — | — |
| `--sops` | 必填 | — | — |
| `--output` | 必填 | — | — |

### local cex-preflight

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--credential-id` | 必填 | — | — |
| `--connector` | 必填 | — | `okx_perpetual`, `binance_perpetual` |
| `--pair` | 必填 | — | — |
| `--region` | 可选 | `global` | `global`, `eea`, `us` |
| `--initialize` | 可选 | `False` | — |
| `--watch` | 可选 | `False` | — |

### nats

### nats bootstrap

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--profile` | 必填 | — | `standalone` |
| `--nats-url` | 可选 | `nats://localhost:4222` | — |
| `--tenant-id` | 必填 | — | — |
| `--timeout-secs` | 可选 | `30.0` | — |

### nats-transport

### nats-transport enroll

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--crucible-url` | 必填 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | 必填 | — | — |
| `--operation-timeout-secs` | 可选 | `300.0` | — |
| `--age-recipient` | 可选 | — | — |
| `--initial-onboarding` | 可选 | — | — |

### nats-transport rotate

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--crucible-url` | 必填 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | 必填 | — | — |
| `--operation-timeout-secs` | 可选 | `300.0` | — |
| `--age-recipient` | 可选 | — | — |

### nats-transport revoke

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--crucible-url` | 必填 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | 必填 | — | — |
| `--operation-timeout-secs` | 可选 | `300.0` | — |
| `--age-recipient` | 可选 | — | — |

### nats-transport resume

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--crucible-url` | 必填 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--operation-timeout-secs` | 可选 | `300.0` | — |
| `--age-recipient` | 可选 | — | — |

### nats-transport verify

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--onboarding-readback` | 可选 | `False` | — |

### start

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--nats-transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--enabled-mode` | 可选 | — | `sandbox`, `testnet`, `live`; 可重复 |
| `--development-local-nats-url` | 可选 | — | — |
| `--nats-sim-url` | 可选 | — | — |
| `--nats-sim-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-sim-server-name` | 可选 | — | — |
| `--nats-sim-issuer-public-key` | 可选 | — | — |
| `--nats-live-url` | 可选 | — | — |
| `--nats-live-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-live-server-name` | 可选 | — | — |
| `--nats-live-issuer-public-key` | 可选 | — | — |
| `--vault-dir` | 可选 | `~/.arx/vault` | — |
| `--reconcile` | 可选 | `False` | — |
| `--reconcile-strategy-id` | 可选 | — | — |
| `--runner-label` | 可选 | — | — |
| `--nats-url` | 可选 | `nats://localhost:4222` | — |
| `--offline-state` | 可选 | `~/.arx/state/offline-lane.db` | — |
| `--crucible-domain-public-key` | 可选 | `~/.arx/crucible-domain-event.pub` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--crucible-domain-key-id` | 可选 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--engine` | 可选 | `nautilus` | `nautilus`, `sandbox-sim` |
| `--ready-file` | 可选 | `~/.arx/state/runner-ready.json` | — |
| `--runner-capability` | 可选 | `~/.arx/runner-capability.json` | — |
| `--native-runtime-bundle` | 可选 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |
| `--development-artifact-root` | 可选 | `~/.alephain/v1-team/strategy-artifacts` | — |
| `--development-producer-repository` | 可选 | `[]` | —; 可重复 |
| `--artifact-quarantine-dir` | 可选 | `~/.arx/state/artifact-quarantine` | — |
| `--artifact-activation-dir` | 可选 | `~/.arx/state/artifact-activations` | — |
| `--artifact-cache-dir` | 可选 | `~/.arx/state/artifact-cache` | — |
| `--artifact-registry` | 可选 | `ghcr.io` | — |
| `--artifact-registry-username` | 可选 | — | — |
| `--artifact-release-policy-envelope` | 可选 | — | — |
| `--artifact-release-policy-key-id` | 可选 | — | — |
| `--artifact-release-policy-public-key` | 可选 | — | — |
| `--artifact-sigstore-trusted-root` | 可选 | — | — |
| `--runner-fact-snapshot-interval-secs` | 可选 | `10.0` | — |
| `--runner-fact-period-secs` | 可选 | `86400` | — |
| `--runner-fact-period-retry-secs` | 可选 | `30.0` | — |
| `--runtime-promotion-receipt` | 可选 | — | — |
| `--runtime-promotion-bundle` | 可选 | — | — |
| `--runtime-sigstore-trusted-root` | 可选 | — | — |
| `--runtime-image-digest` | 可选 | — | — |
| `--runtime-source-revision` | 可选 | — | — |
| `--production-state-root` | 可选 | — | — |
| `--external-source-instance-id` | 可选 | — | — |
| `--external-source-authorization` | 可选 | — | — |
| `--external-source-nats-credentials` | 可选 | — | — |

### vault

### vault put

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--key-id` | 必填 | — | — |
| `--tenant-id` | 必填 | — | — |
| `--api-key` | 必填 | — | — |
| `--api-passphrase-env` | 可选 | — | — |
| `--scope-digest` | 必填 | — | — |
| `--api-secret-stdin` | 同组选一 | `False` | — |
| `--api-secret-env` | 同组选一 | — | — |
| `--api-secret` | 同组选一 | — | — |
| `--age-recipient` | 可选 | — | — |
| `--permission-scope` | 可选 | `trade_no_withdraw` | `trade_no_withdraw` |
| `--vault-dir` | 可选 | `~/.arx/vault` | — |

### vault verify

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--key-id` | 必填 | — | — |
| `--tenant-id` | 必填 | — | — |
| `--vault-dir` | 可选 | `~/.arx/vault` | — |
| `--age-key-file` | 可选 | — | — |

### vault list

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--vault-dir` | 可选 | `~/.arx/vault` | — |

<!-- /generated:cli -->
