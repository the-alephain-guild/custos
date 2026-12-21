---
title: "策略工具包"
sidebar_position: 1
---

工具包定义策略执行 ABI 及 Custos 消费的产物元数据。ARX 提供发布选择和部署意图，Custos 在导入代码前验证材料。

## 软件包

<!-- generated:packages -->

| 包 | 源码版本 | Python |
|---|---|---|
| `custos-strategy-toolkit` | `0.1.0` | `>=3.11` |
| `custos-strategy-toolkit-nautilus` | `0.1.0` | `>=3.12,<3.13` |

<!-- /generated:packages -->

Nautilus 包要求 base toolkit 版本精确匹配。支持平台与依赖安装方式见[安装指南](/getting-started/installation)。

## 执行 ABI

entry-point group 为 `alephain.strategy_runtime.v1`。适配器接收验证后的 `StrategyExecutionContext`，以 `deployment_instance_id` 寻址运行实例。spec id、摘要和 generation 记录来源与顺序。

有效配置使用有限 `Decimal` 数字解析，拒绝重复键，递归冻结容器并重算 `effective_config_digest`。适配器必须使用传入配置，不能另读默认值或修改配置。

`sha256-canonical-json-v1` 使用紧凑 UTF-8、递归排序的对象键、原序数组和有限 Decimal 值。实现其他编码器时应使用契约测试向量。

## 产物边界

`StrategyArtifactRefV1` 描述签名前的可执行文件、manifest、运行产物、SBOM 和契约 schema。独立 attestation、审批、发布选择和部署状态不属于该引用。

runner 通过认证后的发布解析接口取得完整 release BOM，验证所有成员和独立证据，将下载内容隔离，原子激活不可变目录，完成验证后再导入。产物元数据不能选择自己的信任根。详见[签名验证](/toolkit/artifact-signing)与[物化](/toolkit/artifact-materialization)。

## runner 镜像里的工具包与引擎 {#toolkit-and-engine-in-the-runner-image}

策略不自带工具包。它运行在 runner 镜像里安装的工具包与引擎上，所以策略代码用什么执行，由镜像决定。

官方发布镜像只安装已授权的工具包版本。构建镜像时，已安装工具包的身份从其字节算出，写入 `/usr/local/share/custos/toolkit-identity.json`。运行时，runner 只把它当作普通文件读取，并与已安装的包版本交叉核对；文件缺失、读不出或与已装版本矛盾，都按身份不明的工具包处理。从源码构建的镜像没有这个文件。

每个策略发布物都记录了构建时使用的工具包与引擎版本。激活策略之前，runner 把这份记录与镜像比对：

| 模式 | 工具包或引擎不同，或无法确认 |
|---|---|
| Live | 拒绝这次部署，策略代码不会被导入，也不会被构造 |
| Testnet 与 sandbox | 照常部署；runner 写一条本地告警，并为每次部署签一条运行日志（runner 重启后的恢复部署也算一次），组件为 `custos.runtime`，消息为 `runtime_toolkit_differs` |

runner 会持续尝试签这条日志，直到记录下来；部署停止时若仍未签上，会改为留下一条本地错误；下「已丢失」的结论之前，先看[排障](/operator-guide/troubleshooting)。告警来自 Nautilus 宿主。`sandbox-sim` 引擎不加载策略代码，所以既不检查也不告警。sandbox 使用的开发快照，按其 wheel 元数据里对工具包与引擎的精确版本约束比对。

升级 runner 镜像或其引擎之前，要先用新镜像的工具包与引擎重新发布每个 live 策略，否则升级后会被拒绝。先后顺序与升级前检查见[升级路径](/release-governance/upgrade-paths#live-runner-upgrades)。

## 止损 {#stops}

持仓怎样保护由 `risk.trade.sl_tp_mode` 决定。`exchange` 与 `hybrid` 模式下，工具包按配置算出止损价并挂到交易所；`native_trailing` 模式由交易所追踪；`tick` 模式没有止损。`strategy` 模式下由你的策略自己定价，见[策略自定价格的止损](/toolkit/strategy-priced-stops)。

## 开发检查

`make toolkit-typecheck` 检查 base 和 Nautilus 包。修改策略集成时运行相关契约测试，并使用匹配版本的工具包。

当前尚未开放生产使用。支持流程与限制见[发布状态](/release-governance/release-status)。
