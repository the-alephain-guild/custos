---
title: "应急恢复"
sidebar_position: 5
---

先确认部署通道、受影响实例和交易所敞口。重启或替换 runner 前保留本地状态。

## 连接中断

本地敞口和回撤检查独立于消息传输继续运行。签名 runner 在 outbox 中保留待发布事实，传输恢复后继续投递。离线状态尽力发布，无法发布时应检查本地日志。

连接中断本身不会请求平仓。应分别检查引擎连接、估值与 broker 可用性。

## 检查

```bash
uv run arx-runner health --json
du -h "$HOME/.arx/state/runner-fact-outbox.db"
```

使用自定义路径时同步替换。离线操作应检查 `offline.db` 和最新的 `arx.<tenant>.deployment_status.<runner-label>.<spec-id>`，不应期待签名事实指标。

签名通道出现 SQLite 错误、逾期未完成指令、隔离状态或无效传输授权时应立即调查。建议初始告警阈值：目标/已应用差异或待发布事实年龄超过 30 秒警告、120 秒升级；剩余磁盘少于 2 GiB；策略/传输距过期少于 900 秒。应按工作负载调整告警阈值。授权过期后的运行时拒绝不受告警设置影响。

## 在测试网与实盘上启动前

在测试网与实盘上，由策略自己定止损价的模式（`sl_tp_mode: strategy`）只能部署在已实测过「止损挂着时交易所受理只减仓平仓」的交易所与账户模式上。目前只有单向持仓的 `binance_perpetual` 测试网。其他组合在部署时即被拒绝，原因为 `strategy_venue_capability_not_registered`；拒绝发生在任何请求发出之前，交易所上的挂单不受影响。

另外三种会在交易所挂止损的模式（`exchange`、`hybrid`、`native_trailing`）照常启动。没有实测过的组合，日志里有 `venue_close_with_stops_unmeasured`。在这样的组合上，交易所若以逻辑原因拒绝平仓，策略会撤掉该品种的全部挂单，再补回止损，请留意。

这三种模式启动失败时，会撤掉其品种的挂单，止损也在内。带仓重启而启动失败后，请到交易所核对止损。

## 停止执行

签名通道在 ARX 请求 stopped 目标状态，并等待对应生命周期观测。离线通道沿用 spec id，增加 generation、设置 `lifecycle_state: stopped` 后发布，再检查观测状态。

引擎停止遵循传入的 shutdown policy。默认 `preserve` 策略保留持仓，不能认为进程已停止就完成了平仓。请求平仓时需核对交易所实际成交和剩余持仓。撤单请求也必须确认后才能视为订单已撤销。

正常停止路径不可用时，终止进程会移除本地监督。采用此方法前应明确如何处理未完成订单和持仓；runner 退出后不能保证继续控制敞口。

在签名通道上，如果要停止的实例有持仓，或挂着入场单，请先读下一节。

### 停止失败时 {#when-a-stop-fails}

本节适用于所有止损模式。停止指令到达后，runner 仍会撤掉这个实例的挂单，并按停止策略平仓或保留持仓，只是不再开新仓。合约账户上，停止完成之前只发撤单和只减仓的单。

