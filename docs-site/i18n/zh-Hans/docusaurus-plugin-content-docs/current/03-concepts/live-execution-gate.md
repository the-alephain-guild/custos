---
title: "执行准入"
sidebar_position: 3
---

签名部署在创建引擎前执行准入检查。被拒绝的部署产生类型化终止结果；可恢复运行故障使用独立的有界重试路径。

## 签名通道检查

| 检查 | 适用范围 |
|---|---|
| 已验证的产物运行能力 | 所有模式 |
| 运行模式与签名指令匹配 | 所有模式 |
| 宿主支持模式与 connector | 所有模式 |
| 凭据声明 `trade_no_withdraw` | Testnet/live |
| 运行组合已启用 live 执行 | Live |
| 存在正确绑定的签名晋升证据 | Live |
| 策略基于 runner 镜像中的工具包与引擎构建 | Live 拒绝；testnet 与 sandbox 告警（Nautilus 宿主） |

live 默认关闭。签名 daemon 会验证与当前镜像及源码版本匹配的运行环境批准材料。通过后仍须验证每次部署的签名晋升证据、产物和风险策略，详见[生产准备](/operator-guide/production-preparation)。

工具包与引擎检查在发布材料通过验证之后、策略激活之前进行，所以在 live 上被拒绝的策略，其代码既不会被导入，也不会被构造。这次拒绝对该部署是终局的，不消耗重启预算。拒绝原因为 `runtime_toolkit_differs_from_build`、`runtime_engine_differs_from_build`、`runtime_toolkit_source_build`（无法确认镜像中的工具包）或 `build_toolkit_unreadable`（发布物没有记录构建时使用的工具包与引擎）。在 Nautilus 宿主上，testnet 与 sandbox 照常部署，并签一条告警；`sandbox-sim` 不加载策略代码，也不做这项检查。见[策略工具包](/toolkit/overview#toolkit-and-engine-in-the-runner-image)。

`sandbox-sim` 仅支持 sandbox。Nautilus 的 connector 声明按模式区分，详见自动生成的[支持表](/engines/nautilus-trader)。Binance、SoDEX 和 OKX 均提供现货及线性永续配置路径；账户与发布验收仍需分别完成。

## 离线准入

离线操作通过 `--reconcile-strategy-id` 显式选择。独立模式门在解析/发布 spec 或读取凭据前拒绝 live。它使用本地策略材料，不依赖签名发布能力，也不产生晋升证据。本地安全检查仍然运行。

## 核对实现

签名 supervisor 的准入检查位于 `src/custos/core/engine_lifecycle.py`，离线边界位于 `src/custos/offline/mode_guard.py`。相关测试包括 `tests/test_engine_lifecycle.py`、`tests/test_nautilus_host_capability.py`、`tests/test_nt_venue_wiring.py` 和 `tests/test_offline_mode_guard.py`。

准入确认执行资格；持续敞口和回撤控制见[断线时的安全控制](/trust-model/safety-survives-disconnect)。
