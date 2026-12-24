---
title: "策略自定价格的止损"
sidebar_position: 4
---

把 `risk.trade.sl_tp_mode` 设为 `strategy` 后，止损价由你的策略计算，工具包负责把止损单挂到交易所。止损规则由你自己决定时用这个模式；如果配置里的固定、ATR 或追踪止损已经够用，请用其他模式。

这个模式只挂止损。它没有止盈，没有追踪止损，不会移动到保本，也不按逐笔行情出场。止盈由你的策略自己发出场信号。

**目前在 testnet 上可以移动止损，在 live 上还不能。** 只有工具包确知移动是安全的地方，才能移动已经挂出的止损。现在满足这一条的是单向持仓的 `binance_perpetual`，在回测与 testnet 上。testnet 这一项是在 Binance U 本位合约的 demo 交易所上实测得出的，它与 testnet 接受同一把 API key，看到的账户也相同。在 live 和 sandbox 上，移动止损的请求会被拒绝，止损留在最初挂出的价位，因为还没有在正式交易所上实测过。请在代码里检查 `protect()` 的返回值。如果回测或 testnet 运行里移动过止损，不要指望实盘结果与它一致。

**在 testnet 与 live 上，这个模式只在实测过「止损挂着时平仓」的地方运行。** runner 停止你的策略时，会在止损仍挂在交易所的情况下用只减仓单平仓，所以交易所必须受理这样的平仓。目前实测过的是单向持仓的 `binance_perpetual` testnet。其他地方（包括 live）`declare_run_environment` 会抛出 `VenueCapabilityNotRegistered`，runner 在策略启动之前就拒绝部署。回测与 sandbox 不受影响。

## 配置 {#configure}

```yaml
trading:
  connector: binance_perpetual
risk:
  trade:
    sl_tp_mode: strategy
    max_loss_pct: 0.05
```

| 配置项 | 在这个模式下的作用 |
|---|---|
| `trading.connector` | 必须是能挂止损单的永续连接器。现货连接器、`sodex_perpetual` 与 `papertrade` 会被拒绝 |
| `risk.trade.max_loss_pct` | 止损离入场均价最远能有多远，是一个大于 0、不超过 1 的比例 |
| `risk.trade.stop_loss.trailing.enabled` 与 `risk.trade.stop_loss.break_even.enabled` | 必须是 `false`，这也是默认值。设为 `true` 会被拒绝 |
| `risk.tick_monitoring.enabled` | 在这个模式下不起作用，保留默认值即可 |
| `risk.trade.take_profit` | 不使用 |
| `position.size_type: fixed_risk` | 仍按 `risk.trade.stop_loss` 计算入场数量，不按你给的止损价计算 |

持仓期间，反方向的入场会被拒绝。请先平仓，再开反方向的仓。

## 给出止损价 {#give-the-stops-a-price}

入场单成交后，工具包向你的策略要第一个止损价。之后用 `protect()` 移动止损。

```python
class MyStrategy(NautilusTradingStrategy):
    def protective_stop_price(self, ctx, slot, average_entry):
        # Called when the first entry of a slot fills. None uses the max_loss_pct limit.
        if slot == "position":
            return self.main_stop
        return self.add_on_stop

    def on_post_bar(self, ctx, bar):
        if not self.cache.positions_open(instrument_id=ctx.instrument_id):
            return
        decision = self.protect(ctx, self.main_stop)
        if decision.action.value == "refused":
            self.log.warning(f"stop not moved: {decision.reason}")
```

`protect()` 返回它做了什么：

| `action` | 含义 |
|---|---|
| `place` | 原来没有止损，已经挂出一张 |
| `replace` | 已经发出新止损，交易所受理后由它接替 |
| `queued` | 另一次移动还没有完成。等待中的请求只保留最新的一个，前一次完成后执行 |
| `unchanged` | 止损已经在这个价位 |
| `refused` | 什么都没有改变，原因在 `reason` 里 |

## 整仓止损与分块止损 {#position-stop-and-part-stops}

每笔持仓都有一张名为 `position` 的止损，覆盖整个持仓。持仓增加时，增加的数量按同一价位再挂一张。

你可以为持仓的一部分另挂更紧的止损。做法是在入场信号的 metadata 里给这一部分起名，例如 `metadata={"protective_slot": "addon"}`。名字是 1 到 8 个小写字母或数字。这个分块只覆盖用这个名字入场并成交的数量，并且有自己的价格：`self.protect(ctx, price, slot="addon")`。

分块受到两层保护。如果它自己的止损不在了，整仓止损仍会在较松的价位覆盖它。所有止损都只减仓。

策略平掉一部分持仓时，数量先从整仓止损的份额里扣。只有各分块加起来超过剩余持仓时，分块才会变小。已经挂出的止损不会随之改小。它是只减仓的订单，但并非每个交易所都证实过这样的止损只会平掉剩余的数量；当它大于持仓时，策略会写一条告警。