| 停止指令到达时的情况 | 结果 |
|---|---|
| 停止策略为 `preserve`，挂着入场单 | 撤掉入场单，止损保留。入场单在撤掉前成交时，策略为新开的部分挂止损，挂上后停止才算完成 |
| 停止策略为 `preserve`，持仓没有止损完整覆盖，止损模式会在交易所挂止损 | 等待期间策略反复补挂止损，必要时 runner 撤掉止盈，为止损腾出数量。确认时间内补不上，停止失败，原因 `position_unprotected`，再停一次即可。一直补不上时请到交易所查看原因。小到任何订单都卖不掉的持仓不挂止损，也不等它。止损模式为 `tick` 时不检查 |
| 停止策略为 `flatten`，有持仓 | 撤掉挂单与止损，平仓，确认平掉后停止成功。交易所拒绝平仓时停止失败；止损模式会在交易所挂止损时，策略随即补回止损 |
| 停止策略为 `flatten`，交易所拒绝过这笔持仓的只减仓平仓 | 合约账户上止损不撤，停止失败，原因为 `flatten_not_admitted`，日志行里写着 `superseded_plain_order`。请到交易所手动平仓后再停 |
| 实例从未被放行就收到停止指令 | 只能撤单。`flatten` 改按 `preserve` 停下，止损保留。持仓可能没有完整止损，这时日志里有 `nt_shutdown_preserve_unprotected`，请到交易所核对 |
| runner 所在主机没有配置平台进程登记（`/etc/custos/platform-authority.toml`） | 停止指令到达后撤单也发不出去。持仓没有完整止损时停止不会成功，请先到交易所补止损或平仓 |

表中的停止策略即部署指定的 shutdown policy。请按以下步骤处理：

1. 发送停止指令，查看结果。
2. 失败时，在下面的表里找到原因，按表中的说明处理。
3. runner 会在 10、30、60、120 秒后重试这条指令，没有障碍后就会成功。第五次仍失败，指令会被拒绝，runner 之后每五分钟继续尝试停止节点。交易所上处理妥当后，请再发一次停止指令，让停止被记录为已应用。
4. 不论指令的结果如何，最后都再看一次交易所：持仓是否是你想要的样子，有没有止损覆盖它。

停止失败后，节点仍在运行，但策略不再做任何决策。只有新的指令重新部署这个实例之后，策略才恢复决策。

原因写在日志里。`engine_stop_incomplete` 带有 `reason_code`，表中列出的其他几行出现在它之前：

