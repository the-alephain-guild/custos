---
title: "排错"
sidebar_position: 6
---

先记录所选通道、源码/镜像 revision、CLI 参数和本地 JSON 日志。诊断输出中不得包含凭据材料。

| 症状 | 检查 | 处理 |
|---|---|---|
| Health 通过却没有签名部署 | `deployment_subscription` 与 `--reconcile` | 启用协调，并配置签发方提供的指令信任输入 |
| `Runner startup authority check failed` | `runner.toml`、金库路径、age key、有效期及身份绑定 | 修正路径，或通过支持的生命周期更新身份 |
| 签名命令拒绝独立身份 | `backend_url` 为 `.invalid` | 使用离线通道，或另向 ARX 注册身份 |
| 本地目标状态未送达 | Broker URL、bootstrap、租户及 strategy id | 使 bootstrap、publish 和 start 参数匹配 |
| `stream ... is not owned` | 已有 broker 拓扑 | 使用独立 broker/租户，不覆盖其他应用的 stream |
| 发布前拒绝 spec | 模式、精确 schema 字段、源码摘要 | 执行 `deployment validate`；离线通道不能使用 live |
| 凭据解密/范围失败 | Key id、租户、金库路径、age identity | 执行 `vault verify`；签名范围需匹配部署 |
| `credential scope already has an active ...` | 使用同一范围的活动 testnet 部署 | 先停止并检查已有实例，再复用凭据范围 |
| `already holds this runner's event loop` | 已有 Nautilus node | 停止该 node 或使用独立进程和状态目录 |
| `strategy discovery is already pointed at ...` | 挂载策略目录 | 每个离线进程只使用一个策略目录 |
| `strategy config ... does not set trading.<key>` | spec 中 `strategy_path` 下的 `config.yaml` | 在该文件中设置 `trading.connector`、`trading.pairs` 和 `trading.leverage`；不会使用内置默认值 |
| 签名部署以 `strategy_trading_scope_mismatch` 被隔离 | 拒绝信息中策略一侧与部署一侧的 connector、品种和杠杆 | 按策略 release 声明的交易范围创建部署；runner 不会在部署未授权的品种或杠杆上运行策略 |
| 以 `strategy_trading_scope_undeclared` 或 `signed_strategy_config_overrides_trading` 被隔离 | 策略配置，以及签名的 strategy config | 策略须在配置中声明 `trading`；签名的 strategy config 不得包含 `trading` 段 |
| 以 `leverage_mismatch` 被隔离，或离线部署显示健康、但出现 `nt_leverage_mismatch` 后没有任何东西在运行 | 该行日志里的交易对和两个倍数，以及它前面引擎日志中的拒绝 | 在 Binance 或部署里改正杠杆，再重新部署；见 [Binance 连接器](/engines/binance#the-leverage-is-read-back-before-a-perpetual-starts) |
| live 部署以 `runtime_toolkit_differs_from_build`、`runtime_engine_differs_from_build`、`runtime_toolkit_source_build` 或 `build_toolkit_unreadable` 被隔离 | runner 的本地告警 `runtime_toolkit_refused_before_activation`：其中 `build_*` 与 `runtime_*` 字段给出发布物一侧与 runner 镜像一侧的工具包和引擎（签名的隔离记录只带原因）；runner 运行的是否为官方发布镜像 | 用 runner 镜像的工具包与引擎重新发布策略并晋升；这类拒绝不会重试。详见[升级路径](/release-governance/upgrade-paths#live-runner-upgrades) |
| testnet 或 sandbox 上出现本地告警 `runtime_toolkit_differs` | 告警中的 `mismatches` 与两侧版本；对应的签名[运行日志](/operator-guide/runtime-log-observability)，每次部署一条，runner 重启后的恢复部署会再签一条 | 部署照常运行；上 live 之前，用这个镜像重新发布策略 |
| 出现本地错误 `runtime_toolkit_differs_fact_failed` | 签该部署的 `runtime_toolkit_differs` 日志时有一次失败；`error_type` 只给出失败的错误类型 | 不必马上处理：runner 会在下一次估值或停止时再签。部署停止时若仍未签上，随后会出现 `runtime_toolkit_differs_unsigned_at_stop` |
| 出现本地错误 `runtime_toolkit_differs_unsigned_at_stop` | 它的字段，即这条日志原本要签的内容：带 `mismatches` 的判定摘要，以及部署的 attempt；该实例在停止前后的签名运行日志（在 ARX 里即它的执行事件日志） | 先到签名运行日志里确认这次部署有没有 `runtime_toolkit_differs`：节点停止时仍在进行的签名，可能在这条错误写下之后才完成。确实没有，才说明告警已丢失；这时这行本地日志是它唯一的记录，请随部署证据一起保存。runner 进程没有经过停止就结束时，告警可能丢失，连这行日志也没有 |
| `portfolio_prices_missing:<instrument>` | 缺失标的及其标记/计价资产 | 检查名称、网络和行情可用性，不以零代替 |
| `portfolio_equity_missing:<currency>` | 账户与结算币种 | 检查账户余额和估值所需价格 |
| `asset_conversion_unavailable:<asset>/<currency>` | 该资产的账户余额，以及按结算币种为它定价的现货交易对 | 为该交易对订阅价格，或把余额移出该账户；达到或超过最小下单量的余额是真实库存，不会按零估值 |
| 以 `protective_checkpoint_directory_unsafe` 被隔离 | 日志 `engine_deployment_refused`：它指出状态根目录、其下或其上的哪一级目录是符号链接、属于其他用户，或可以被其他用户写入 | 改正那一级目录，然后发送新的指令。这项检查适用于 testnet 与 live 上所有基于工具包的策略，见[权限要求](/operator-guide/strategy-priced-stops#permissions) |
| 策略日志出现 `Slot stops quarantined`，或重启后策略不做决策 | 该行里的原因，以及交易所上的持仓与挂单 | 见[品种被隔离](/operator-guide/strategy-priced-stops#a-quarantined-instrument) |
| 策略日志出现 `The slot checkpoint could not be written` | 状态根目录所在磁盘的剩余空间与状态 | 修复磁盘后策略会自行恢复，见[文件写不进](/operator-guide/strategy-priced-stops#the-file-cannot-be-written) |
| `engine_stop_incomplete` 的原因是 `flatten_not_admitted`、`flatten_unfinished` 或 `position_unprotected` | 立即查看交易所上的持仓与止损 | 见[停止失败时](/operator-guide/emergency-playbook#when-a-stop-fails) |
| 状态中出现 `dust` | 该持有、其数量及它低于的最小值 | 无需处理：任何订单都卖不出它，因此视为已平；详见[尘埃](/operator-guide/offline-testnet#状态与停止报告中的尘埃) |
| 签名估值因 `portfolio_dust_unpriced` 停止 | 同名运行日志中列出的无价尘埃 | 为该交易对订阅价格；尘埃有价后签名估值恢复 |
| `stop_summary.residual_orders` 不为空 | 按原因计数的每张交易所订单 | 详见[撤单被拒](/operator-guide/offline-testnet#交易所拒绝撤单时)；结束监督前在交易所处理这些订单 |
| `offline_exposure_stop_failed` 反复出现 | `attempt`、重试间隔及停止自身的错误 | 守卫按 15、30、60、120 秒、之后每 300 秒重试；检查停止未能撤下的内容 |
| 新增敞口的订单被拒，日志为 `runner risk latch is active` | 该行中的原因：`per-order_fill_cap_exceeded`、`aggregate_fill_cap_exceeded` 或 `runner_policy_conflict` | 成交超过限额的，持仓回到限额以内后自动解除，见[成交超过限额时](/trust-model/safety-survives-disconnect#fill-over-a-cap)。策略冲突的，下一个策略 revision 到达后解除 |
| 在 0.8.0 或更早版本上成交超过限额后，订单被拒，日志为 `runner fallback breaker is frozen` | `arx-runner breaker status` 显示 `runner_order_fill_accounting_failed`，同名日志行的错误类型为 `RunnerPostTradeRiskBreach` | 升级会解除限额造成的停止，但不会解除这个冻结：核对持仓后，对该部署执行 `arx-runner breaker clear` |
| 熔断后拒绝离线 generation | 熔断锁存与近期风险控制日志 | 核对持仓/订单，处理原因后再主动重启 |
| SoDEX testnet 无法提供账户字段 | 离线 spec 契约 | 使用支持的 sandbox 路径，详见[SoDEX](/engines/sodex) |

## 签名指令失败

检查签名/key id、subject 身份、精确摘要、generation、产物绑定、能力和凭据范围。无效输入终止处理，可恢复的本地依赖失败会重试。应在 ARX 修正目标状态，不向签名订阅注入未签名输入。

## live API key 权限检查（Binance USDT 永续）

live 的 Binance USDT 永续引擎在三个时点之前，runner 会向 Binance 读取这把 key 开了哪些权限：首次启动、新一代替换正在运行的一代、崩溃后重启。拒绝原因见运行日志事件 `binance_key_restrictions_refused`，本地拒绝原因码为 `venue_credential_rejected:<原因>`。

| 原因 | 含义 | 处理 |
|---|---|---|
| `binance_key_rejected` | Binance 返回 `-2014` 或 `-2015`：key 格式错误或不存在、缺少权限，或请求来自 key 的 IP 白名单之外的地址 | 在 Binance 核对 key，并核对 runner 访问 Binance 的出口地址（见下文） |
| `binance_signature_rejected` | `-1022`：secret 与 key 不匹配 | 重新封装 key 与 secret |
| `binance_key_withdrawals_enabled` 及其他 `binance_key_*_enabled` | 开启了读取与合约交易以外的权限 | 在 Binance 关闭该权限 |
| `binance_key_ip_unrestricted`、`binance_key_futures_disabled`、`binance_key_reading_disabled` | 必须开启的设置没有开 | 开启 IP 白名单、合约交易或读取 |
| `binance_key_field_missing`、`binance_key_field_invalid`、`binance_key_unknown_field` | 返回内容与 runner 的判定不符 | 不要用这把 key 跑 live，并上报运行日志 |
| `binance_rate_limited`、`binance_ip_banned`、`binance_clock_skew`、`binance_unreachable`、`binance_http_error`、`binance_read_deadline_exceeded`、`binance_response_unreadable`、`binance_response_unrecognised` | 读数没能取得 | 会重试：共五次，间隔 10、30、60、120 秒。请检查网络路径、主机时钟与请求权重 |

### Binance 账户核对 {#binance-account-check}

在 testnet 和 live 上，现货和永续都一样，runner 还会核对这把 key 所属的账户与部署中的 `binance_uid` 是否一致（见 [Binance 连接器](/engines/binance#name-the-account)）。核对的时点与上面相同：启动前、替换前、崩溃后重启前。对应的运行日志事件是 `venue_account_identity_refused` 和 `venue_account_identity_unread`，本地拒绝原因码同样是 `venue_credential_rejected:<原因>`。

| 原因 | 含义 | 处理 |
|---|---|---|
| `binance_account_uid_differs` | 这把 key 属于另一个账户 | 换成正确账户的 key 重新封装，或更正部署里的 UID |
| `binance_account_uid_unspecified` | 部署没有写有效的 UID | 重新签发写明 UID 的部署 |
| `binance_account_uid_unread` | Binance 的返回里没有 UID，或没有按时返回 | 会重试。一直如此时，请检查到 Binance 的网络路径，并上报运行日志 |

上表中 key、签名和网络类的原因也可能在这里出现。

runner 重启或引擎崩溃之后重新启动的部署，可能还有持仓。读不到它的账户时，约四分钟后就不再尝试。每条重试日志（`durable_command_recovery_retry_scheduled`，崩溃后是 `engine_restart_credential_reading_retry_scheduled`）都写明最后一次尝试在多久以后，以及在那之后没有程序看着持仓。runner 放弃时会写一条错误日志 `deployment_given_up_positions_unwatched`；不会重试的原因，第一次就写。看到它时，请到交易所处理持仓和挂单。没有写 UID 的部署，在升级后第一次启动时就会遇到，见[升级路径](/release-governance/upgrade-paths#binance-deployments-that-name-no-account)。

## 持仓没有被接管 {#a-position-that-is-not-taken-over}

曾经放行过的 Binance 永续签名部署，重启后只有在账户、runner 的账目和引擎三者一致时，才会接着管理持仓（见[重启之后](/engines/binance#after-a-restart)）。否则永久拒绝，原因是 `live_takeover_refused:<原因>`。持仓和止损还在交易所，没有程序看着，所以先到交易所查看。

| 原因 | 含义 | 处理 |
|---|---|---|
| `position_mismatch` | 账户的持仓数量与账目不同，例如有人手工交易过 | 到交易所处理持仓 |
| `foreign_open_order` | 有一张不是这个部署发出的挂单 | 不需要就撤掉，再处理持仓 |
| `unauthorized_instrument_position` | 账户里有其他品种的持仓 | 一个账户只给一个部署使用 |
| `account_configuration_mismatch` | 持仓模式、保证金模式、杠杆与放行时不同，或账户里有其他资产 | 重新部署前改回来 |
| `backfill_incomplete` | 交易所返回的某张订单的成交不完整 | 手工与交易所逐单核对 |
| `post_start_mismatch` | 运行中的引擎显示的持仓与账户不同 | 处理持仓，并上报运行日志 |
| `venue_snapshot_unavailable` | 读不到账户 | 检查到 Binance 的网络路径和 key |
| `continuity_unproven`、`continuity_timeout` | 开账放行没有接续上，或没有在 60 秒内接续上 | 上报运行日志 |
| `new_generation_unsupported` | 已放行部署的更新代次 | 平仓后部署新的实例 |
| `unsupported_takeover_scope` | 部署交易多个品种，或这个 runner 不能接管持仓 | 手工平仓 |

出现以上任何一种，都要在交易所平掉持仓并撤掉挂单，再部署新的实例。

### 被拒绝之后会怎样 {#what-a-refusal-does}

确认拒绝是终局：这条指令被拒绝；崩溃的引擎被隔离而不再重启；替换无论用的是同一把 key 还是新 key，在签出拒绝之前都会先停掉它要替换的那一代。

凡是报告实例「已停止」的拒绝，都要等引擎确认该实例没有节点在运行之后才签出，包括：被拒的替换；投递次数用尽的停止、暂停或归档指令；与同一代次已收到的指令内容不一致的指令；runner 重启时被拒的指令。如果签出之前的停机失败，就什么都不签：

- 第五次投递之前，停机随下一次投递再试，运行日志报 `replaced_generation_stop_failed`。正在运行的那一代会重新纳入监督。对被拒的替换、停止、暂停、归档，这段监督不会重启崩溃的引擎，因为它读到的已是更新的指令：这段时间里引擎崩溃，节点就停在那里。内容不一致的指令是例外：实例的指令仍是正在运行的那条，所以这段监督会重启崩溃的引擎，停机超时后晚一步结束的节点也会被它重新拉起；下一次尝试会在签出任何事实之前再停一次。
- 从第五次投递起，这条指令被确认并保留下来，runner 在后台每五分钟再试一次停机，每次失败报 `replaced_generation_stop_stuck`。该实例更新的指令会接手这条保留的拒绝。重启时，runner 会在恢复实例之前尝试签发保留的冲突结果。出现 `refusal_pending_conflict_unsigned_after_restart` 时，该实例暂不恢复，后台会继续重试，无须等待再次投递。请核对 `refusal_pending_stop_settled` 或更新指令的接手记录。仅凭收件确认无法判断拒绝结果是否已签发。

启动时若出现 `refusal_pending_stop_unreadable`，说明保留的拒绝记录无法读取。能核实归属时，runner 跳过该实例，继续恢复其他实例。受影响实例的新投递在记录不可读时会重试。如果控制通道只允许一条未确认消息，该重试可能延迟同一通道的其他指令。无法核实归属或整张表不可读时，启动会停止。请保留状态目录，先核实恢复方案，再重启或回退。不要删除记录。

暂停、归档、换代时停旧一代或清理失败的启动时，节点交给后台回收会报告 `node_still_reaping`，单次停机超时会报告 `stop_timeout`。启动清理时宿主抛出其他异常会报告 `cleanup_stop_failed`。指令处理期间，runner 会记录 `engine_stop_incomplete` 并重试，必要时从第五次投递起按上文方式保留。隔离前仍有节点时会报告 `node_still_held`，不签发已停止的结果。崩溃重启时若清理未完成或隔离前仍持有节点，runner 会记录 `engine_supervision_ended_with_node_running`，结束该实例的监督。节点可能仍在运行。

#### 停机卡住时

某个实例出现 `replaced_generation_stop_stuck`、`engine_stop_incomplete`、`engine_supervision_ended_with_node_running`、`nt_stop_reap_timeout` 或 `node_still_reaping`，说明它的节点可能还在交易。

1. 到交易所撤掉该实例的挂单，人工处理持仓。
2. 给该实例发**停止**指令。宿主若已把节点交给后台回收，runner 会先持久记录交接，再确认收件，等节点结束后才签发结果。若宿主在等待时限内没有返回停机结果，runner 会报告 `engine_stop_incomplete`，指令种类为 `stop`，原因为 `stop_timeout`。同一进程重试相同的签名指令时，继续等待原来的 Nautilus 停机任务，或取得它在两次投递之间返回的结果。重试耗尽后，只要停机或后台回收还在进行，就不能签发已停止的拒绝结果。超时本身不能证明节点已经停止，也不能证明取得了终止估值。不要靠归档或发送新代次解除等待。原停机仍卡住时，继续做第 3 步。
3. 节点仍不结束，就在主机上重启 runner：节点随进程结束。

每次有超时限制的停机默认等待 180 秒。同一次投递可能先停旧一代，再为多次启动失败分别清理节点。第五次投递还可能在记录拒绝前再尝试一次停机。发给这台 runner 的其他指令在此期间可能需要等待。

例如，前四次投递各超时一次，第五次超时两次。六次停机超时，加上默认的 10 秒、30 秒、60 秒和 120 秒重试间隔，合计 1,300 秒，约 22 分钟。这个例子没有计算其他处理时间和额外尝试，实际等待可能更久。拒绝记录转入后台后，每次重试前默认等待五分钟，等待期间会释放实例锁。

看到 `node_still_held` 时，请核对实例和代次。即使首次启动，日志也可能显示 `replacement`。此时该实例仍持有节点，runner 没有签发已停止的结果。

`runner_command_deferred_while_node_runs` 表示：某个实例的节点正在运行，而发给它的指令在等待能绑定它的 runner 能力。在 runner 带着该能力重启之前，正在运行的节点继续运行，崩溃了也不会被重启。

`replacement_node_unsupervised` 表示：替换在停掉被替换的那一代之后启动了自己的节点，随后失败，而这个节点没能停掉，它正在无人监督地运行。同一指令的下一次重试会先停它；重试也停不掉时，才按上面「停机卡住时」处理。

### 出口地址漂移时

`-2015` 也包括「请求来自 key 的 IP 白名单之外的地址」，所以主机出口地址或交易所代理的出口地址一旦变化，下一次启动或重启就会被终局拒绝。此时已有的持仓：若引擎被停止，按部署的停止策略处理；若引擎本就没在运行，持仓会留在交易所。恢复步骤：

1. 确认 runner 访问 Binance 的出口地址：设置了 `CUSTOS_VENUE_PROXY_URL` 时是交易所代理的出口，否则是主机的出口。
2. 在 Binance 核对持仓与挂单；若没有引擎在管理，请人工处理。
3. 修正 IP 白名单或网络路径，使两者重新指向同一个地址。
4. 在 ARX 发出新的签名指令；被拒绝或被隔离的那一代不会自行重新启动。

## runner 停发新单时 {#when-the-runner-holds-new-orders}

订单拒绝原因是 `custos_runner_new_exposure_held`，日志里有 `nt_order_needs_attention`，心跳报告 `degraded`。这表示 runner 无法确认某张仍可能成交的订单处于什么状态，所以不放行任何会增加敞口的订单。平仓、止损和撤单照常发出。错误日志写明是哪张订单以及原因：

| 原因 | 发生了什么 | 怎么处理 |
|---|---|---|
| `cancel_refused` | 每次撤单都被交易所拒绝 | 到交易所撤掉这张订单 |
| `unanswered` | 订单发出 30 秒，交易所没有答复 | 检查连接，到交易所查这张订单 |
| `unconfirmed` | 引擎不再等待答复，向交易所也查不到这张订单的结果 | 到交易所查这张订单，再重启 runner |
| `still_at_venue` | 引擎把订单记为被拒或已撤，但它仍在交易所 | 到交易所撤掉这张订单 |
| `fill_not_booked` | 交易所成交的数量多于引擎记录的数量 | 到交易所核对持仓和止损，再重启 runner，让它重新读取持仓 |
| `unowned_at_start` | 策略启动时，有一张它不跟踪的入场单挂着（[哪些单不跟踪](#entry-orders-found-at-a-start)）。只有这个交易对的入场要等 | 到交易所撤掉日志写明的那张订单，或者等它成交 |
| `unfollowed_fill` | 一张策略不跟踪的订单成交了，加进了它的持仓。策略已经保护了变大的持仓，不停发任何订单 | 到交易所核对持仓大小是不是你要的 |

runner 确认订单已经结束后，会自行恢复放行。要多久、要不要人处理，看交易所：

- **Binance。** runner 会去查这张订单的结果。如果 Binance 从来没有收到它，发出后约 36 秒恢复放行。如果订单还挂着、成交了而引擎不知道，或者连不上 Binance，就需要人来看：`unconfirmed` 和 `fill_not_booked` 可能需要重启，因为引擎不会重新打开已经结束的订单。
- **其他交易所。** 没有办法查询。出现 `unconfirmed` 之后，新单会一直停发到 runner 重启。

撤单被拒和这里的其他原因一样，只写进日志，并让心跳变成 `degraded`。runner 不会给任何人发消息，请用你自己的告警盯住心跳或日志。

引擎假定一张订单被拒时，这张订单占用的 runner 总限额会退回来，而它其实仍可能成交。停发只管发出这张订单的部署，不管同一个 runner 上的其他部署。最坏的情况是，一个 runner 上的 N 个部署各自把总限额用满一次，合计是限额的 N 倍。

### 启动时发现的入场单 {#entry-orders-found-at-a-start}

启动时，策略只跟踪能证明是自己发出的入场单。它发出的订单，编号里带有一个由部署算出来的记号，重启后记号不变。

| 挂着的订单 | 策略怎么做 |
|---|---|
| 自己的 | 跟踪它：一成交就有保护，下一次入场前先撤掉它。有不止一张时跟踪最新的一张，其余按下一行处理 |
| 由这个工具包发出，但没有本部署的记号：可能来自还没有记号的旧版本、以前的部署，或同一账户上的另一个部署 | 不跟踪、不撤销；这张订单结束之前，这个交易对不再入场 |
| 其他订单，例如你手工挂的 | 不动它，照常入场 |

第二行之所以要等，是因为交易所账户在一个交易对上只有一个持仓：旧订单和新订单都成交，持仓就会变成两倍。编号看不出发出它的部署是否还在运行。要结束等待，撤掉日志写明的那张订单，或者等它成交，不需要重启。在 Binance 上，runner 会先查清它成交了多少。

不管是谁发出的订单，只要成交后加进了持仓，策略都会马上按自己的 `sl_tp_mode` 保护整个持仓（`tick` 模式没有止损），并报告 `unfollowed_fill`。

- **一个账户的一个交易对上，只运行一个部署。** 两个部署会共用一个持仓，而且其中一个每次启动，都要等另一个挂着的入场单结束。
- **从没有记号的版本升级之前，** 先到交易所撤掉挂着的入场单，否则第一次启动会停在那里等。同一账户的部署要一起升级：没有升级的那个，会让其他部署每次启动都要等。

## 钱包余额对不上时 {#when-the-wallet-balance-is-not-explained}

只适用于 `binance_perpetual`。签名运行日志里会有组件 `custos.cash_ledger` 的记录：

| 消息 | 发生了什么 | 怎么处理 |
|---|---|---|
| `wallet_balance_unexplained` | 钱包余额和账户收支记录对不上已有五分钟。记录写明币种、差额和从什么时候开始 | 到 Binance 对照余额和资金流水，找出只在一边出现的那笔变动 |
| `wallet_balance_explained` | 余额又对上了 | 不用处理 |
| `wallet_income_unexplained` | 账户里有一条 runner 无法报告的收支记录 | 看下面的原因 |

| 原因 | 含义 |
|---|---|
| `income_kind_not_carried` | 奖励或返佣。账本目前没有放它的位置 |
| `income_kind_unknown` | runner 不认识的记录类型 |
| `income_symbol_not_deployed` | 记录的交易对不属于这个部署：账户里还有别的程序或人在交易 |
| `income_currency_not_settled` | 记录的币种不是结算币种 |
| `transfer_unmatched` | 一笔划转只在收支记录或划转历史的一边出现 |
| `transfer_pending` | Binance 还没有办完的划转 |
| `income_posted_late` | 记录在它所属的账期报告之后才入账，所以没有账期报告它 |
| `transfer_unexplained` | 划转的两边对不上，或者钱来自或去往账本没有位置的账户或钱包 |

runner 在账期将要结束时查找划转的另一边。记录可能只是晚到时，满五分钟才报告。

无论哪种情况，交易都照常进行。差额或记录所在的账期，会按资金流水不完整报告。

收支记录的问题通常只写一次。余额对不上也只写一次，重启后如果还对不上，会再写一次。runner 不会给任何人发消息，请用你自己的告警盯住日志。

## 金库检查

```bash
uv run arx-runner vault verify --key-id "$KEY_ID" --tenant-id "$TENANT_ID"
```

自定义路径时添加 `--vault-dir`。该命令使用与 runner 相同的显式 sops JSON 解密路径。手工 sops 解密成功不能证明租户与范围检查通过。

## 保留证据

记录实例/spec id、generation、revision、时间、类型化错误原因及非秘密健康字段。恢复前保留 SQLite 状态及其 WAL/SHM 文件。离线状态通道尽力发布，发布失败时检查本地日志。详见[应急恢复](/operator-guide/emergency-playbook)。
