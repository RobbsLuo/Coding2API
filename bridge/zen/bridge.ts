/**
 * OpenCode Zen 免费层桥接（Bun）—— coding2api 的 zen 出站通道。
 *
 * ## 为什么必须有它
 *
 * 2026-12-01 实测：同一个请求（同 body、同 header、同出口 IP），
 * **Bun 的 fetch 得到 200，Python/OpenSSL 与 Node/undici 得到
 * `429 FreeUsageLimitError`**。上游免费层门禁按**出站 TLS/HTTP 栈指纹**
 * 分桶，与额度无关——官方 CLI 直连一直可用，而任何非官方栈都被判超额。
 * 因此本仓的 zen 免费档不能由 Python 直连上游，必须经这个 Bun 侧车。
 *
 * 上游还要求请求体是**官方 harness 形态**，缺一项就被 403/429 拒：
 * - `stream: true`；
 * - system 首条以 `You are an AI agent running in OpenCode` 开头的 harness
 *   提示词（见 `agent-preamble.txt`，逐字对齐官方 CLI）；
 * - `tools` 同时含 `bash` / `glob` / `grep` / `read`；
 * - `x-opencode-session` 为 `ses_` + 12 位时间 hex + 14 位 base62；
 * - 四个 session 头同名、`x-opencode-client=cli`、`x-opencode-project`。
 *
 * ## 约定
 *
 * - 入站：`127.0.0.1:<port>/v1/models`、`/v1/chat/completions`（OpenAI 形状，
 *   与 coding2api 的 zen 客户端一致：`stream=true` 的 SSE 原样透传）。
 * - 出站：`/inference/openai/v1/chat/completions`、`/inference/v1/models`。
 * - 只处理**免费档**：带 `Authorization: Bearer <真 key>` 的请求原样透传
 *   （付费档不需要指纹伪装，也不该被注入 preamble）。
 * - 仅监听 127.0.0.1，不对公网暴露。
 *
 * 上游口径是移动靶：UA 版本、工具名、preamble 文本都做成环境变量覆盖，
 * 改完重启侧车即生效，无需改代码。
 *
 * **出口 IP 也分桶**：实测同一请求本机直连 429、经代理 200。`ZEN_BRIDGE_PROXY`
 * 指定出站代理（如 `http://host.docker.internal:7897`），本机 IP 耗尽时换出口。
 */

const PREAMBLE_PATH = process.env.ZEN_AGENT_PREAMBLE_PATH
  || new URL("./agent-preamble.txt", import.meta.url).pathname;
const PREAMBLE_FILE = await Bun.file(PREAMBLE_PATH).text().catch(() => "");

/**
 * `<env>` 块：cwd / 平台是**运行期事实**，必须现生成，不能写死在 preamble 文件里。
 *
 * 上游会校验这个块，缺块或形态不对都回 `429 FreeUsageLimitError`——它与额度
 * 无关，换出口 IP 也救不了（2026-12-22 实测：同一 IP 同一请求，去掉块 429、
 * 带正确块 200）。官方 CLI 的形态是块内**只有 4 行**，`Prefer …` 提示行在
 * `</env>` **之后**；写进块内会被判伪造。
 *
 * `ZEN_AGENT_CWD` 默认 `/` 而不是 `process.cwd()`：容器内 cwd 是 `/app`，而实测
 * `/app` + linux 被拒、`/` + linux 通过（同机同时刻对照），故不拿 cwd 当默认值。
 */
const ENV_CWD = process.env.ZEN_AGENT_CWD || "/";
const ENV_PLATFORM = process.env.ZEN_AGENT_PLATFORM || process.platform;
const ENV_BLOCK = [
  "<env>",
  `  Working directory: ${ENV_CWD}`,
  `  Workspace root folder: ${ENV_CWD}`,
  "  Is directory a git repo: no",
  `  Platform: ${ENV_PLATFORM}`,
  "</env>",
  `Prefer ${ENV_CWD} over generic system temporary directories such as /tmp;`
    + " it is pre-created and approved for external access.",
  "When you create a worktree outside the current working directory and intend"
    + " to use it as your primary working directory, consider using `execute` to"
    + " call `tools.opencode.session.move` and make the worktree the session's"
    + " working directory.",
].join("\n");

/**
 * 剥掉正文里自带的 `<env>` 块，以及紧随其后的 `Prefer …` / `When you create
 * a worktree …` 两行（官方 CLI 的尾注位置，跟着块一起换新值）。
 *
 * 老 preamble 文件把 cwd 写死成 `/tmp/opencode/fhome` + `Platform: linux`，
 * 在容器里是假值；上游按真实形态校验，假值直接 429。这里统一剥掉再拼现生成的
 * 块——自定义 `ZEN_AGENT_PREAMBLE_PATH` 同样处理，免得有人改回硬编码。
 */