| 原因或日志 | 含义 | 持仓此刻有没有止损 | 下一步 |
|---|---|---|---|
| `flatten_not_admitted`，伴随 `nt_shutdown_flatten_not_admitted` | runner 现在不能发出这笔平仓单。后一行自己的 `reason_code` 说明原因：`superseded_plain_order` 表示合约账户上这次平仓只能用普通单；`execution_control_unavailable` 表示 runner 读不出或不再持有这个实例的执行控制（例如账户已被新的运行占用，或收到的指令与实例的部署规格不一致）；`awaiting_opening_release` 表示实例还没有放行；`opening_gate_revoked` 与 `opening_gate_unavailable` 表示许可被撤回，或许可状态读不出 | 看 `position_protected`。`true` 表示当时止损覆盖了全部持仓；`false` 表示没有覆盖，而且现在也挂不出止损 | `false` 时立即到交易所平仓，或手工挂止损。`true` 时到交易所平仓，再停一次 |
| `position_unprotected`，伴随 `nt_shutdown_preserve_unprotected` | `preserve` 停止在确认时间内发现持仓没有止损完整覆盖。`unprotected_instrument_count` 是涉及的品种数；`node_ended` 表示等待期间节点是否已经结束 | 这些品种没有完整覆盖。节点仍在运行时，策略会继续补挂缺少的止损 | 到交易所查看止损为什么挂不上，需要时手工挂止损，然后再发一次停止指令。`node_ended` 为 `true` 时看下文 |
| `nt_shutdown_preserve_unprotected`，`can_place_protection` 为 `false`，停止成功 | 实例此刻发不出任何订单，所以停止没有等止损挂上。`reason_code` 说明原因 | 没有完整覆盖 | 到交易所手工补挂缺少的止损 |
| `nt_shutdown_preserve_protection_unchecked`（警告） | 停止保留了没有完整止损的持仓，而这个止损模式不在交易所挂止损（`tick`，或不基于工具包的策略） | 没有 | 到交易所确认这是否是你想要的状态 |
| `flatten_unfinished`，伴随 `nt_shutdown_flatten_cut_short` | 节点在平仓途中结束，已经没有程序能把平仓做完 | 按没有止损处理。止损可能已经为平仓而撤掉 | 立即到交易所平仓，或手工挂止损，然后看下文 |
| `nt_shutdown_flatten_unconfirmed` | 确认时间内没有完成平仓（例如交易所拒绝了平仓），节点仍在运行 | 会在交易所挂止损的止损模式下，策略随即重新挂出已撤掉的止损，并继续补挂缺少的部分 | 立即到交易所处理，之后再次停止实例 |
| `nt_shutdown_preserve_unconfirmed` | 确认时间内有一张可能增加风险的订单没有撤掉：交易所没有回应撤单。`residual_orders` 按原因列出剩余数量 | 已挂出的止损保留。这张入场单一旦成交，新开的部分在策略补挂之前没有止损 | 在交易所撤掉入场单 |
| `nt_shutdown_flatten_left_as_preserve` | 实例从未就绪，或在更新的指令到达前从未被放行，平仓单发不出去。停止按 `preserve` 执行 | 已挂出的止损保留 | 核对持仓，需要时手工平仓 |
| `nt_shutdown_policy_not_carried_out` | 节点还没有完成启动。停止成功，没有平仓也没有撤单 | 不确定。runner 还没有读过账户 | 到交易所核对持仓与挂单 |
| `stop_timeout`、`node_still_reaping` | 节点没有按时结束 | 不确定 | 见[停机卡住时](/operator-guide/troubleshooting#停机卡住时) |

停止进行期间，runner 会拒绝策略的部分订单，拒单原因如下：

| 原因 | 含义 |
|---|---|
| `opening_gate_superseded` | 实例在更新的指令到达前从未被放行，只能撤单 |
| `superseded_plain_order` | 更新的指令到达后，合约账户上只发只减仓的单，而这一张是普通单，或是对普通单的改单 |
| `superseded_risk_increasing` | 这张单可能增加风险；或在现货账户上，算上其他平仓单后它要卖出的数量超过剩余持仓 |
| `order_modification_pending` | 这张单已有一次改单尚未得到交易所答复。请改为撤单，或等答复后再改 |

出现 `flatten_unfinished` 之后，或者出现 `position_unprotected` 而节点在停止得到确认之前就已结束（在等待止损期间，或在再次发出停止之前；中间某一刻止损挂好了也不算，因为入场单仍可能成交），这个实例的每次停止、暂停或归档都会以同样的原因失败。让实例再运行一次即可结束这种状态：启动时会检查持仓，在会于交易所挂止损的止损模式下，实例放行后策略会补上缺少的止损。之后再按上面的步骤停止它。

不要靠重启 runner 解除这种状态。这个状态只保存在内存里，重启后停止就会成功，不论持仓是否已经平掉、有没有止损。所以重启后显示停止已应用，不代表持仓已经平掉。

离线通道的部署不能要求 `flatten`，停止时保留持仓。如果它的状态出现 `position_unprotected`，或者仍然出现 `flatten_unfinished`，runner 会把停止报告为不健康，并每五秒重试一次，不会自行结束；离线通道退出时也以同样的结果结束，退出码表示失败。请在交易所补挂止损或平掉持仓，然后重新运行这个部署，或重启 runner。

## 离线熔断

触发后保护状态锁存，尝试平仓并停止部署；锁存期间拒绝后续 generation。检查故障原因、平仓结果、未完成订单和残余敞口。

锁存位于进程内。重启会清除该内存状态，broker 保留的目标状态可能再次启动策略。重启前应处理原因并设置合适目标状态，不要仅为使 health 通过而重启。

## 恢复持久化状态

保留数据库及其 `-wal`、`-shm` 文件、身份元数据、加密金库、age key 和信任配置。一致备份需要考虑 SQLite 写入，不要将持续变化的数据库当作静态文件复制。

不要通过删除 outbox 或 applied-state 数据库消除报错。按操作者审阅的恢复流程还原，重启后分别核对 daemon 健康、订阅、已应用 generation 和交易所状态。
