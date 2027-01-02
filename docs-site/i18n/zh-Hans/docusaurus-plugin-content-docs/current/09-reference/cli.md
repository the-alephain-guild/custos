---
title: "CLI 参考"
sidebar_position: 1
---

`arx-runner` 是 runner 的控制台接口。在源码仓库使用 `uv run arx-runner`，或在已激活环境中直接使用 `arx-runner`。`python -m custos` 已停用。runner 不提供 HTTP 管理 API。

## 命令索引

| 命令 | 用途 |
|---|---|
| `enroll` | 获取 ARX 认证的机器身份 |
| `credential verify/rotate/revoke` | 管理注册后的凭据 |
| `control show/enter-reduce-only/release-reduce-only/reset-drawdown-peak/plan-restart` | 查看或改变运行中的部署可以做什么 |
| `identity standalone` | 创建离线使用的本地未认证身份 |
| `vault put/verify/list` | 存储和检查本地交易所凭据 |
| `nats bootstrap` | 通过 `--profile standalone` 初始化自有离线 stream |
| `deployment validate/publish/schema` | 校验或发布 `OfflineDeploymentSpec`（仅限 sandbox/testnet），或输出其接受的 spec 版本与 schema |
| `nats-transport enroll/rotate/revoke/resume/verify` | 管理签名通道传输授权 |
| `platform-storage` | 初始化主机登记表，登记或检查已有存储，离线查看发布记录 |
| `publish-capability` | 使用已注册身份发布签名能力版本 |
| `release-policy generate-development-authority/issue` | 创建本地发布信任策略材料；开发 authority 不构成生产批准 |
| `restart check` | 重启 runner 之前，检查重启后能否获准运行 live |
| `revocation-list check` | 挂载新的撤销清单之前，像启动时那样判断它 |
| `start` | 启动所选通道 |
| `toolkit-identity check` | live runner 升级前，用目标镜像检查 live 发布材料 |
| `health` | 读取本地就绪文档 |

## 启动 runner

在已经停机并隔离的 Nautilus 主机上，`start --account-review-only` 只运行账户核对，不启动交易。使用此模式时只能启用 `--enabled-mode live`，并指定已登记的 `--production-state-root`。账户核对模式和交易进程不能同时运行。日常部署由系统自动核对账户。

使用 `--reconcile` 接收签名部署命令，需要已注册身份、能力与信任输入，以及至少一个 `--enabled-mode`。重复该参数可增加签名传输会话。Nautilus 宿主在同一事件循环上只允许一个活动节点。

指定 `--production-state-root` 且只启用一种模式时，Nautilus 宿主还允许用显式选项替代 `--reconcile`。首次接入用 `--deployment-subscription=transport`，只建立通信。安全策略生效后，改用 `--deployment-subscription=signed` 重启，沿用 `--reconcile` 的签名命令验证。用 `health --json` 核实实际订阅。这两个选项都不授予交易权限。

离线操作要求 `--reconcile-strategy-id`、已有本地身份和 `--nats-url`。它从 spec 读取模式，用 `--offline-state` 保存独立数据库，并以 `--runner-label` 报告状态，默认 label 为 runner UUID。离线通道拒绝 live。`--production-state-root` 用于签名通道，不能选择离线组合。

签名 sandbox/testnet 通道的实验性外部来源接收，需要同时提供三个 `--external-source-*` 参数、正在运行且已准入的 Nautilus 部署，以及独立预配置的 NATS 凭据。该功能默认关闭，不用于 live 或离线通道。若来源授权或传输失效，新的来源入场将停止，已有仓位继续受本地保护；可查看 runner 的来源订阅故障日志。

详见[签名 sandbox](/getting-started/first-sandbox-run)、[独立 sandbox](/getting-started/standalone-sandbox)和[配置参考](/reference/configuration)。

## 托管主机存储

使用 `platform-storage check` 核对本机已有登记。检查未通过时，请核对原存储目录及其绑定关系，不要重新初始化来绕过检查。

安装程序使用 `platform-storage initialize` 初始化新的主机登记表，使用 `platform-storage register` 绑定已有的 runner 状态目录。`platform-storage publications` 从已停机且以只读方式挂载的登记存储中读取发布记录。

## 发布能力

