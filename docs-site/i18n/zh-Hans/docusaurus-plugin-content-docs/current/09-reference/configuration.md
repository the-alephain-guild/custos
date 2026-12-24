---
title: "配置参考"
sidebar_position: 2
---

每个 runner 应使用独立身份和状态目录。默认根为 `~/.arx`，可用显式 CLI 参数修改各路径。

## 身份元数据

`runner.toml` 由 `enroll` 或 `identity standalone` 写入，精确字段集如下：

| 字段 | 含义 / 校验 |
|---|---|
| `tenant_id` | 非空、不含空白的租户 |
| `runner_id` | 非 nil UUID |
| `backend_url` | 绝对 backend URL；独立身份为 `http://standalone.invalid` |
| `credential_id` | 非 nil 凭据 UUID |
| `credential_version` | 正整数 |
| `credential_valid_until` | 带时区的时间戳 |
| `machine_key_id` | 以 `ed25519-` 开头的标识 |
| `machine_vault_path` | 加密机器金库的绝对路径 |
| `enrolled_at` | 带时区的时间戳 |

字段缺失或存在未知字段会导致加载失败。该文件是公开元数据，opaque credential 和私钥加密保存在引用的金库中。不要通过手工修改绑定切换身份。签名命令拒绝 backend 为 `.invalid` 的独立身份。

## 状态与产物路径

| 参数 | 默认值 / 用途 |
|---|---|
| `--runner-toml` | `~/.arx/runner.toml` |
| `--machine-vault` | 可选覆盖，必须匹配元数据绑定 |
| `--vault-dir` | `~/.arx/vault` |
| `--ready-file` | `~/.arx/state/runner-ready.json` |
| `--runner-capability` | `~/.arx/runner-capability.json`，用于签名通道 |
| `--runner-fact-outbox` | `~/.arx/state/runner-fact-outbox.db`，签名持久化状态/事实 |
| `--offline-state` | `~/.arx/state/offline-lane.db`，离线已应用 generation |
| `--production-state-root` | 可选的签名通道可变状态根，不能选择离线通道 |

产物缓存、隔离、激活、开发源码和传输金库各有独立参数，详见自动生成的[CLI 参考](/reference/cli)。自定义 production root 必须是真实目录，禁止组或其他用户写入，绑定状态路径必须位于该根下。

身份和凭据文件权限为 `0600`，私有目录为 `0700`。容器中需要持久化数据库和金库。`runner-ready.json` 是派生健康文档，不能替代数据库。

## 环境输入

| 变量 | 用途 |
|---|---|
| `SOPS_AGE_KEY_FILE` | 解密本地金库的 age identity |
| `SOPS_AGE_RECIPIENT` | 配置凭据时的默认公钥 recipient |
| `CUSTOS_ARTIFACT_RELEASE_POLICY_ENVELOPE` | 签名发布策略文件 |
| `CUSTOS_ARTIFACT_RELEASE_POLICY_PUBLIC_KEY` / `CUSTOS_ARTIFACT_RELEASE_POLICY_KEY_ID` | 策略 authority 绑定 |
| `CUSTOS_ARTIFACT_SIGSTORE_TRUSTED_ROOT` | Sigstore 可信根 |
| `CUSTOS_ARTIFACT_REGISTRY` / `CUSTOS_ARTIFACT_CACHE_DIR` | Registry 与缓存默认值 |
| `CUSTOS_ARTIFACT_REGISTRY_USERNAME` / `CUSTOS_ARTIFACT_REGISTRY_TOKEN` | 私有 registry 认证，需同时提供 |
| `CUSTOS_DEVELOPMENT_ARTIFACT_ROOT` | sandbox 和 testnet 的开发源码目录 |
| `CUSTOS_DEVELOPMENT_PRODUCER_REPOSITORIES` | 接受其开发源码的仓库，逗号分隔的 `OWNER/REPOSITORY`；默认一个都不接受 |
| `CUSTOS_DEVELOPMENT_LOCAL_NATS_URL` | 签名开发路径中显式的 loopback sandbox 传输例外 |
| `CUSTOS_VENUE_PROXY_URL` | 所有交易所流量的出站代理，见下文 |
| `CUSTOS_RUNTIME_IMAGE_DIGEST` | 本 runner 运行镜像的索引摘要，写入能力声明；只有从源码仓库运行时才不设置。见[运行时身份](/operator-guide/production-preparation#runtime-identity) |
| `CUSTOS_RUNTIME_PROMOTION_RECEIPT` / `CUSTOS_RUNTIME_PROMOTION_BUNDLE` / `CUSTOS_RUNTIME_SIGSTORE_TRUSTED_ROOT` / `CUSTOS_RUNTIME_ADMISSION_IMAGE_DIGEST` / `CUSTOS_RUNTIME_ADMISSION_SOURCE_REVISION` / `CUSTOS_RUNTIME_REVOCATION_LIST` / `CUSTOS_RUNTIME_REVOCATION_BUNDLE` | 开启实盘的七项输入，须一起给出。见[运行环境批准](/operator-guide/production-preparation#runtime-approval) |

### 交易所代理 {#venue-proxy}

交易所无法直连时，将 `CUSTOS_VENUE_PROXY_URL` 设为 `http://` 正向代理，例如 `http://proxy.internal:3128`。行情、下单执行、独立账户账本以及 live 下的 API key 权限检查都会经由该代理连接，不受 `NO_PROXY` 影响。`https://` 与 SOCKS 代理在启动时即被拒绝：账本与权限检查无法与代理本身建立 TLS 连接。

- 代理地址可能包含凭据，请通过环境变量传入，不要写在命令行上。日志只显示其协议、主机和端口。
- 可能启动 live 的 runner，只要设置了 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 或 `NO_PROXY`（不分大小写），就拒绝启动。交易所按它看到的来源地址核对 API key 的 IP 白名单，所以所有连接都必须从同一个出口发出；代理只在 `CUSTOS_VENUE_PROXY_URL` 中指定。在这样的 runner 上，控制面与策略产物下载只能直连；需要经代理才能到达控制面的主机无法运行 live。
- 非 live 时，这些通用变量不影响 Binance 账本与权限检查；OKX 与 SoDEX 的账本，以及未指定交易所代理时的行情与下单客户端，仍可能遵循它们。
- Binance 支持经代理连接。OKX 与 SoDEX 暂不支持：配置了交易所代理时，这两个交易所上的部署会被拒绝，而不是改为直连；在可能启动 live 的 runner 上，它们完全不能使用任何代理。

运行时从金库解密交易所秘密，不继承环境中的交易凭据。`vault put --api-secret-env` 仅用于配置输入，优先使用 stdin。策略配置见[部署指南](/operator-guide/deployment)，通道选择见[交易模式](/concepts/trading-modes)。
