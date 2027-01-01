---
title: "生产准备"
sidebar_position: 9
---

live 使用 ARX 签名部署，离线输入不能授权实盘。每个交易所、每种产品分别完成验收，现货结果不能代替永续结果。

## 准备主机

使用支持 `amd64` 或 `arm64` 运行镜像的 Linux 主机，记录 Ubuntu 版本、架构、运维责任人和恢复访问方式。同步系统时间，配置交易所及 TLS 控制面所需的网络访问，为加密金库、事实发件箱和执行状态提供持久存储。信任材料以只读方式挂载，并核实容器用户对受保护文件的访问权限。

live runner 访问控制面、下载策略产物都只能直连；只要设置了 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 或 `NO_PROXY`，就拒绝启动。请为主机提供到控制面的直连出口；若 Binance 必须经代理访问，请在 `CUSTOS_VENUE_PROXY_URL` 中指定该代理，并把代理的出口地址填进 API key 的 IP 白名单。见[交易所代理](/reference/configuration#venue-proxy)。

安装本次验收选定的精确镜像并验证发布签名。完成 runner 注册，在本地配置交易所密钥，核实交易所侧已禁用提现。先验证测试网部署、成交、撤单、重连、进程重启和账户核对，再申请实盘批准。

## 运行时身份 {#runtime-identity}

runner 发布的每个能力版本都声明它实际运行的环境：镜像摘要、该镜像记录的源码版本，以及镜像内安装的引擎及其版本。`publish-capability` 按发布进程自身的观测写入这些内容，不要自己写进清单；清单里已有且与观测不一致的运行时声明会被拒绝。

容器看不到自身的镜像摘要，所以要通过 runner 的环境变量 `CUSTOS_RUNTIME_IMAGE_DIGEST` 传入：发布版本的多平台索引摘要，即 `sha256:` 加 64 位小写十六进制，`amd64` 与 `arm64` 上取值相同。`publish-capability` 和 `start` 都要设置。空值或格式不符会被拒绝；镜像记录的源码版本不是提交号时（例如本地构建）同样会被拒绝。只有从源码仓库运行时才省略该变量。

不设置该变量时，runner 声明的是开发运行时，没有镜像摘要，也没有源码版本。开发运行时可以跑 sandbox，但 ARX 永远不会把它上面的测试网运行算作实盘晋升的依据。测试网验收请在准备上线的发布镜像上进行。

签名通道只在能力回执声明的运行时与当前运行的一致时才会启动。更换镜像或引擎之后，要在新的运行环境里重新发布能力，再重启 runner；在此之前它会拒绝启动。实盘还要求能力声明被批准的镜像与源码版本，否则实盘保持关闭。

## 运行环境批准 {#runtime-approval}

### 等待签名开账放行 {#opening-release}

进程启动后，runner 可以先读取账户、进行对账，此时仍可能无法下单。在币安永续（`binance_perpetual`）签名部署中，runner 会核对获批账户、资金和账户当前状态。接受该部署的签名放行前，还会再核对一次账户。钱包为空、分配金额为零或账户不符时，系统不会放行。runner 会自动回报结果，操作员无需传递文件。

- 如果部署仍在等待，请检查账户、最新对账结果和节点连接。重启进程或修改策略设置无法取得放行权限。实盘启动需要持久化状态和开账检查。
- 放行确认前，系统会阻止新单和改单，也会阻止标为只减仓的平仓单。撤单仍须具备当前部署的控制权。停止或暂停后，原运行代次不能再发送操作。更换主机前请在交易所核实挂单、持仓和保护单。
- 请保留状态目录和执行记录。重启后要先核对现有持仓。如果节点显示只减仓，须按授权流程恢复后才能增加仓位。

以上适用于币安永续的签名部署。请核对当前版本支持的交易所、账户模式和止损策略。测试网验证通过不会自动授权实盘交易。

### 运行环境验证材料 {#runtime-verification-inputs}

部署管理员负责为 runner 配置以下七项输入。前五项也可以通过 `start` 参数指定，参数优先于环境变量。

| 环境变量 | 参数 | 用途 |
|---|---|---|
| `CUSTOS_RUNTIME_PROMOTION_RECEIPT` | `--runtime-promotion-receipt` | 选定运行版本的签名批准文件，内含两份验收 |
| `CUSTOS_RUNTIME_PROMOTION_BUNDLE` | `--runtime-promotion-bundle` | 该文件的签名及验证材料 |
| `CUSTOS_RUNTIME_SIGSTORE_TRUSTED_ROOT` | `--runtime-sigstore-trusted-root` | 运维方配置的可信验证根 |
| `CUSTOS_RUNTIME_ADMISSION_IMAGE_DIGEST` | `--runtime-image-digest` | 部署配置选定的精确镜像摘要 |
| `CUSTOS_RUNTIME_ADMISSION_SOURCE_REVISION` | `--runtime-source-revision` | 镜像记录的源码版本 |
| `CUSTOS_RUNTIME_REVOCATION_LIST` | 无 | 最新的签名撤销清单 |
| `CUSTOS_RUNTIME_REVOCATION_BUNDLE` | 无 | 该清单的签名及验证材料 |

`CUSTOS_RUNTIME_IMAGE_DIGEST` 说明 runner 自己是哪个镜像，不会代替被批准的摘要。

runner 还需要 `--production-state-root`：它把接受过的撤销清单的最大序号记在其中的 `runtime-admission/revocation-sequence.json`，并拒绝更旧的清单。

使用发布方提供的验证根，不能让待验证文件自行指定信任来源。文件以只读方式挂载，并让容器用户可读。读取方式决定了两条要求：

- 每一项都是普通文件，符号链接会被拒绝。
- runner 运行期间会重新读取撤销清单。要挂载清单所在的**目录**，不要只挂载单个文件；替换时把新文件改名放进目录，先放验证材料，再放清单。单独挂载的文件会一直显示旧内容。

#### 启动时的结论

`start` 在读取任何密钥之前，向标准错误写一行：`custos-runtime-admission-v1` 加一个 JSON 对象，含 `outcome`（`accepted`、`refused` 或 `absent`）、`reason_code` 和到期时间。已发布的能力声明了另一个镜像，或承诺的内容与批准的不同时，会再写一行，其中 `"stage":"binding"`。

只要结论不是 `accepted`，就只关闭实盘：runner 照常启动，sandbox 与测试网照常运行，实盘命令被拒绝。没有给出输入、缺少文件、文件被修改、签名方不符或镜像不同，都是如此。只服务实盘的 runner 此时会报告未就绪。

启动时没有通过的批准，要重启 runner 才会重新判定。

#### 运行期间

| 情形 | 批准或清单已过期，或清单读不到 | 清单点名了这个运行版本 |
|---|---|---|
| 正在运行的实盘部署 | 继续运行 | 继续运行，并报告 `runtime_admission_revoked`：请自行停止它 |
| 部署崩溃，runner 重启它 | 照常重启 | 不再启动，进入隔离 |
| runner 自身重启之后 | 拒绝 | 拒绝 |
| 新部署或新一代部署 | 拒绝 | 拒绝 |

第一行有一个例外：正在运行的部署收到新一代命令而被拒绝时，会先按它的停机策略停止正在运行的一代，之后不再启动。停机策略为 `preserve` 时，持仓留在交易所，没有人看管。所以批准或清单无效时，不要下发新一代。

这样被拒绝的部署会进入隔离，原因是 `live_admission_refused:<code>`。它不会再被重试，文件补好之后也不会：需要重新部署。只要有清单点名了这个运行版本，撤销就一直有效，清单过期之后也一样。

所以，没有有效文件就重启 runner，会让实盘部署停在原地，持仓也没有人看管。请保持文件有效，每次计划内重启之前都先检查。

- **每天：** 替换撤销清单，它的有效期是 72 小时。换上之前，先在 runner 的镜像里用 [`arx-runner revocation-list check`](/reference/cli#checking-a-revocation-list-before-mounting-it) 判断新的那一份。
- **批准到期之前：** 在挂载目录里替换批准文件和它的验证材料。不需要重启，下一次启动就会用到。
- **查看现状：** `arx-runner health --json` 会显示批准何时到期，以及现在重启是否会被拒绝，见[就绪与健康](/operator-guide/readiness-health#runtime-approval)。

runner 每五分钟按启动时的标准判定一次挂载的文件，并把下列事件写进日志，同时为正在运行的实盘部署签名上报：

| 事件 | 处理 |
|---|---|
| `runtime_promotion_receipt_expiring` | 剩余不足 72 小时：替换批准文件 |
| `runtime_revocation_list_expiring` | 剩余不足 24 小时：替换清单 |
| `runtime_admission_mounted_refused` | 现在重启会关闭实盘，原因见 `reason_code` |
| `runtime_admission_revoked` | 这个运行版本已被撤销：停止它的实盘部署 |
| `runtime_revocation_stale_hit` | 挂载的清单比 runner 已知的旧，并且点名了这个运行版本：挂载最新的清单 |
| `runtime_revocation_check_unavailable` | 清单读不到，崩溃的部署仍被重启了 |
| `revocation_state_write_failed` | 清单序号没能保存：重启之前检查状态根目录 |

启动时出现 `revocation_state_unreadable`，说明序号文件已损坏。不要删除它：没有这个文件，旧清单就会被接受。把内容写成 `{"schema_version":1,"sequence":N}`，`N` 取最新发布的清单序号，再重启。runner 运行期间会自己修复这个文件。

仅在准备好的签名配置中选择 `--enabled-mode live`。该参数用于选择传输会话，不会跳过批准验证。每次部署仍须通过签名晋升证据、策略产物和有效风险策略检查。运行环境批准也不代表整个生产系统已经通过验收。

## 交易所输入

[SoDEX](/engines/sodex) 要求明确的钱包、账户和结算币种。[OKX](/engines/okx) 要求 API passphrase、区域和账户设置。永续配置当前覆盖线性合约。验收账户应与手工交易及其他策略隔离，确保账户级证据能核对到本次部署。


现货基础资产须能由签名金额契约表示。当前币种代码为 `USD`、`USDT`、`USDC`、`BTC`、`ETH`、`VUSDC`、`VBTC` 和 `VETH`，带 v 前缀的资产保留独立身份。不支持的现货资产在节点构建前即被拒绝；线性永续的基础资产符号本身不代表保证金币种。

## 首次实盘验收

记录批准的账户、交易对、策略参数、单笔及总名义金额上限、亏损阈值和停止步骤。首轮按这些明确限制运行，通过 ARX 核对交易所订单、签名成交、手续费、余额和持仓，并测试撤单、断线和进程重启。健康探针或配置构建成功不能代替这些验收。

新构建镜像不能沿用 sandbox 或旧版本验收结论。账户证据缺失、历史查询截断或结算单位不一致时，核对保持未完成。清算、自动减仓和额外 builder 费用须有明确核对支持，相关结果才能通过验收。
