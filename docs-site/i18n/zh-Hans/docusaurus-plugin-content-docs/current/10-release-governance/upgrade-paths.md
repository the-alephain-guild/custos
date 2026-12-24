---
title: "升级路径"
sidebar_position: 2
---

升级前记录当前 Git revision 或 image digest、依赖 lock 和状态路径，保留身份、加密凭据及一致数据库备份。先看[发布状态](/release-governance/release-status)，区分源码版本、已发布候选产物和受支持稳定版本。

## Nautilus 2 checkout

当前适配器在 Python 3.12 上使用 NautilusTrader 2 API。通过 `make install-nt` 安装兼容依赖，不要单独升级引擎包。

1. 通过正常目标状态路径停止受影响部署，检查交易所持仓和订单。
2. 在目标 checkout 执行 `make install-nt`。
3. 运行相关源码、类型与引擎检查。
4. 在 sandbox 演练启动、就绪和停止，再运行 testnet。
5. 重建本地镜像并核对 revision 标签。

宿主在同一 event loop 上只接受一个活动 node。投资组合初始化后还需可靠估值，引擎就绪才会通过。SoDEX 的模式和输入限制见[此处](/engines/sodex)。

## live runner 升级 {#live-runner-upgrades}

在 live 上，runner 拒绝运行不是基于其自身镜像中的工具包与引擎构建的策略（见[策略工具包](/toolkit/overview#toolkit-and-engine-in-the-runner-image)）。新的 runner 镜像可能改变其中任何一项，所以升级前要对照目标镜像检查每个 live 实例：

1. **准备好可用于 live 的目标镜像。** 它需要有自己的运行环境批准（见[生产准备](/operator-guide/production-preparation#runtime-approval)）。
2. **检查。** 在目标镜像里运行 [`arx-runner toolkit-identity check`](/reference/cli#checking-live-strategies-before-a-runner-upgrade)，输入每个 live 实例的发布材料和目标镜像的批准材料。Custos 目前还不能自行导出这份材料：请向部署管理员索取，每个 live 实例一份，不要自己拼凑。把检查的输出保存为这次升级的证据。
3. **所有实例都一致、镜像也已批准时**，升级 runner。
4. **有实例不一致时，不要在它持仓的情况下升级 runner。**
   1. 按它的停机策略处置持仓。停机策略在它的部署里设定，runner 的 `nt_deploy_started` 日志里以 `shutdown_position_policy` 显示：为 `flatten` 时，停止该实例；为 `preserve` 时，人工平仓（见[应急恢复](/operator-guide/emergency-playbook)）。
   2. 在交易所确认账户已空仓，也没有残留的挂单。
   3. 用目标镜像的工具包与引擎重新发布策略，在目标镜像上取得 testnet 资格，再晋升到 live，作为一次新的部署。
5. **确认实例确实运行新的发布物。** 按第 2 步同样的方式索取新部署的发布材料，在目标镜像里再跑一次检查，结果必须报告该实例一致。runner 的 `nt_deploy_started` 日志只写激活，不写发布物，单靠它说明不了这一点，只看到新的 wheel 也不能。
6. **全部实例都处置完、检查也通过后**，再升级 runner。任何一步失败即停止。

升级后被拒绝的 live 实例不会启动。重新部署之前，runner 上没有任何东西管理它的持仓与挂单，所以要自己在交易所处置。这次拒绝对该部署是终局的，不消耗重启预算；只能通过重新发布恢复。

runner 镜像每次更换引擎版本都有同样的代价：升级前，所有 live 策略都要用新引擎重新发布。

## 没有写明账户的 Binance 部署 {#binance-deployments-that-name-no-account}

Binance 上每个签名的 testnet 和 live 部署，现货和永续都一样，都必须在 `nautilus_config.venue.binance_uid` 里写明账户（见 [Binance 连接器](/engines/binance#name-the-account)）。0.8.0 及更早的版本不检查这一项。之后的 runner 在升级后重新启动部署时，会拒绝没有写明的部署。这次拒绝是终局的，不会重试；退回旧版 runner 也不会再启动这个部署。它如果还有持仓，持仓会留在 Binance 上，没有任何程序看着。升级之前，对每个没有写 UID 的部署：

1. 停止它。`shutdown_position_policy` 为 `flatten` 时，停止会平掉持仓；为默认的 `preserve` 时，要自己平仓。
2. 在 Binance 确认账户没有持仓，也没有残留的挂单，止损单也算。
3. 升级 runner。
4. 写明 UID，重新签发部署。

## testnet 上的现货部署

在 testnet 上，策略自带的工具包与 runner 镜像里的版本不同时仍可运行，只有警告。只有版本一致时，runner 的[现货账户规则](/operator-guide/troubleshooting#spot-coins-without-a-position)才覆盖工具包自己的紧急平仓。所以现货部署请按这个次序升级：

1. 用目标 runner 镜像里的工具包版本构建策略。
2. runner 和策略一起升级，或在策略之后升级。不要先升级 runner。

## 签名与离线输入

签名部署仍由 ARX 提供。本地 `deployment validate/publish` 处理独立的 `OfflineDeploymentSpec`，仅支持 sandbox/testnet，不能校验或发布正式签名部署指令。

`identity standalone` 用于离线操作。不要编辑 `runner.toml` 来转换已注册身份，应使用独立状态根。离线代码目录 hash 与签名不可变发布摘要属于不同契约，不能互换。

## 旧状态布局

旧版单文件交易所金库需要通过 `vault put` 按 key 主动重新配置。解密迁移材料应保存在受保护的本地位置，通过 stdin 提供秘密，验证后移除临时明文。迁移交易所密钥时不要覆盖机器金库。

状态使用 `~/.arx`。保留每个 runner 的元数据/金库绑定；旧身份格式不再受支持时应重新注册。只复制旧注册记录不会生成有效的当前 `runner.toml` 和加密机器身份。

## 回退

恢复经过测试的源码/镜像 revision 及其匹配依赖。复用新版写入的状态前，应检查状态格式与契约兼容性。旧二进制不一定能理解新数据库或签名载荷。保留备份及记录的证据，直到恢复验证完成。

## 生产与 1.0

生产需要独立的已部署验收，本地镜像检查不够。未来 1.0 还需满足文档中的兼容与支持承诺，包括实际履行支持窗口。Sandbox/testnet 本地成功不能授权生产晋升。
