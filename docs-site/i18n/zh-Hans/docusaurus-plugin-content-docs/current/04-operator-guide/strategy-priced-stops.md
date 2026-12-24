---
title: "策略自定止损的运维"
sidebar_position: 8
---

本页写给在 testnet 或 live 上运行 `risk.trade.sl_tp_mode: strategy` 策略的运维人员。其中[状态目录](#state-directory)一节适用于所有基于工具包的策略。实例停不下来时怎么办，与止损模式无关，见[应急恢复](/operator-guide/emergency-playbook#when-a-stop-fails)。

两条通道有两点不同：

| | 签名通道 | 离线 testnet 通道 |
|---|---|---|
| 跨重启的止损记录 | 保存在状态目录里 | 没有。启动时只要发现持仓或止损，就会隔离 |
| 下单 | 平台放行实例之后才能下单。目前的状态见[生产准备](/operator-guide/production-preparation#当前开账准备阶段保持关闭) | 不受限制 |

## 哪里可以部署这个模式 {#where-the-mode-can-be-deployed}

在 testnet 与 live 上，这个模式只能部署在已实测过「策略的止损挂着时交易所受理只减仓平仓」的交易所与账户模式上：停止实例时，runner 正是在止损仍挂在交易所的情况下这样平仓的。目前只有单向持仓的 `binance_perpetual` testnet，实测在 Binance U 本位合约的 demo 交易所上完成。live 与其他交易所尚未实测，在那里部署会被拒绝，原因为 `strategy_venue_capability_not_registered`。拒绝发生在策略运行之前、任何请求发出之前，交易所上的挂单不受影响。

## 哪里可以移动止损 {#where-a-stop-can-be-moved}

在 testnet 上，单向持仓的 `binance_perpetual` 策略可以收紧已经挂出的止损，前提是 runner 保存了下文所说的止损记录。新止损先挂出，交易所受理后再撤掉旧的，所以有一小段时间两张止损同时挂在交易所。两张都只减仓。这一点是在 Binance U 本位合约的 demo 交易所上实测得出的，它与 testnet 接受同一把 API key，看到的账户也相同。

移动止损同样还没有在正式交易所上实测过，而且这个模式目前在 live 上根本不能部署（见上一节）。策略在不支持移动的地方请求移动时，会写一条 `replacing a resting stop is not available on this venue`，止损停在最初挂出的价位。离线 testnet 通道不保存记录，移动请求同样会被拒绝。

## 品种被隔离 {#a-quarantined-instrument}

工具包无法确认某个品种的止损是否可靠时，会隔离这个品种。多数情况发生在启动时：交易所显示的情况与之前记录的不同。隔离期间：

- 已经挂在交易所的止损留在原处，既不移动也不撤销；
- 止损没有覆盖全部持仓时，策略为缺的部分补挂一张，并在每根 K 线上重新检查；
- 策略对它的所有品种都不做决策，既不入场也不出场。

这与部署实例被隔离是两回事。部署实例被隔离，是指实例不再运行；这里实例仍在运行，状态也显示就绪，只是策略不再做决策。

### 怎样认出 {#recognise-it}

在 runner 的输出里查找策略写的这几行：

| 日志包含 | 含义 |
|---|---|
| `Slot stops quarantined:` | 隔离开始，后面是原因 |
| `Its slot stops were quarantined before the restart` | 重启前就已隔离，现在仍然隔离 |
| `of the quarantined position ... is not covered; guarding it at` | 策略正在为没有止损的部分补挂止损 |
| `The quarantine is lifted:` | 隔离已经解除 |

原因说明是哪里不同：

| 原因 | 可能的情况 |
|---|---|
| `a recorded order is no longer open`、`an order filled in part while the process was down` | runner 停机期间，某张止损成交了或被撤了 |
| `the position's quantity is not the one recorded`、`the position's average price ...`、`the position is on the other side`、`a position is open where the checkpoint has none` | 停机期间持仓变了：止损成交、挂着的入场单成交，或有人手工交易 |
| `a protective order rests that the checkpoint does not know` | 有人手工挂了只减仓单，或策略绕开工具包的止损自己挂了一张 |
| `the venue reports no position and nothing confirms the report` | 持仓看起来已经平掉，但 runner 无法确定是否真的读到了交易所的状态 |
| `the slot checkpoint says nothing about it`、`this run keeps no slot checkpoint to judge it by` | 这个实例没有记录文件，或 runner 没有配置状态根目录 |
| `the slot checkpoint found at start cannot be used` | 文件损坏，见[文件读不出](#the-file-cannot-be-read) |
| `an event failed after changing its slot state` | 策略代码抛出了异常，异常内容在前面几行 |

### 怎样处理与解除 {#end-it}

只有持仓平掉，隔离才会解除。没有保留持仓又解除隔离的命令，先暂停再恢复也不能解除。

1. 到交易所查看这个品种的持仓与挂单，确认止损覆盖了全部持仓。如果没有覆盖，而日志反复提示持仓没有覆盖，请立即手工挂一张只减仓的止损。策略不会把你挂的单计算在内，之后仍可能再挂一张自己的。
2. 在交易所平掉持仓。如果交易所因为挂着的止损占用了可平数量而拒绝平仓，先撤掉这些止损，并立即平仓。两步之间不要停顿：到下一根 K 线，策略会把缺少的止损补上。
3. 手工撤掉策略不会自己撤的只减仓单。策略只撤它自己的止损。其他任何只减仓单都会让隔离保持，包括策略绕开工具包自己挂的单，也包括你在第 1 步挂的那张。日志会列出这些单：`protective orders that are not this strategy's to cancel still rest`。
4. 等待 `The quarantine is lifted` 出现。之后策略恢复决策。
5. 在 `binance_perpetual` 上，如果这一行一直不出现，先确认这个品种没有持仓，也没有只减仓单，再停止实例并重新启动。启动时会读取账户并解除隔离。

### 重启后无法解除的情况 {#when-it-cannot-be-lifted-after-a-restart}

如果持仓在 runner 停机期间平掉了，下次启动就看不到持仓。只有在「账户读不出来，启动就一定失败」的交易所，runner 才把看不到持仓当作已经平仓的证据，目前只有 `binance_perpetual` 是这样。在 OKX 等其他交易所，返回空结果也可能是查询失败，所以品种保持隔离。工具包里有让运维人员确认「这个品种已经空仓」的方法，但 runner 目前没有命令能调用它。

要重新交易这个品种，先确认账户在这个品种上既没有持仓也没有挂单，停止该实例，然后创建一个新的部署实例。新实例使用自己的目录，不带旧记录。离线通道不保存任何记录，品种空仓后重启即可。

## 重启后等待放行 {#after-a-restart-before-the-release}

在签名通道上，平台放行之前实例不能下单，止损也发不出去。如果重启后持仓缺少某张止损，它会一直缺着，策略在每根 K 线上重新尝试。

1. 每次带着持仓重启后，都到交易所确认止损覆盖了持仓，不要等到放行之后再看。
2. 没有覆盖时，手工挂一张只减仓的止损。
3. 放行之后，策略会挂出自己的止损，因为它不把你的单计算在内。确认它已经挂出，再撤掉你的那张。缺少止损本身就是一处不同，所以品种通常同时处于隔离状态，按上面的步骤处理。

这段时间不要让任何程序调用策略的 `emergency_close`。它是策略自己的方法，不是 runner 的命令，也不会先确认能否下单。它会先撤掉止损，随后的平仓单却被拒绝，持仓就没有止损了。

## 在同一账户上手工交易 {#trading-by-hand-on-the-same-account}

不要在策略交易的品种上手工开仓。有一种情况容易被忽略：runner 停机期间止损平掉了持仓，有人在 runner 启动之前又手工开了一笔同方向的仓。记录文件里仍是第一笔持仓，新的持仓会被隔离，并且按旧的止损价挂出止损，只要旧价格比策略的外边界更紧。如果市价已经越过旧价格，新持仓会立即被平掉。

如果已经这样做了，请在启动 runner 之前平掉这笔仓，并撤掉它的挂单。

## 状态目录 {#state-directory}

在 testnet 与 live 上，每个部署实例有一个目录：

```text
<state root>/state/protective-checkpoints/<deployment instance id>/
```

状态根目录是 `--production-state-root` 的值，官方镜像设为 `/home/custos/.arx`。目录里有记录持仓、止损与价格的 `protective-slots.json`，以及 `protective-slots.lock`。两个文件都不含凭据。

**不要删除这个目录或其中的文件。** 没有记录，下次启动就认不出持仓的止损，会把它隔离。也不要把它复制给另一个实例，不要用较早的备份覆盖它：旧内容已经与交易所对不上。

没有配置状态根目录的 runner 不保存记录，日志里会有 `protective_checkpoint_directory_not_declared`。离线通道始终没有状态根目录。这两种情况下，testnet 启动时发现的持仓或止损会在这次运行中被隔离。

### 权限要求 {#permissions}

在 testnet 或 live 上启动基于工具包的策略之前，runner 会检查这个目录、状态根目录以及它上面的每一级目录，与策略用哪种止损模式无关。每一级都必须满足：

- 是真实的目录，不是符号链接；
- 属于运行 runner 的用户，或属于 root；
- 组和其他用户不能写。状态根目录之上，属于 root 且带粘滞位的目录（例如 `/tmp`）可以接受。

目录里的两个文件必须是普通文件，属于运行 runner 的用户，其他人不能写。

状态根目录以下缺少的目录由 runner 创建，权限为 `0700`。runner 不会创建状态根目录，也不会替你改正权限。

检查不合格时，实例会立即被隔离，原因为 `protective_checkpoint_directory_unsafe`。日志 `engine_deployment_refused` 的详情里写明是哪个目录、哪里不合格。处理步骤：

1. 逐级查看：对状态根目录及其上每一级目录执行 `ls -ld`。
2. 改正日志里指出的那一级，例如 `chmod go-w <目录>`。
3. 重新发送运行该实例的指令。被拒绝的指令不会自动重试。

目录不存在或读不出时，例如存储卷还没有挂载，runner 会随指令的重试再检查。最后一次重试时仍不可用，指令会被拒绝。

### 文件写不进 {#the-file-cannot-be-written}

磁盘写满或出错时，策略会写日志 `The slot checkpoint could not be written` 并暂停，对所有品种都不做决策。交易所上的止损保留，必需的止损仍会挂出；除非是为了平仓，否则不移动也不撤销任何止损。

请释放空间或修复磁盘，不需要重启。之后的每个事件都会再试一次写入，看到 `The slot checkpoint is written again; the pause for it is lifted` 就说明已经恢复。恢复之前尽量不要重启：文件内容落后于交易所上的止损，重启后持仓很可能被隔离。

### 文件读不出 {#the-file-cannot-be-read}

文件损坏或属于另一个策略时，策略会写日志 `The slot checkpoint in ... cannot be used`。它保留这个文件，本次运行不再写入，不做任何决策，并隔离每个有持仓或有只减仓单的品种。

1. 如果提示的是属主或权限问题，改正后重启实例。
2. 否则按[怎样处理与解除](#end-it)平掉持仓。
3. 停止实例。
4. 把 `protective-slots.json` 移到你保存证据的位置，不要删除。
5. 启动实例。没有文件，交易所上也没有持仓和挂单，实例会正常启动并写出新文件。

如果持仓还在就移走文件，下次启动时持仓会被隔离。

### 目录被占用 {#the-directory-is-held-by-another-writer}

启动失败并提示 `the checkpoint directory ... is held by another writer`，说明目录正在被使用。先确认没有第二个 runner 使用同一个状态根目录。如果没有，就是同一进程里上一次运行没有释放它：策略代码覆盖了 `on_dispose` 却没有调用基类方法时会这样。请重启 runner，并告知策略作者。

## 尚未在真实账户上验证的部分 {#what-has-not-been-tested-on-a-real-account}

本页描述的行为，是在一个能跨运行保留持仓与订单的模拟交易所上测试的。我们还没有在真实的 Binance 账户上验证过：条件单的订单号在重启后是否保持不变。如果会变，每次带着持仓重启都会进入隔离。依赖这个功能之前，请先用签名的 testnet 部署和很小的持仓试一次重启。