function stripEnvBlock(text: string): string {
  const start = text.indexOf("<env>");
  if (start < 0) return text.trimEnd();
  const close = text.indexOf("</env>", start);
  if (close < 0) return text.slice(0, start).trimEnd();
  const tail = text.slice(close + "</env>".length)
    .replace(/^\s*Prefer [^\n]*\n?/, "")
    .replace(/^\s*When you create a worktree[^\n]*\n?/, "");
  return `${text.slice(0, start)}${tail}`.trimEnd();
}

const PREAMBLE = [stripEnvBlock(PREAMBLE_FILE), ENV_BLOCK]
  .filter(Boolean).join("\n\n");

const UPSTREAM_CHAT = process.env.ZEN_UPSTREAM_CHAT
  || "https://opencode.ai/inference/openai/v1/chat/completions";
const UPSTREAM_MODELS = process.env.ZEN_UPSTREAM_MODELS
  || "https://opencode.ai/inference/v1/models";
const USER_AGENT = process.env.ZEN_BRIDGE_UA || "opencode/latest/2.1.4/cli";
const PORT = Number(process.env.ZEN_BRIDGE_PORT || 18799);
const HOST = process.env.ZEN_BRIDGE_HOST || "127.0.0.1";
/**
 * 出站代理（可选，`ZEN_BRIDGE_PROXY`，如 `http://127.0.0.1:7897`）。
 *
 * 免费额度按**出口 IP** 分桶：实测同一请求本机直连 429、经代理 200。
 * 本机 IP 跑光后换一个出口即可继续用，故做成配置而不是绑死直连。
 * 传给 Bun 的 `fetch` 用 `proxy` 选项（Bun 内置支持，不需要额外依赖）。
 */
const PROXY = process.env.ZEN_BRIDGE_PROXY || "";
const FETCH_OPTS: { proxy?: string } = PROXY ? { proxy: PROXY } : {};

/** 门禁要求的工具名（可经 `ZEN_BRIDGE_TOOLS` 覆盖，逗号分隔）。 */
const GATE_TOOL_NAMES = (process.env.ZEN_BRIDGE_TOOLS || "bash,glob,grep,read")
  .split(",").map((s) => s.trim()).filter(Boolean);

/** 官方 harness 提示词的开头：已带则不再重复注入。 */
const PREAMBLE_MARKER = "You are an AI agent running in OpenCode";
/** 已注入的判定：必须带够长的一段真 preamble 前缀（不能只匹配开头）。 */
const PREAMBLE_FINGERPRINT = PREAMBLE.slice(0, 120);

function hasPreamble(text: string): boolean {
  if (!text.startsWith(PREAMBLE_MARKER)) return false;
  return text.startsWith(PREAMBLE_FINGERPRINT);
}

/**
 * 去掉调用方可能注入的「精简版」preamble：它以官方开头起头但没有正文，
 * 会被上游判成伪造。只剥掉我们自己的这段，用户真实 system 原样保留。
 */
function stripShallowPreamble(text: string): string {
  if (!text.startsWith(PREAMBLE_MARKER)) return text;
  if (text.startsWith(PREAMBLE_FINGERPRINT)) return text; // 已经是完整的
  const idx = text.indexOf("\n\n");
  return idx >= 0 ? text.slice(idx + 2).trimStart() : "";
}

/**
 * 已带完整 preamble 的正文：把其中的 `<env>` 块换成现生成的。
 *
 * 调用方（如上游就是官方 CLI）可能自带一份 preamble，其中的 cwd / 平台是
 * **它那边**的事实；直接透传会让上游看到与本次请求不符的形态。这里只替换
 * 块本身，正文其余部分一字不动。
 */
function normalizeEnvBlock(text: string): string {
  if (!text.includes("<env>")) return `${text}\n\n${ENV_BLOCK}`;
  return `${stripEnvBlock(text)}\n\n${ENV_BLOCK}`;
}

const SESSION_ALPHABET =
  "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz";
const SESSION_TIME_SHIFT = 0x1000n;
const SESSION_TIME_MASK = (1n << 48n) - 1n;

const TOOL_DESCRIPTIONS: Record<string, string> = {
  bash: "Run a shell command in the workspace",
  glob: "Find files by glob pattern",
  grep: "Search file contents by pattern",
  read: "Read a file from the workspace",
};