`publish-capability` 先把发布进程观测到的 `runtime`（`distribution`、`image_digest`、`source_revision`、`engine`、`engine_version`）加进清单，再签名。清单里不要写 `runtime`；与观测不一致的会被拒绝。在镜像中运行时，为该命令和 `start` 都设置 `CUSTOS_RUNTIME_IMAGE_DIGEST`，取值为发布版本的索引摘要。从源码仓库运行时不设置：运行时为 `development`，可以跑 sandbox，但永远不能作为实盘晋升的运行时依据。两个命令都需要安装 Nautilus extra，因为引擎版本取自已安装的包。

能力回执声明的运行时与当前运行的不一致时，`start` 拒绝启动签名通道。更换镜像或引擎之后，在新的运行环境里重新发布能力并重启。详见[运行时身份](/operator-guide/production-preparation#runtime-identity)。

### 首次发布镜像能力

已接入但尚无部署实例的 testnet Runner 使用 `publish-capability --initial-onboarding TENANT RUNNER REVISION`。三个参数依次为租户、Runner 标识和镜像源码的完整提交号。按普通发布方式设置镜像索引摘要，在同一状态根下使用默认文件名。该选项与清单、代次和幂等参数互斥。

首次发布声明开账放行通道，实例绑定和已合格账户模型均为空。能力版本固定为 1。进程丢失响应时，重试沿用同一组操作标识。本地回执完全匹配时返回 `state=existing`，不再发请求。回执不符时停止。首次发布和续跑均需另行核对后端重启及消费者就绪。不要删除已有回执来申请新版本。

重启后只读核对时，在 `--initial-onboarding` 后加 `--existing-only`。回执缺失时命令失败，不会重新发布。首次发布和普通发布使用同一把目录排他锁，已有发布操作时应等其结束后再试。

## 首次接入 testnet 传输

确认后端重启后，在 `nats-transport enroll` 命令中加上 `--initial-onboarding TENANT RUNNER`，使用接入时记录的同一个 HTTPS 地址和已批准的首次签发授权编号。该选项要求标准状态路径和支持开账放行、尚未绑定实例的第一代镜像能力。它不适用于轮换、撤销或 live 模式。

中断后重复原命令。只有同一授权编号、租户、Runner 和 testnet 模式的首次签发才能续跑。第一代已经生效时只返回本地状态 `existing`，不提交本次提供的授权编号。不能据此认定新的授权已被消费。须另行向运维人员核对当前代次并执行下方的只读检查。另两种成功状态为首次签发 `issued` 和续跑完成 `resumed`。

返回的传输配置无法承载已声明的开账通道时，本机保留原来的待办。停止接入，请运维人员向服务端核对同一笔授权的状态。不要删除待办或再次发起签发。如果服务端已完成，须先由运维人员处理两侧差异，再决定何时继续原操作。

## 核对本机接入状态

在 testnet 镜像中执行 `nats-transport verify` 时加上 `--onboarding-readback`，可以核对本机身份、能力回执、实际镜像运行时和当前传输状态。使用同一状态根下的 `runner.toml`、`vault/runner-machine.enc`、`runner-capability.json` 和 `vault/runner-nats-transport`，镜像索引摘要设置须与发布能力时一致。

成功时输出一行 JSON，包含 `tenant_id`、`runner_id`、`capability_version`、`enabled_mode` 和 `nats_credential_generation`。状态不一致或传输操作尚未完成时失败，不输出摘要。该命令只在本机核对，不连接控制面，也不启动 Runner。启动前应另行取得控制面的读回结果并逐项比较。

## 控制运行中的部署 {#controlling-a-running-deployment}

`control` 通过本机 socket 与运行中的守护进程通信。要在 runner 的容器里、以 runner 自己的用户运行。守护进程没有运行时，什么也不会改变。

| 命令 | 作用 |
|---|---|
| `control show` | 列出运行中的部署：`new_exposure_refused_by` 说明是什么在阻止加仓，`reduce_only` 给出当前生效的接管，`drawdown_stop` 给出当前生效的回撤停手 |
| `control enter-reduce-only` | 不再让该部署加仓。平仓单和止损照常 |
| `control release-reduce-only` | 结束上述状态，或结束接管留下的只减仓状态。账户、账目和引擎三者对不上时拒绝 |
| `control reset-drawdown-peak` | 策略因最大回撤停止开新仓之后，重新允许开仓。账户的当前价值成为新的峰值，所以可能再亏掉一整段回撤 |
| `control plan-restart` | 预告一次维护重启，使它不占用部署可重启的次数。它不会停止任何东西 |

进入只减仓后，系统立即阻止加仓。如果命令提示尚未确认撤单，请在交易所核对挂单和持仓。撤单完成前仍可能成交，请保留保护性止损单。

若 `control show` 的 `new_exposure_refused_by` 中出现 `reduce_only`，但 `reduce_only` 的值为 null，当前进程已阻止加仓，持久化记录仍未确认。请检查存储和签名。原指令仍有效时，守护进程每五秒尝试补记一次，不会再次向交易所发出请求。请确认记录已保存后再重启。若原指令已被替换，请核对当前状态，必要时重新请求只减仓。解除限制时如果又有人请求只减仓，尚在核对账户的解除操作会中止。请重新核对状态。

执行 `release-reduce-only` 之前，先到交易所确认仓位的止损还在。放开之后，策略就可以加仓。

`release-reduce-only` 和 `reset-drawdown-peak` 要写明代次和所针对的事件，取值以 `control show` 给出的为准。为更早事件准备的命令会被拒绝。每次改变都会连同 `--operator` 和 `--reason` 一起记录，并以签名事实上报。`--operator` 只是署名，不是身份验证：能在容器里执行命令的人都能使用它。

如果只有交易引擎重启，守护进程会为同一部署保留只减仓限制。在引擎重启期间提出的只减仓请求也会在策略发单前生效。守护进程自身重启后，无法恢复仅存在内存中的限制。只减仓记录尚未确认保存时，`control plan-restart` 会拒绝新的维护重启预告。该检查无法阻止外部关机或进程崩溃。

预告的重启由 12 小时内的下一次启动用掉，每个代次最多三次。`restart check` 通不过，或某个部署重启后无法再接管时，预告会被拒绝。

| 退出码 | 含义 |
|---|---|
| `0` | 已完成，结果以 JSON 写到标准输出 |
| `1` | 什么也没有改变，原因写到标准错误 |
| `2` | 没有收到答复，改变可能已经生效；重复执行之前先看 `control show`。参数不可用时也以 `2` 退出，且不会改变任何东西 |

## 重启前检查 {#checking-before-a-restart}

`restart check` 回答：重启这个 runner 后能否获准运行 live。要在 runner 的容器里运行，因为答案取决于镜像、环境变量和挂载。它按下一次启动的方式评估[运行时批准](/operator-guide/production-preparation#runtime-approval)，并要求批准和撤销清单都至少还有一天有效期。它不写任何东西，不读取凭据，也不访问网络。

```bash
arx-runner restart check --production-state-root <runner 的状态目录>
```

其他输入默认取自 `start` 使用的环境变量。

| 退出码 | `outcome` | 怎么做 |
|---|---|---|
| `0` | `usable` | 重启会获准 |
| `3` | `revoked` | 已挂载的清单点名了这个镜像。不要重启，找人处理 |
| `4` | `unusable` | 不要重启，先处理 `reason_code` |
| 其他 | 无 | 调用本身失败，按 `4` 处理 |

输出是一行 JSON，包含结果、原因、镜像与源码版本、撤销清单编号，以及两个到期时间。诊断信息写到标准错误。这项检查只覆盖批准：它不说明交易所、凭据或账户是否允许部署继续。
## 挂载之前检查撤销清单 {#checking-a-revocation-list-before-mounting-it}

`revocation-list check` 回答：新取回的[撤销清单](/operator-guide/production-preparation#runtime-approval)能不能换下挂载中的那一份。要在 runner 自己的镜像里、用容器用户运行，所有文件只读挂载。它用启动时的同一段代码判断清单：签名、由哪个工作流在哪种机器上签发、序号、有效期，以及有没有点名本镜像。它不写任何内容，不读取凭据，也不连接网络。

```bash
arx-runner revocation-list check \
  --list <新清单> --bundle <它的验证材料> \
  --trusted-root <Sigstore 验证根> \
  --image-digest sha256:<被批准的摘要> \
  --promotion-receipt <批准文件> --promotion-bundle <它的验证材料> \
  --production-state-root <runner 的状态根目录>
```

验证根、镜像摘要、批准文件和它的验证材料，默认值取自 `start` 开启 live 所用的环境变量。清单和它的验证材料必须写明，免得误查挂载中的那一份。不给批准文件和它的验证材料时，只拿镜像摘要和源码提交与清单比对，不比对各份回执。

退出码说明该做什么：

| 退出码 | `outcome` | 含义 |
|---|---|---|
| `0` | `usable` | 换上这份清单 |
| `3` | `revoked` | 清单是真的，并且点名了本镜像。同样要换上，runner 才看得到，并立即通知负责人 |
| `4` | `unusable` | 保留挂载中的清单，并报告 `reason_code` |
| 其他 | 无 | 命令本身没有执行成功，按 `4` 处理 |

输出为一行 JSON，诊断信息写到标准错误。

| 成员 | 内容 |
|---|---|
| `schema_version`、`check` | `1` 和 `revocation_list` |
| `outcome`、`reason_code`、`reason_class` | 结论和原因；清单可用时 `reason_code` 为 `null` |
| `revocation_sequence`、`revocation_issued_at`、`revocation_expires_at` | 清单的序号、签发时间和到期时间；验证不过时为 `null` |
| `highest_seen_sequence` | 这个 runner 接受过的最大序号；还没有接受过时为 `0` |
| `candidate_digest`、`source_revision` | 与清单比对的镜像 |
| `checked_against` | 比对过的条目种类 |
| `promotion_issue` | 回执没能比对的原因，或 `null`。清单照样判断，所以这一项也要报告 |
| `checked_at` | 检查时间，UTC |

序号与接受过的最新一份相同，算可用；更小则拒绝。状态根目录不存在时会拒绝，因为那是挂错了目录，不是 runner 还没见过清单。

## runner 升级前检查 live 策略 {#checking-live-strategies-before-a-runner-upgrade}

`toolkit-identity check` 在 live runner 升级之前回答：每个 live 实例在目标镜像上能否通过工具包与引擎检查。要在目标镜像里运行，发布材料以只读方式挂载。它只读取给定的文件和所在的镜像，不连接交易所，不读取凭据，也不写任何状态。升级的先后顺序见[升级路径](/release-governance/upgrade-paths#live-runner-upgrades)。

Custos 目前还不能自行导出这份材料。请向部署管理员索取每个 live 实例的发布材料，不要自己拼凑。不是取自实例实际发布物的材料，也可能通过检查，但那样的结果不能说明实例本身的任何情况。

每个 live 实例传一份 `--material` 文件，重复该参数即可。每个文件是一个 JSON 对象：

| 字段 | 必填 | 内容 |
|---|---|---|
| `deployment_instance_id` | 是 | 该材料所属的实例 |
| `release_bom_canonical_json` | 是 | 该实例策略发布物的 release BOM，规范 JSON 文本 |
| `release_bom_digest` | 是 | 该文本的 SHA-256，64 位小写十六进制 |
| `testnet_qualification` | 否 | 含 `runtime_image_digest` 与 `engine_version` 的对象：该实例 live 晋升时取得资格所用的镜像与引擎 |

读取 BOM 之前先核对摘要；摘要不符，或缺少工具包与引擎记录的 BOM，都报告为不可读。`testnet_qualification` 只作提示：检查会说明它是否就是目标镜像与引擎。已经在运行的实例在 runner 重启时不会重新晋升，但为新镜像重新发布的策略会，那时它的 testnet 资格必须在目标镜像上取得。

其余参数是目标镜像的运行环境批准材料，即 `start` 开启 live 所需的七项输入，加上同一个 `--production-state-root`（见[生产准备](/operator-guide/production-preparation#runtime-approval)）。只有用这些输入启动 `--runtime-image-digest` 指定的镜像会开启 live，检查才可能通过。状态根目录只读取，不写入。

输出为每个实例一行 JSON，最后一行是总体结果。实例行包括 `deployment_instance_id`、`state`（`consistent`、`differs`、`runtime_source_build` 或 `build_unreadable`）、`mismatches`、`refusal_reason`（live 会给出的拒绝原因，或 `null`）、构建侧工具包摘要前缀（`build_toolkit_manifest`）与引擎版本（`build_engine_version`）、镜像的工具包版本与引擎版本（`runtime_engine_version`），以及 `qualification_image_is_target` 与 `qualification_engine_is_target`（材料没有资格信息时为 `null`）。总体行包括 `overall`（`pass` 或 `fail`）、`instances`、`not_consistent`、`image_admitted`、`admission_error`（拒绝的原因码，或 `null`）、`target_image_digest`，以及镜像的工具包与引擎版本。诊断信息（例如镜像的工具包身份为何不可信）写到标准错误。

| 退出码 | 含义 |
|---|---|
| `0` | 所有实例都一致，镜像已获批准 |
| `1` | 至少一个实例需要处置，或镜像未获批准 |
| `2` | 某个材料文件读不出、不是 JSON 对象，或没有写明实例 |

`pass` 只说明对给定材料而言工具包与引擎检查会通过。它不能证明这些材料就是实例当前的发布物，不能证明实例清单完整，也不能证明实例的其他部署检查会通过。

## 配置要点 {#provisioning-notes}

- `vault put` 要求选择一种秘密输入方式。优先使用 `--api-secret-stdin`，命令行秘密可能出现在进程列表和历史记录中。
- `--scope-digest` 绑定签名通道的凭据范围。离线 spec 引用本地 key id，并单独派生宿主范围。
- `deployment --mode` 断言 spec 模式，不转换模式。`--strategy-dir` 在内存中绑定或校验目录摘要，不改写 spec 文件。
- `credential rotate/revoke` 要求 `--reason`。独立身份不能使用这些远端生命周期操作。
- 发布信任策略签发需要匹配的 authority key 和 Sigstore 身份/根，详见[部署指南](/operator-guide/deployment)。

## 退出码

| 退出码 | 含义 |
|---|---|
| `0` | 命令成功；`health` 判定通过 |
| `1` | 操作失败或健康状态未就绪 |
| `2` | Parser 用法错误或使用了已停用入口 |

## Parser 参考

下表从实际 parser 生成，显示清除可选环境覆盖后的默认值。路径中的 `~` 表示当前用户主目录。运行时可能增加条件，例如签名通道要求 `--enabled-mode`；请结合具体命令的帮助和上方指南使用。

<!-- generated:cli -->

### breaker

### breaker status

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--deployment-instance-id` | 必填 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |
| `--json` | 可选 | `False` | — |

### breaker clear

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--deployment-instance-id` | 必填 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |
| `--operator` | 必填 | — | — |
| `--reason` | 必填 | — | — |

### control

### control show

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |

### control enter-reduce-only

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--deployment-instance-id` | 必填 | — | — |
| `--operator` | 必填 | — | — |
| `--reason` | 必填 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |

### control release-reduce-only

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--deployment-instance-id` | 必填 | — | — |
| `--generation` | 必填 | — | — |
| `--takeover-id` | 必填 | — | — |
| `--operator` | 必填 | — | — |
| `--reason` | 必填 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |

### control reset-drawdown-peak

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--deployment-instance-id` | 必填 | — | — |
| `--generation` | 必填 | — | — |
| `--stopped-at` | 必填 | — | — |
| `--operator` | 必填 | — | — |
| `--reason` | 必填 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |

### control plan-restart

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--cause` | 必填 | — | `host_maintenance` |
| `--operator` | 必填 | — | — |
| `--reason` | 必填 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |

### credential

### credential verify

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |

### credential rotate

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--reason` | 必填 | — | — |
| `--age-recipient` | 可选 | — | — |

### credential revoke

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--reason` | 必填 | — | — |
| `--authority-path` | 可选 | `~/.arx/runner-capability.json` | — |
| `--ready-file` | 可选 | `~/.arx/state/runner-ready.json` | — |

### deployment

### deployment validate

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--spec-file` | 必填 | — | — |
| `--strategy-dir` | 可选 | — | — |
| `--mode` | 可选 | — | — |

### deployment publish

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--spec-file` | 必填 | — | — |
| `--tenant-id` | 必填 | — | — |
| `--strategy-id` | 必填 | — | — |
| `--nats-url` | 可选 | `nats://localhost:4222` | — |
| `--strategy-dir` | 可选 | — | — |
| `--mode` | 可选 | — | — |

### deployment schema

### enroll

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--token-file` | 必填 | — | — |
| `--backend` | 必填 | — | — |
| `--tenant-id` | 必填 | — | — |
| `--runner-id` | 必填 | — | — |
| `--agent-version` | 可选 | — | — |
| `--trading-mode` | 可选 | — | `testnet`, `live` |
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | `~/.arx/vault/runner-machine.enc` | — |
| `--age-recipient` | 可选 | — | — |

### platform-storage

### publish-capability

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--trading-mode` | 可选 | — | `testnet`, `live` |
| `--manifest` | 同组选一 | — | — |
| `--initial-onboarding` | 同组选一 | — | — |
| `--existing-only` | 可选 | `False` | — |
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--authority-path` | 可选 | `~/.arx/runner-capability.json` | — |
| `--idempotency-key` | 可选 | — | — |
| `--capability-version-id` | 可选 | — | — |
| `--capability-version` | 可选 | — | — |

### release-policy

### release-policy generate-development-authority

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--private-key-output` | 必填 | — | — |
| `--public-key-output` | 必填 | — | — |
| `--receipt-output` | 必填 | — | — |

### release-policy issue

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--authority-private-key` | 必填 | — | — |
| `--authority-public-key` | 必填 | — | — |
| `--sigstore-trusted-root` | 必填 | — | — |
| `--policy-id` | 必填 | — | — |
| `--version` | 必填 | — | — |
| `--not-before` | 必填 | — | — |
| `--expires-at` | 必填 | — | — |
| `--issuer` | 必填 | — | —; 可重复 |
| `--workflow-identity` | 必填 | — | —; 可重复 |
| `--source-repository` | 必填 | — | —; 可重复 |
| `--envelope-output` | 必填 | — | — |
| `--receipt-output` | 必填 | — | — |
| `--environment-output` | 必填 | — | — |

### restart

### restart check

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--production-state-root` | 必填 | — | — |
| `--runner-capability` | 可选 | — | — |
| `--runtime-promotion-receipt` | 可选 | — | — |
| `--runtime-promotion-bundle` | 可选 | — | — |
| `--runtime-sigstore-trusted-root` | 可选 | — | — |
| `--runtime-image-digest` | 可选 | — | — |
| `--runtime-source-revision` | 可选 | — | — |
| `--runtime-revocation-list` | 可选 | — | — |
| `--runtime-revocation-bundle` | 可选 | — | — |

### revocation-list

### revocation-list check

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--list` | 必填 | — | — |
| `--bundle` | 必填 | — | — |
| `--production-state-root` | 必填 | — | — |
| `--trusted-root` | 可选 | — | — |
| `--image-digest` | 可选 | — | — |
| `--promotion-receipt` | 可选 | — | — |
| `--promotion-bundle` | 可选 | — | — |

### health

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--ready-file` | 可选 | `~/.arx/state/runner-ready.json` | — |
| `--json` | 可选 | `False` | — |

### identity

### identity standalone

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--tenant-id` | 必填 | — | — |
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | `~/.arx/vault/runner-machine.enc` | — |
| `--age-recipient` | 可选 | — | — |
| `--valid-days` | 可选 | `365` | — |

### local

### local prepare

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--strategy-wheel` | 必填 | — | — |
| `--strategy-manifest` | 必填 | — | — |
| `--release-bom` | 必填 | — | — |
| `--effective-config` | 必填 | — | — |
| `--toolkit-identity` | 可选 | `/usr/local/share/custos/toolkit-identity.json` | — |

### local authorize

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--authorization-epoch` | 必填 | — | — |
| `--not-before-utc` | 可选 | — | — |
| `--expires-at-utc` | 必填 | — | — |
| `--exit-until-utc` | 必填 | — | — |

### local authorize-handoff

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--authorization-epoch` | 必填 | — | — |
| `--transfer-id` | 必填 | — | — |
| `--target-run-id` | 必填 | — | — |
| `--target-descriptor-sha256` | 必填 | — | — |

### local simulation-init

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--state-root` | 必填 | — | — |

### local start

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--strategy-wheel` | 必填 | — | — |
| `--strategy-manifest` | 必填 | — | — |
| `--release-bom` | 必填 | — | — |
| `--effective-config` | 必填 | — | — |
| `--toolkit-identity` | 可选 | `/usr/local/share/custos/toolkit-identity.json` | — |
| `--state-root` | 必填 | — | — |
| `--permit` | 必填 | — | — |
| `--operator-public-key` | 必填 | — | — |
| `--simulation-session-file` | 必填 | — | — |
| `--operator-id` | 必填 | — | — |
| `--simulation-origin` | 必填 | — | — |

### local production-status

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |

### local production-handoff-check

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--chain-check` | 可选 | `False` | — |

### local production-handoff-verify-flat

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-handoff-export

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-handoff-verify-prepared

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |
| `--prepared-receipt` | 必填 | — | — |

### local production-handoff-commit

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |
| `--prepared-receipt` | 必填 | — | — |

### local production-handoff-export-commit

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-handoff-export-opening

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-handoff-export-return-source

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--deployment-instance-id` | 必填 | — | — |

### local production-handoff-return-commit

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--permit` | 必填 | — | — |
| `--return-authorization` | 必填 | — | — |

### local production-preflight

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--strategy-wheel` | 必填 | — | — |
| `--strategy-manifest` | 必填 | — | — |
| `--release-bom` | 必填 | — | — |
| `--effective-config` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local production-start

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--run-manifest` | 必填 | — | — |
| `--strategy-wheel` | 必填 | — | — |
| `--strategy-manifest` | 必填 | — | — |
| `--release-bom` | 必填 | — | — |
| `--effective-config` | 必填 | — | — |
| `--permit` | 必填 | — | — |

### local cex-seal

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--credential-id` | 必填 | — | — |
| `--connector` | 必填 | — | `okx_perpetual`, `binance_perpetual` |
| `--pair` | 必填 | — | — |
| `--region` | 可选 | `global` | `global`, `eea`, `us` |
| `--age-recipient` | 必填 | — | — |
| `--sops` | 必填 | — | — |
| `--output` | 必填 | — | — |

### local cex-preflight

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--credential-id` | 必填 | — | — |
| `--connector` | 必填 | — | `okx_perpetual`, `binance_perpetual` |
| `--pair` | 必填 | — | — |
| `--region` | 可选 | `global` | `global`, `eea`, `us` |
| `--initialize` | 可选 | `False` | — |
| `--watch` | 可选 | `False` | — |

### nats

### nats bootstrap

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--profile` | 必填 | — | `standalone` |
| `--nats-url` | 可选 | `nats://localhost:4222` | — |
| `--tenant-id` | 必填 | — | — |
| `--timeout-secs` | 可选 | `30.0` | — |

### nats-transport

### nats-transport enroll

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--crucible-url` | 必填 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | 必填 | — | — |
| `--operation-timeout-secs` | 可选 | `300.0` | — |
| `--age-recipient` | 可选 | — | — |
| `--initial-onboarding` | 可选 | — | — |

### nats-transport rotate

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--crucible-url` | 必填 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | 必填 | — | — |
| `--operation-timeout-secs` | 可选 | `300.0` | — |
| `--age-recipient` | 可选 | — | — |

### nats-transport revoke

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--crucible-url` | 必填 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--authorization-intent-id` | 必填 | — | — |
| `--operation-timeout-secs` | 可选 | `300.0` | — |
| `--age-recipient` | 可选 | — | — |

### nats-transport resume

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--crucible-url` | 必填 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--operation-timeout-secs` | 可选 | `300.0` | — |
| `--age-recipient` | 可选 | — | — |

### nats-transport verify

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--trading-mode` | 必填 | — | `sandbox`, `testnet`, `live` |
| `--nats-url` | 必填 | — | — |
| `--nats-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-server-name` | 必填 | — | — |
| `--verification-timeout-secs` | 可选 | `30.0` | — |
| `--issuer-public-key` | 可选 | — | — |
| `--onboarding-readback` | 可选 | `False` | — |

### start

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--runner-toml` | 可选 | `~/.arx/runner.toml` | — |
| `--machine-vault` | 可选 | — | — |
| `--nats-transport-vault-dir` | 可选 | `~/.arx/vault/runner-nats-transport` | — |
| `--enabled-mode` | 可选 | — | `sandbox`, `testnet`, `live`; 可重复 |
| `--development-local-nats-url` | 可选 | — | — |
| `--nats-sim-url` | 可选 | — | — |
| `--nats-sim-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-sim-server-name` | 可选 | — | — |
| `--nats-sim-issuer-public-key` | 可选 | — | — |
| `--nats-live-url` | 可选 | — | — |
| `--nats-live-ca` | 可选 | `~/.arx/certs/crucible-nats-ca.pem` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--nats-live-server-name` | 可选 | — | — |
| `--nats-live-issuer-public-key` | 可选 | — | — |
| `--vault-dir` | 可选 | `~/.arx/vault` | — |
| `--account-review-only` | 可选 | `False` | — |
| `--reconcile` | 可选 | `False` | — |
| `--deployment-subscription` | 可选 | — | `transport`, `signed`; 可重复 |
| `--reconcile-strategy-id` | 可选 | — | — |
| `--runner-label` | 可选 | — | — |
| `--nats-url` | 可选 | `nats://localhost:4222` | — |
| `--offline-state` | 可选 | `~/.arx/state/offline-lane.db` | — |
| `--crucible-domain-public-key` | 可选 | `~/.arx/crucible-domain-event.pub` | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--crucible-domain-key-id` | 可选 | — | — | <!-- disclosure-ok: exact public CLI flag or default path from argparse -->
| `--engine` | 可选 | `nautilus` | `nautilus`, `sandbox-sim` |
| `--ready-file` | 可选 | `~/.arx/state/runner-ready.json` | — |
| `--runner-capability` | 可选 | `~/.arx/runner-capability.json` | — |
| `--native-runtime-bundle` | 可选 | — | — |
| `--runner-fact-outbox` | 可选 | `~/.arx/state/runner-fact-outbox.db` | — |
| `--development-artifact-root` | 可选 | `~/.alephain/v1-team/strategy-artifacts` | — |
| `--development-producer-repository` | 可选 | `[]` | —; 可重复 |
| `--artifact-quarantine-dir` | 可选 | `~/.arx/state/artifact-quarantine` | — |
| `--artifact-activation-dir` | 可选 | `~/.arx/state/artifact-activations` | — |
| `--artifact-cache-dir` | 可选 | `~/.arx/state/artifact-cache` | — |
| `--artifact-registry` | 可选 | `ghcr.io` | — |
| `--artifact-registry-username` | 可选 | — | — |
| `--artifact-release-policy-envelope` | 可选 | — | — |
| `--artifact-release-policy-key-id` | 可选 | — | — |
| `--artifact-release-policy-public-key` | 可选 | — | — |
| `--artifact-sigstore-trusted-root` | 可选 | — | — |
| `--runner-fact-snapshot-interval-secs` | 可选 | `10.0` | — |
| `--runner-fact-period-secs` | 可选 | `86400` | — |
| `--runner-fact-period-retry-secs` | 可选 | `30.0` | — |
| `--runtime-promotion-receipt` | 可选 | — | — |
| `--runtime-promotion-bundle` | 可选 | — | — |
| `--runtime-sigstore-trusted-root` | 可选 | — | — |
| `--runtime-image-digest` | 可选 | — | — |
| `--runtime-source-revision` | 可选 | — | — |
| `--production-state-root` | 可选 | — | — |
| `--external-source-instance-id` | 可选 | — | — |
| `--external-source-authorization` | 可选 | — | — |
| `--external-source-nats-credentials` | 可选 | — | — |

### toolkit-identity

### toolkit-identity check

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--material` | 必填 | — | —; 可重复 |
| `--runtime-image-digest` | 必填 | — | — |
| `--runtime-source-revision` | 必填 | — | — |
| `--runtime-promotion-receipt` | 必填 | — | — |
| `--runtime-promotion-bundle` | 必填 | — | — |
| `--runtime-sigstore-trusted-root` | 必填 | — | — |
| `--runtime-revocation-list` | 必填 | — | — |
| `--runtime-revocation-bundle` | 必填 | — | — |
| `--production-state-root` | 必填 | — | — |

### vault

### vault put

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--key-id` | 必填 | — | — |
| `--tenant-id` | 必填 | — | — |
| `--api-key` | 必填 | — | — |
| `--api-passphrase-env` | 可选 | — | — |
| `--scope-digest` | 必填 | — | — |
| `--api-secret-stdin` | 同组选一 | `False` | — |
| `--api-secret-env` | 同组选一 | — | — |
| `--api-secret` | 同组选一 | — | — |
| `--age-recipient` | 可选 | — | — |
| `--permission-scope` | 可选 | `trade_no_withdraw` | `trade_no_withdraw` |
| `--vault-dir` | 可选 | `~/.arx/vault` | — |

### vault verify

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--key-id` | 必填 | — | — |
| `--tenant-id` | 必填 | — | — |
| `--vault-dir` | 可选 | `~/.arx/vault` | — |
| `--age-key-file` | 可选 | — | — |

### vault list

| 参数 | 要求 | 默认值 | 可选值 / 重复 |
|---|---|---|---|
| `--vault-dir` | 可选 | `~/.arx/vault` | — |

<!-- /generated:cli -->