## 价格规则 {#price-rules}

- **有一条外边界。** 多头的止损不会低于入场均价乘以 `1 - max_loss_pct`，空头的止损不会高于入场均价乘以 `1 + max_loss_pct`。你给的价格超出这条边界时，止损挂在边界上，返回值的 `held_to_bound` 为真。每个分块按它自己的入场均价计算边界。
- **随时可以收紧，不能随意放宽。** 要放宽止损，必须传入 `loosen_reason`。原因会写进日志，外边界仍然有效。
- **加仓可能移动外边界。** 如果新的边界比已经挂出的止损更紧，增加的数量按边界价挂出。
- **市价已经越过的价格会立即离场。** 这样的止损挂不住，它要覆盖的数量会马上按市价平掉。工具包拿最近一笔成交价或最近一根 K 线的收盘价来比较，所以给出的价格要留出余地。

交易所拒绝某张止损时，工具包会在之后的 K 线上重试，两次之间至少间隔 30 秒。连续被拒三次后，策略不再做任何决策，直到有人处理。

## 重启之后 {#after-a-restart}

在 testnet 与 live 上，runner 为每个部署实例保存一个小文件，记录持仓与止损。策略重新启动时，工具包把它与交易所报告的情况比较：

- **全部一致**：策略接着原来的止损、价格与均价继续运行。
- **持仓已经不在**：如果 runner 能确定真的读到了交易所的状态，就撤掉剩下的止损，这个品种恢复正常。目前只有 `binance_perpetual` 满足这一条。
- **有任何不同**：这个品种被**隔离**。它的止损保留，没有止损的那部分会补上一张；在持仓平掉之前，策略对所有品种都不做决策，不只是这一个品种。

离线 testnet 通道没有这个文件，启动时发现的持仓或止损都会被隔离。

出现不同不一定是出了故障。如果分块止损在 runner 停机期间成交，工具包看不出这张单为什么不见了，也会隔离。这时要由运维人员平掉持仓，见[策略自定止损的运维](/operator-guide/strategy-priced-stops)。

对你的代码有两点影响：

- `on_strategy_start` 里对交易所的请求会被拒绝，因为比较在它之后才做。请从第一根 K 线开始下单。
- 所有止损都用 `protect()` 和命名的分块来挂。你自己用 `submit_order` 挂的只减仓单，工具包并不认识，它会让隔离一直保持，直到有人到交易所撤掉它。

我们还没有在真实的 Binance 账户上验证过：条件单的订单号在重启后是否保持不变。如果会变，重启后持仓会被隔离。

## 可以覆盖的方法 {#methods-you-may-override}

把你的逻辑写在 `on_strategy_start`、`on_strategy_stop` 和上面的钩子里。如果要覆盖下列方法，必须同时调用基类的方法：

| 方法 | 不调用基类会怎样 |
|---|---|
| `on_dispose` | 实例目录的锁不会释放，重启 runner 之前这个实例无法再次启动 |
| `on_start`、`on_stop` | 重启后不核对止损，或停机时不保留止损 |
| `prepare_shutdown`、`shutdown_incomplete` | 策略不知道 runner 正在停止它，也不知道平仓已经放弃 |
| `on_order_*`、`on_position_*` | 工具包跟不上自己的止损 |
| `submit_order`、`submit_order_list`、`modify_order`、`modify_orders`、所有 `cancel_*` | 隔离期间与启动期间的检查被跳过。请返回基类方法的返回值：`False` 表示什么都没有发出 |

`on_reset` 不需要调用基类。

同一个事件里先改动了止损、随后抛出异常，这个品种会被隔离。请先完成计算，再调用 `protect()`。

## 回测 {#backtests}

策略自己看不出是在回测。启动回测的一方必须在启动前声明，并说明模拟交易所是否强制执行只减仓：

```python
strategy.declare_run_environment("backtest", use_reduce_only=True)
```

模拟交易所也要用同一个值。没有这次声明，回测里的止损一次都不会移动，得到的是止损始终停在最初价位的结果。

| | 回测 | Sandbox | Testnet | Live |
|---|---|---|---|---|
| 这个模式能否运行 | 可以 | 可以 | `binance_perpetual`、单向持仓 | 暂不可以 |
| 移动已挂出的止损 | `binance_perpetual`、单向持仓、强制只减仓时可以 | 拒绝 | `binance_perpetual`、单向持仓、保存止损文件时可以 | 拒绝 |
| 跨重启的止损文件 | 没有 | 没有 | 签名通道上，runner 配置了状态根目录时保存 | 签名通道上，runner 配置了状态根目录时保存 |
| 由谁声明运行环境 | 你或你的回测工具 | runner | runner | runner |

模拟交易所会在成交后调整其他只减仓单的数量，所以回测里分块的止损可能平掉比分块更多的数量。出现这种情况时，策略会写一条告警。