/** 会话 id：`ses_` + 12 位时间 hex（按位取反编码）+ 14 位 base62。 */
function mintSessionId(): string {
  const millis = BigInt(Date.now());
  const masked = (~(millis * SESSION_TIME_SHIFT + 1n)) & SESSION_TIME_MASK;
  let hex = "";
  for (let i = 0; i < 6; i++) {
    hex += Number((masked >> BigInt(40 - 8 * i)) & 0xffn).toString(16).padStart(2, "0");
  }
  let tail = "";
  for (const b of crypto.getRandomValues(new Uint8Array(14))) {
    tail += SESSION_ALPHABET[b % 62];
  }
  return `ses_${hex}${tail}`;
}

function randomHex(bytes: number): string {
  let out = "";
  for (const b of crypto.getRandomValues(new Uint8Array(bytes))) {
    out += b.toString(16).padStart(2, "0");
  }
  return out;
}

/**
 * 一次请求的门禁头。
 *
 * `sessionId` 由调用方按对话传入（稳定复用 → 命中上游 prompt cache）；
 * 缺省时新建一个。四个 session 头写同一个值：官方 CLI 就是这么发的，
 * 上游按「四个头是否一致」校验。
 */
function gateHeaders(sessionId?: string): Record<string, string> {
  const session = sessionId || mintSessionId();
  return {
    "content-type": "application/json",
    accept: "application/json, text/event-stream",
    authorization: "Bearer public",
    "user-agent": USER_AGENT,
    "x-opencode-client": "cli",
    "x-opencode-project": randomHex(20),
    "x-opencode-session": session,
    "x-opencode-session-id": session,
    "x-session-affinity": session,
    "x-session-id": session,
  };
}

function gateTool(name: string) {
  return {
    type: "function",
    function: {
      name,
      description: TOOL_DESCRIPTIONS[name] || name,
      parameters: {
        type: "object",
        properties: {
          command: { type: "string" },
          pattern: { type: "string" },
          filePath: { type: "string" },
        },
      },
    },
  };
}

function messageText(message: any): string {
  if (typeof message?.content === "string") return message.content;
  if (Array.isArray(message?.content)) {
    return message.content
      .map((part: any) => (typeof part?.text === "string" ? part.text : ""))
      .filter(Boolean).join("\n\n");
  }
  return "";
}

/**
 * 把 OpenAI 请求体改写成上游接受的 harness 形态。
 *
 * 只补门禁需要的东西：`stream`、preamble、四件套 tools。用户自带的工具与
 * messages 一律保留（顺序、条数、角色都不动），避免破坏多轮与工具语义。
 */
function shapeRequest(raw: any): any {
  const body = { ...(raw || {}) };
  body.stream = true;

  const messages = Array.isArray(body.messages) ? [...body.messages] : [];
  const systemIndex = messages.findIndex((m: any) => m?.role === "system");
  if (systemIndex >= 0) {
    const existing = stripShallowPreamble(messageText(messages[systemIndex]));
    messages[systemIndex] = {
      ...messages[systemIndex],
      content: hasPreamble(existing)
        ? normalizeEnvBlock(existing)
        // 自带 preamble 的正文走 normalizeEnvBlock；其余正文也要先剥 env 块：
        // Python 侧 `ZEN_CLIENT_PROFILE=v2` 会自己注入一份 `<env>Working
        // directory: /</env>`，不剥就会拼出两个块（一个在 PREAMBLE 末尾、
        // 一个在正文里），上游按第一个校验，白留一份假值。
        : (existing
          ? `${PREAMBLE}\n\n${stripEnvBlock(existing)}`
          : PREAMBLE),
    };
  } else if (PREAMBLE) {
    messages.unshift({ role: "system", content: PREAMBLE });
  }
  body.messages = messages;

  const tools = Array.isArray(body.tools) ? [...body.tools] : [];
  const present = new Set(tools.map((t: any) => t?.function?.name));
  for (const name of GATE_TOOL_NAMES) {
    if (!present.has(name)) tools.push(gateTool(name));
  }
  if (tools.length) body.tools = tools;
  return body;
}

/** 免费模型：`-free` 后缀或零价，且 `type` 为 chat（缺失按 chat 处理）。 */
function isFreeModel(model: any): boolean {
  if (!model || typeof model.id !== "string") return false;
  if (model.type && model.type !== "chat") return false;
  if (model.id.toLowerCase().endsWith("-free")) return true;
  return model.cost?.text?.input?.price === 0;
}

