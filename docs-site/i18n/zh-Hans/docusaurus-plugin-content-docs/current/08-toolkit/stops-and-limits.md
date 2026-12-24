---
title: "止损、止盈和风险限额"
sidebar_position: 3
---

基于工具包 `NautilusTradingStrategy` 的策略，会自己怎样处理止损、止盈和风险限额。除非某一节另有说明，回测里也一样。

## 风险限额

`risk.global` 有三个限额。碰到任何一个，就不再开新仓。已有的持仓照常管理：止损、止盈和出场信号照常执行。

| 限额 | 默认值 | 什么时候解除 |
|---|---|---|
| `max_drawdown` | 比最高权益低 10% | 有人重置最高点 |
| `max_daily_loss` | 5% | 下一个 `reset_time` |
| `consecutive_loss_pause` | 连亏 3 次 | 过了 `pause_duration` |

**回撤限额触发后不会自动解除。** 权益涨回来、换了一天、重启，都不解除。每根 K 线都会判断，没有信号时也一样。`strategy.drawdown_stop` 给出从什么时候起、为什么、当时的权益；没有停手时是 `None`。回测触发之后同样不再进场；回测结束后读 `drawdown_stop`，就知道有没有触发过。

**重启后还在的。** 在 testnet 和 live 上，最高权益、当日盈亏、连亏次数、暂停和回撤停手，都存在部署自己目录里的 `risk-state.json`。文件损坏或写不进去时，不开新仓。回测，以及 runner 没有指定目录的运行，什么都不存；`strategy.risk_state_kept` 说明是哪一种。

**解除回撤停手**由人决定。`reset_drawdown_peak(operator=..., reason=...)` 把当前权益当作新的最高点，也就是再给一整份 `max_drawdown`。工具包自己从不调用它。

`capital_mode: fixed_capital` 的回撤从 `initial_capital` 算起，不看最高点。这种停手不能重置：`reset_drawdown_peak` 会以 `fixed_capital_unsupported` 拒绝。
