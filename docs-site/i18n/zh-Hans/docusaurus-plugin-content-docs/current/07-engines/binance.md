---
title: "Binance 连接器"
sidebar_position: 6
---

`binance` 用于现货，`binance_perpetual` 用于 U 本位永续合约。sandbox 使用公开行情和本地撮合。testnet 在 [Binance 模拟交易](/operator-guide/offline-testnet#binance-demo-trading)上交易。live 须完成[生产准备](/operator-guide/production-preparation)中的签名批准。

## 写明交易账户 {#name-the-account}

签名的 testnet 或 live 部署要写明它用哪个账户交易：在 `nautilus_config.venue.binance_uid` 里填该账户的 UID，写成十进制字符串。用子账户时填子账户自己的 UID，不要填主账户的。

```json
{ "venue": { "binance_uid": "123456789" } }
```

只能是数字，不能以 0 开头，最大 `9007199254740991`。sandbox 不使用这个字段，离线运行方式不检查它。

引擎启动前，runner 会向 Binance 查询这把 key 属于哪个账户，再和部署里写的比对。查询用的是同一把 key，testnet 和 live 都查。账户不一致时，这次启动被拒绝，不再重试。读不到账户时也不启动，但会重试。各种原因见[故障排查](/operator-guide/troubleshooting#binance-account-check)。

同一个账户的现货和永续是同一个 UID，按一个账户算。不要让两个部署同时使用同一个 UID。

## 永续首次启动对账户的要求

新部署可以开仓之前，runner 会读取整个 U 本位合约账户，由控制平面根据这次读数决定是否放行。账户必须：

- 使用单向持仓模式和单币种保证金模式
- 只持有 USDT；有任何其他资产都会让部署一直等待，用来抵手续费的 BNB 也算
- 没有持仓，也没有挂单，包括条件单

runner 先读一次余额、持仓、模式和挂单，再读交易所时间，然后把前面这些再读一次。两次不一致，说明账户正在变化，这次读数不能证明什么，会重新读。主机时钟与交易所相差超过一秒时会停止读取，所以主机要保持时间同步。

重启之后，runner 会再读一次账户，并接着管理已有的持仓，见[下文](#after-a-restart)。

账户权益大约每 20 秒读一次。这些读取会占用主机地址在 Binance 的请求限额，不要在同一地址上再运行其他读取量大的程序。

Binance 现货还没有这种读数，所以现货部署目前无法证明开账状态。

## 永续启动前读回杠杆 {#the-leverage-is-read-back-before-a-perpetual-starts}

引擎连接时会请 Binance 按部署设置杠杆。Binance 可能拒绝，引擎这时会照账户原来的杠杆继续。所以在策略启动之前，runner 会把每个交易对的实际杠杆读回来核对。testnet 和 live 都查，签名和离线两种运行方式都查。读完之前不会发出任何订单。

| Binance 的回答 | 结果 |
|---|---|
| 与部署一致 | 策略启动 |
| 连续两次都不一致 | 启动以 `leverage_mismatch` 结束，写明交易对、两个倍数和读取时间。签名部署会被隔离，不再重试 |
| 没有可用的回答 | 启动以 `leverage_unread` 结束。签名部署在重启次数上限内重试 |

这样结束的启动里，策略没有运行过：runner 不发单、不撤单、不平仓。之前留下的持仓会保持原样，挂在 Binance 的止损也还在，但在下一次启动成功之前没有程序管理它。

出现 `leverage_mismatch` 后，在 Binance 把该交易对的杠杆改好，或改正部署里的杠杆，再重新部署。Binance 拒绝的原因之一是倍数超过该交易对或该账户的上限；错误码在引擎自己的日志里。

杠杆只在每次启动时读，运行期间不读。运行期间不要在 Binance 上修改。
## 重启之后 {#after-a-restart}

适用于曾经放行过的 testnet 或 live 永续签名部署，包括 runner 重启后和引擎崩溃后。在此期间，持仓和止损都留在交易所。

1. **引擎启动之前**，runner 把账户与自己的账目逐项比对：持仓、挂单、持仓模式与保证金模式、杠杆。期间发生的、属于该部署自己订单的成交会补记并签名。有任何其他差异，就永久拒绝。
2. **引擎运行之后**，再把它的持仓与账户、账目比对，最多三次。三者一致之前，runner 不发出任何指令，撤单也不发。
3. **之后部署恢复交易，但只能减仓。** 平仓单、止损和撤单照常发出，会加仓的订单一律拒绝。再次重启后仍然如此。
4. **由人来解除**：先到交易所看过持仓和止损，再执行 `control release-reduce-only`，见[命令说明](/reference/cli#controlling-a-running-deployment)。

拒绝的原因和处理办法见[故障排查](/operator-guide/troubleshooting#a-position-that-is-not-taken-over)。被拒绝之后，持仓和止损保持原样，没有程序看着它们。

曾经放行过的部署，新的代次也会被拒绝。要更换策略、参数或工具包，请先平仓，再部署新的实例。

## 尚未验证

读取 UID、账户和杠杆的方式依据 Binance 的公开文档编写，只用模拟的返回内容测试过，还没有在真实的 Binance 账户上核对过，模拟交易和生产环境都没有。重启之后接着管理持仓也是如此。
