# zen 免费档出站桥（Bun）

coding2api 的 zen **免费档**出站通道。Python 进程只把 OpenAI 形状的请求
打到本地 `127.0.0.1:18799`，由这个 Bun 侧车真正出站。

## 为什么必需

2026-12-01 实测：同一个请求（同 IP / 同 body / 同 header），

| 出站栈 | 结果 |
|---|---|
| Bun `fetch` | `200` |
| Python `httpx`（OpenSSL） | `429 FreeUsageLimitError` |
| Node `fetch`（undici） | `429 FreeUsageLimitError` |

上游免费层按**出站 TLS/HTTP 栈指纹**分桶，与额度无关。GitHub 上同类反代
（`12errh/zen-proxy`、`jcleng/opencode-free-provider`）也都要求用 Bun 出站。
因此 Python 直连永远 429，必须经本侧车。

## 上游还要求的「官方 harness 形态」

缺任一项都会被 403/429 拒：

- `stream: true`
- system 首条以 `You are an AI agent running in OpenCode` 开头（完整文本见
  `agent-preamble.txt`，逐字对齐官方 CLI）
- system 末尾带 `<env>` 块：块内 **4 行**（`Working directory` /
  `Workspace root folder` / `Is directory a git repo` / `Platform`），
  `Prefer …` 提示行必须在 `</env>` **之后**。块由侧车按 `ZEN_AGENT_CWD` /
  `ZEN_AGENT_PLATFORM` 现生成，**不要写进 preamble 文件**（2026-12-22 实测：
  块内塞提示行、或写死 `/tmp/opencode/fhome` + `linux`，上游回
  `429 FreeUsageLimitError`；它和额度无关，换出口 IP 救不了）
- `tools` 同时含 `bash` / `glob` / `grep` / `read`
- `x-opencode-session` = `ses_` + 12 位时间 hex + 14 位 base62
- `x-opencode-session` / `x-opencode-session-id` / `x-session-affinity` /
  `x-session-id` 四头同名
- `x-opencode-client: cli`、`x-opencode-project`、`Authorization: Bearer public`

侧车全部自动补齐，调用方只需发普通 OpenAI 请求。

## 接口

- `GET /v1/models`：上游免费 chat 模型（保留 `type`/`cost`/`name`，供下游二次过滤）
- `POST /v1/chat/completions`：流式透传上游 SSE
- `GET /healthz`：存活探针

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `ZEN_BRIDGE_PORT` | `18799` | 监听端口（仅 `127.0.0.1`） |
| `ZEN_BRIDGE_HOST` | `127.0.0.1` | 监听地址，**不要**改成 `0.0.0.0` |
| `ZEN_BRIDGE_UA` | `opencode/latest/2.1.4/cli` | 门禁 UA |
| `ZEN_BRIDGE_TOOLS` | `bash,glob,grep,read` | 门禁工具名（逗号分隔） |
| `ZEN_AGENT_PREAMBLE_PATH` | 同目录 `agent-preamble.txt` | 自定义 preamble 文件（**只放正文**，`<env>` 块由侧车现生成） |
| `ZEN_AGENT_CWD` | `/` | `<env>` 块里的 `Working directory` / `Workspace root folder` |
| `ZEN_AGENT_PLATFORM` | `process.platform` | `<env>` 块里的 `Platform` |
| `ZEN_UPSTREAM_CHAT` | `https://opencode.ai/inference/openai/v1/chat/completions` | 上游对话 |
| `ZEN_UPSTREAM_MODELS` | `https://opencode.ai/inference/v1/models` | 上游清单 |
| `ZEN_BRIDGE_PASSTHROUGH_KEY` | 未设 | `=1` 时把入站 `Bearer <key>` 透传上游（仅付费档需要，默认关） |
| `ZEN_BRIDGE_PROXY` | 未设 | 出站代理，如 `http://host.docker.internal:7897`。免费额度按出口 IP 分桶，本机 IP 耗尽时换出口 |

## 运行

容器内由 `Dockerfile` 的 `CMD` 与 Python 一起启动：

```
while :; do bun /app/bridge/zen/bridge.ts; sleep 2; done & exec python -m src.main
```

侧车被 OOM kill 后由看守循环自动拉起（2s 后重试）；本进程收到
`SIGTERM`/`SIGINT` 时先 `server.stop()` 关监听再以 0 退出，3 秒兜底强制退出，
不留残留进程。存活状态由后端探测 `GET /healthz` 出进程：`/health` 的
`zen_bridge` 字段、`/metrics` 的 `coding2api_zen_bridge_up`、doctor 的「zen 侧车」。

本地：

```bash
bun bridge/zen/bridge.ts
```

上游口径是移动靶（UA 版本、工具名、preamble 文本），全部经环境变量覆盖，
改完重启侧车即生效。这是对抗上游反滥用门禁，随时可能失效。

## 出口 IP 也会分桶

除了指纹，免费额度还**按出口 IP** 计：实测同一请求本机直连 429、经
`http://127.0.0.1:7897` 代理 200。本机 IP 跑光后用 `ZEN_BRIDGE_PROXY` 换
出口即可继续。注意不同出口节点对**具体模型**的可用性不同（实测某节点上
`big-pickle` 可用、`hy4-flash`/`iceman` 回 `Model is unavailable`），这是
上游区域策略，不是本仓问题。