/**
 * 免费模型清单。
 *
 * **原样保留 `type` / `cost` / `name`**：下游 coding2api 的 zen 客户端会按
 * 「`type=chat` 且（`-free` 后缀或零价）」再过滤一次，并优先用上游 `name`
 * 做展示名。这里只裁剪字段的话，零价无后缀的 `big-pickle` 会被误判成付费
 * 而在下游消失。
 */
function toModelList(payload: any) {
  const items = Array.isArray(payload?.data) ? payload.data : [];
  return {
    object: "list",
    data: items.filter(isFreeModel).map((m: any) => ({
      id: m.id,
      object: "model",
      created: Number(m.created) || 0,
      owned_by: "opencode",
      ...(m.name ? { name: m.name } : {}),
      ...(m.type ? { type: m.type } : {}),
      ...(m.cost ? { cost: m.cost } : {}),
    })),
  };
}

/**
 * 判断入站是否真要按**付费档**透传。
 *
 * 只有显式开启 `ZEN_BRIDGE_PASSTHROUGH_KEY=1` 才透传上游 Key。默认关：
 * 本仓的匿名免费凭证历史上可能残留一把失效的 `oc_sk_`（付费档遗留），
 * 若原样透传就会被上游判 `Invalid credential` 并把整条渠道判死，而实际
 * 免费模型本来不需要任何 Key。宁可忽略它，也不要因一把死 key 连累免费层。
 */
function upstreamAuth(authorization: string | null): string | null {
  if (process.env.ZEN_BRIDGE_PASSTHROUGH_KEY !== "1") return null;
  if (!authorization) return null;
  const value = authorization.trim();
  if (!/^Bearer\s+/i.test(value)) return null;
  const token = value.replace(/^Bearer\s+/i, "");
  if (!token || token === "public") return null;
  return value;
}

function jsonError(status: number, message: string) {
  return Response.json(
    { error: { message, type: "api_error", code: status } },
    { status },
  );
}

const server = Bun.serve({
  hostname: HOST,
  port: PORT,
  idleTimeout: 255,
  async fetch(request) {
    const url = new URL(request.url);

    if (url.pathname === "/healthz") {
      return new Response("ok");
    }

    if (url.pathname === "/v1/models" && request.method === "GET") {
      const response = await fetch(UPSTREAM_MODELS, {
        headers: gateHeaders(),
        signal: AbortSignal.timeout(30_000),
        ...FETCH_OPTS,
      });
      if (!response.ok) {
        return jsonError(502, `upstream models ${response.status}`);
      }
      return Response.json(toModelList(await response.json()));
    }

    if (url.pathname === "/v1/chat/completions" && request.method === "POST") {
      let raw: any;
      try {
        raw = await request.json();
      } catch {
        return jsonError(400, "invalid JSON body");
      }
      const paid = upstreamAuth(request.headers.get("authorization"));
      const body = paid ? raw : shapeRequest(raw);
      const session = paid
        ? undefined
        : (request.headers.get("x-opencode-session") || undefined);
      const headers = gateHeaders(session);
      if (paid) headers.authorization = paid;

      const response = await fetch(UPSTREAM_CHAT, {
        method: "POST",
        headers,
        body: JSON.stringify(body),
        ...FETCH_OPTS,
      });
      // **不缓冲**：SSE 边收边转，避免长回答把侧车内存与首字延迟一起放大。
      return new Response(response.body, {
        status: response.status,
        headers: {
          "content-type": response.headers.get("content-type") || "text/event-stream",
          "cache-control": "no-cache",
          "x-upstream-status": String(response.status),
        },
      });
    }

    return new Response("not found", { status: 404 });
  },
});

console.log(`zen bridge listening on http://${server.hostname}:${server.port}`);
if (PROXY) console.log(`zen bridge egress proxy: ${PROXY}`);
else console.log("zen bridge egress: direct (no proxy)");

/**
 * 优雅收尾：`docker stop` / 看守循环结束时先关监听再退出，不留残留进程。
 *
 * 没有这段时 Bun 收到 SIGTERM 直接死，正在透传的 SSE 被硬切断；3 秒兜底：
 * `server.stop()` 卡住（还有长连接）也必须以 0 退出，否则看守循环把它当崩溃
 * 重启，容器停机变成「关不掉」。
 */
for (const signal of ["SIGTERM", "SIGINT"] as const) {
  process.on(signal, () => {
    console.log(`zen bridge received ${signal}, closing listener`);
    const force = setTimeout(() => process.exit(0), 3000);
    server.stop(true).then(() => {
      clearTimeout(force);
      process.exit(0);
    });
  });
}
