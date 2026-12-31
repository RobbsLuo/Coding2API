# Coding2API

[![CI](https://github.com/RobbsLuo/Coding2API/actions/workflows/ci.yml/badge.svg)](https://github.com/RobbsLuo/Coding2API/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/RobbsLuo/Coding2API)](https://github.com/RobbsLuo/Coding2API/releases)
[![License: MIT](https://img.shields.io/github/license/RobbsLuo/Coding2API)](LICENSE)
[![Image](https://img.shields.io/badge/image-ghcr.io%2Frobbsluo%2Fcoding2api-blue)](https://github.com/RobbsLuo/Coding2API/pkgs/container/coding2api)

Built-in channels (see `KNOWN_PROVIDERS`, `generic` excluded) — **CodeBuddy / WorkBuddy Code** (China + international, two separate channels; provider ids stay `codebuddy` / `codebuddy_intl`), **TRAE SOLO**, **OpenCode Zen**, **OpenCode Go**, **Kilo**, **Qoder**, **CodeArts**, **OfficeAce**, **Raccoon**, **Lingxi**, **GitHub Copilot**, **Qwen Code**, **MiniMax Code**, **Kiro** — plus an optional **generic OpenAI-compatible upstream**, exposed as an OpenAI-compatible API: shared credential pool, unified model names, automatic scheduling, per-user usage accounting.

> [!WARNING]
> Reverse-engineered endpoints, for study and research only, no security audit. Public deployment needs a reverse proxy + auth + IP allowlist.

## Features

- **Multi-protocol outbound**: `/v1/chat/completions` (stream / non-stream), `/v1/completions`, `/v1/responses` (Codex CLI), `/v1/messages` (Claude Code), `/v1beta/models/{m}:{generateContent,streamGenerateContent}` (Gemini SDK), `/v1beta/openai/models` (model listing when the Gemini SDK is pointed at the OpenAI-compatible base URL), `/v1/embeddings`, `/v1/models`, `/codex/models` (Codex-native model catalog), `/v1/user/balance`, built-in retrieval `/v1/tools/search` + `/v1/fetch` (plus `/v1/alpha/search` in the Codex CLI Alpha Search shape). **Unified scheduling**: flat names pick a credential by health, `model@channel` forces one. Order: free channels → fewest in-flight → expiring quota (36h primary window, ties broken by 7 days) → health / tiered cooldown → stable by id. Credential **weight** (`-1000..1000`) only reorders within the same health tier; catalog `x0` entries are calibrated by real charges from the last 24h. Model-level rate limits avoid only that model; multi-turn conversations stick to one credential.
- **Pool and roles**: admin-maintained, shared by all users, encrypted with `APP_SECRET`; device-code / OAuth login, multi-account switching, quota probing, check-in, token pre-refresh. Three roles `admin` / `operator` / `viewer`, one-time activation, forced first-login password change, role change / disable revokes sessions immediately, logins and writes audited. **Model list loaded from credentials**: only channels with a usable credential appear, no ghost models; the catalog is snapshotted to disk and ready on restart. **Privacy-preserving stats**: no conversations stored; 45 days of detail (default `RETENTION_DAYS`, hot-updatable), permanent hourly rollups; views by user / channel / model / credential; cost estimated from OpenRouter list prices; live detail via SSE. Monthly billing (`operator` and up) aggregates requests, tokens and cost per user / key, with CSV / JSONL export and an audit entry.
- **Reliability**: missing tool-call `id` backfilled by index; leaked DeepSeek DSML read back into structured calls; malformed `arguments` fail closed; `11134` provider overload is queued (no penalty); a retryable error before the first byte reopens the **same** credential once (keeps the prefix cache) before cooling and rotating; content-shape rejections fail fast instead of burning the whole pool (`11101` + `unsupported content type`, CodeArts `81011` refusal, CodeArts images over 9.5 MiB base64); exhausted pool returns 503 with `Retry-After` and a pool breakdown (`total=25 cooling=20 …`). **Growth center** (CodeBuddy / WorkBuddy Code only): claim gifts, dispatch Buddy, claim task rewards, make up missed logins, exchange streaks, open blind boxes; `GROWTH_IRREVERSIBLE_ACTIONS=false` disables irreversible actions, enterprise accounts are skipped. **Hardening & ops**: login rate limiting, CSRF, body size limits, host allowlist; egress IP stickiness (`CREDENTIAL_PROXY_POOL`); optional outbound redaction (`PRIVACY_RULES`); upstream status aggregation (explains, never schedules); sidebar badges; Prometheus `/metrics`; tables become cards below 768px (same DOM).

Protocol layer (private envelopes, signing, gate spoofing) lives in [`TECHNICAL.md`](TECHNICAL.md).

## Screenshots

Admin console (captured locally, accounts / IPs redacted):

| Credentials: pool overview grouped by channel | Usage: requests / tokens / cost |
|---|---|
| ![Credentials](assets/screenshots/credentials.webp) | ![Usage](assets/screenshots/stats.webp) |
| **Playground: model × channel and multiplier** | **Model list: OpenRouter list prices and capability scores** |
| ![Playground](assets/screenshots/playground.webp) | ![Models](assets/screenshots/models.webp) |
| **Upstream status: upstream fault vs. our problem** | **API keys: client setup and quotas** |
| ![Upstream](assets/screenshots/upstream.webp) | ![API keys](assets/screenshots/apikeys.webp) |
| **Users: three roles, one-time activation** | **Audit log: every login attempt** |
| ![Users](assets/screenshots/users.webp) | ![Audit](assets/screenshots/audit.webp) |

Tasks & settings (110 hot-reloadable items, DB overrides beat `.env`), server logs and alerts: `assets/screenshots/{settings,logs,alerts}.webp`.

## Quick start

Requires **Linux or macOS** (Windows: WSL2 / Docker, see "Deployment notes"), Python 3.12+, [uv](https://docs.astral.sh/uv/), Node.js 24+, pnpm 10+ (frontend build only).

```bash
uv sync
uv run python scripts/create_user.py admin --role admin --init   # first admin (--init creates the DB; omit on an existing one)
cd web && pnpm install && pnpm build && cd ..
APP_SECRET="pick-your-own-random-string" uv run python -m src.main
```

Open <http://127.0.0.1:8000> and sign in; add people from the *Users* page.

> Use `python -m src.main`, not `uvicorn src.main:build_app`: the former reads `HOST`/`PORT` from `.env` and holds the single-instance lock (`data/.instance.lock`). Only one process per `DATA_DIR`; a second one prints "another instance is using data (PID xxx)" and exits.

`scripts/create_user.py` writes SQLite directly (`--db` or `DATA_DIR`, default `data/coding2api.sqlite3`); legacy `secrets/users.txt` is imported once at startup without overwriting existing users.

Docker:

```bash
cat > .env <<'EOF'
APP_SECRET=pick-your-own-random-string
PUBLIC_BASE_URL=http://127.0.0.1:8000
EOF
docker compose up -d --build
docker compose exec coding2api python scripts/create_user.py admin --role admin
```

> **macOS / Docker users**: `docker-compose.yml` puts data in the **named volume `coding2api-data`** (the VM's local ext4) by default. **Do not switch it back to a `./data:/app/data` bind mount** — SQLite on macOS's virtiofs shared mount corrupts the database (repeated `database disk image is malformed`; worst case the main DB header is zeroed out). See "Deployment notes".

Pull the image: `docker compose pull` (or `docker pull ghcr.io/robbsluo/coding2api:v0.18.3`). The image ships both `linux/amd64` and `linux/arm64` layers, so Apple Silicon pulls native arm64 (no Rosetta). Pushing a `v*` tag to main runs `.github/workflows/publish.yml` → publishes `<tag>` + `:latest`. For https on a VPS with a public IP see "[Public deployment](#public-deployment-docker--caddy-automatic-https)".

## Users and roles

Accounts live in the SQLite `users` table; the *Users* page (admin only) manages them.

| Role | Can do |
|---|---|
| `admin` | Users, tasks & settings, credential read/write, all stats, audit log, server logs, upstream status, model list |
| `operator` | Credential read/write (import / delete / enable / check-in / growth / switch account), all stats, upstream status, model list |
| `viewer` | Read-only: dashboard, credential list, stats, Playground |

Monthly billing has the same `operator` gate (pool-level data; `viewer` only sees their own usage).

- **Adding users**: username + role → one-time activation link (24h, shown once); the user opens `/activate` and sets a password. No initial password; resets work the same way. **Role change / disable**: revokes all session cookies for that account immediately. Disable is the reversible default "delete" (usage stays attributed); hard delete is CLI-only. **Self-service password change**: user menu → *Change password*. **Anti-lockout**: you cannot disable or demote the last active admin, nor demote or disable yourself.

CLI fallback (no web / all admins lost):

```bash
uv run python scripts/create_user.py alice --role admin   # prompts for password
uv run python scripts/create_user.py --list
uv run python scripts/create_user.py alice --delete --force   # hard delete, irreversible
echo "$PASSWORD" | uv run python scripts/create_user.py alice --role admin --password-stdin
uv run python scripts/create_user.py alice --role admin --init   # create the DB when it does not exist yet (refuses without --init)
```

`ADMIN_USERNAMES` and `secrets/users.txt` only apply during bootstrap (while no active admin exists); after that roles come from the DB only.

## Audit and server logs

- **Audit** (`/audit`, admin only): logins (success and failure) plus write operations, filterable by actor / action and paginated. Each entry: time / actor / action / object / note / source IP. **No plaintext passwords or tokens** (activation tokens are stored as SHA-256). Retained 45 days (`RETENTION_DAYS`). **Server logs** (`/logs`, admin only): live in-process log stream. `GET /api/logs` returns the last N lines, `GET /api/logs/stream` is SSE (replay then live); level filter, keyword filter, follow, pause, clear. **No write endpoint**.
  - **Redaction is mandatory**: every line passes an allowlist before leaving the process; lines matching `token` / `secret` / `authorization` / `cookie` / `password` / `api_key`, `sk-…` patterns or `Bearer <value>` are dropped entirely.
  - In-memory buffer `LOG_BUFFER_LINES` (default 500, hot-reloadable, `0` disables the page); **persistence** `LOG_PERSIST_LINES` (default 2000, hot-reloadable) writes a second copy into the SQLite `log_events` ring table, so logs survive restarts and support `?request_id=`, `?since=<epoch>`, `?level=ERROR`. Trimmed by line count, not time. Write failures warn once and never propagate. Lines are capped at 4000 chars and carry `seq` / time / level / logger / `request_id`. Click the trailing `#8hexchars` to filter by that request id (every retry / cooldown / fallback of one request shares it); you can also paste the `X-Request-ID` response header into the keyword box. Max 4 subscribers, excess gets 429.

## Usage

1. Add credentials on *Credentials*:
   - **CodeBuddy / WorkBuddy Code** (incl. international): device-code login, or paste `{"token":"..."}`.
   - **TRAE**: paste credential JSON (`accessToken`/`uid`/`refreshToken`) or the callback link (`apiHost` must be an official host).
   - **Qoder / CodeArts**: device code / OAuth2 authorization-code login (for CodeArts, paste the unreachable local callback link back into the page).
   - **OfficeAce**: click *Sign in to OfficeAce*, Huawei Cloud authorization (callback handled in the cloud).
   - **GitHub Copilot / Qwen Code**: device-code login (click *Sign in* and authorize in the browser); manual `{"github_token":"gho_…"}` / `{"access_token":"…"}` imports also work.
   - **Raccoon / Lingxi**: no login button; paste a web session credential (`{"access_token":"<xhx_token>"}` for Raccoon, a full cookie or bare `wps_sid` for Lingxi).
   - **Generic paste**: the *JSON import* box accepts a full cookie header or DevTools → Network → right-click request → **Copy as cURL (bash)** (works with HttpOnly cookies). Distinctive markers (`wps_sid` / `xhx_token` / TRAE fields / AK·SK) auto-detect the channel, and the choice is remembered.
   - **OpenCode Zen / Kilo**: nothing to add; a virtual credential appears at startup (restore from the same panel if deleted).
2. Create an `sk-...` key on *API keys* (plaintext shown once).
3. Call it:

```bash
curl http://127.0.0.1:8000/v1/chat/completions \
  -H "Authorization: Bearer sk-your-key" \
  -H "Content-Type: application/json" \
  -d '{"model":"glm-5.2","messages":[{"role":"user","content":"hello"}]}'
```

`model@channel` forces an upstream (`glm-5.2@trae`, `mimo-v2.5-free@zen`); omit it to auto-select. Any OpenAI-compatible client works (Base URL `http://127.0.0.1:8000/v1`). *Playground* uses your login session, no API key needed.

### Embeddings (`POST /v1/embeddings`)

```bash
curl http://127.0.0.1:8000/v1/embeddings \
  -H "Authorization: Bearer sk-your-key" \
  -H "Content-Type: application/json" \
  -d '{"model":"text-embedding-3-small","input":["first","second"]}'
```

- `input` accepts a single string or an array of strings (a single string is normalized to an array at the edge); the response is `object=list` + `data[{index, embedding}]` + `usage.prompt_tokens`, same shape as OpenAI Embeddings. **Language**: error and notice responses follow the request's `Accept-Language` (`en*` English, default and `zh*` Chinese); codes and HTTP statuses are identical in both. The admin UI sends the current interface language. Upstream raw error bodies and user-defined names (username / credential name / model name) are never translated. The top bar toggles Chinese / English across **every** admin page (overview, credentials, stats, logs, backups, upstream status, tasks & settings, users, audit, alerts, billing, model list, Playground) — headers, buttons, tabs, table headers, filters, empty states, validation messages and chart legends all go through `t()` / `tr()`, and a unit test scans the sources so nothing slips back to hardcoded Chinese. Finite backend enums (task names, group names, health states, upstream levels, audit actions) are translated by a frontend dictionary and unknown values are shown verbatim; backend-provided setting names and descriptions (the `label` / `description` of `/api/settings`) are passed through as the protocol sends them, so they stay Chinese in the English UI.
- `encoding_format` (`float` | `base64` — base64 is encoded gateway-side: always fetched as float from upstream, then converted to little-endian float32 base64, so it does not depend on upstream support), `dimensions` and `user` are forwarded; `stream=true` → 400 `invalid_request`, and any other `encoding_format` value → 400 with the accepted values named in the error message.
- An unknown model (bad channel suffix, absent from the catalog, or rejected by the upstream) → 404 `model_not_found`, same contract as `GET /v1/models/{id}`; upstream 429 / 5xx map exactly like the chat endpoints (429 rate limit, 503 with `Retry-After`), and no path ever leaks a bare 500 stack. Auth, key / user quota layers, rate limiting, the credential pool and health scheduling, `model@channel` forcing and key→channel binding are all shared with the chat endpoints. One call counts as exactly one request per user / channel / model with tokens and list-price cost recorded; **inputs and vectors are never persisted**, and it takes no part in conversation affinity or response caching.
- Only channels that **declare the vector capability** are candidates: it is the explicit `Provider.supports_embeddings` marker (default `False`; currently only Zen and Generic, including its extra instances, set it to `True`), **not** "does the channel happen to have a `create_embeddings` method" — adding a stub to a channel no longer silently makes it routable. An undeclared channel (TRAE / Kilo / CodeBuddy / CodeArts / Qoder / Lingxi / OfficeAce / Raccoon / Copilot / Qwen Code / MiniMax Code) always answers 404 `model_not_found` (`not available for embeddings`) even when the model lives on it, instead of firing the chat endpoint at an embedding model; their embedding models are not listed either, so there are no "listed but always 404" entries. Zen's **anonymous free tier** does not list embeddings either (the upstream vector endpoint answers 401 without a key) — put an `api_key` in the credential to use the paid tier. Generic infers vector models from the upstream `type` or an id containing `embed` / `bge` / `m3e`, and lists them with `type=embedding`. Images / audio / rerank / video / realtime are explicitly out of scope (see the PROPOSAL non-goals).

### Three model-name fields

1. **Raw id**: the key the channel actually sends, never rewritten (Qoder `kmodel_latest` = TRAE `kimi-k3-1`; Kilo may carry `kilo-auto/free`).
2. **Normalized key**: free-tier markers (`-free` / `free` path segment) and namespace prefixes (incl. Raccoon's `sn-`) stripped, then slugified. The list merges models by it.
3. **Display name**: human-readable (`LongCat 2.5 Preview`); used when upstream provides one, otherwise derived from the raw id with official brand casing.

`GET /v1/models` returns normalized keys as `id`; forwarding maps back to the raw id, visible as `by_provider.{channel}.raw_id`. **All three forms are requestable**; duplicates within one channel fall back to the raw id. Channels whose upstream exposes only snapshot-dated ids (CodeArts `deepseek-v4.1-flash-1017`) collapse the display name to the generic one at discovery time: the list shows a single `deepseek-v4.1-flash`, while forwarding still sends the snapshot id. Embedding entries additionally carry `type: "embedding"` (chat entries omit the field, so their historical shape is byte-identical), letting RAG clients filter for vector models. Entries may carry `cost {input, output, cache_read}` (USD per million tokens) and `reasoning_efforts`.

- **Custom aliases** (`MODEL_ALIASES`, hot-reloadable): `alias=model@channel;alias2=model`, `@channel` optional. One shared table for listing and routing; entries carry `custom_alias: true`; collisions / missing targets / channels that don't hold the model are skipped with an ERROR. No alias chains. **Single-model lookup** (`GET /v1/models/{id}`): accepts all three forms plus aliases, case-insensitive. Missing or not in the key allowlist → 404 (`model_not_found`) without leaking the pool. Both models routes accept `x-api-key` and `Authorization: Bearer`. **Codex model catalog** (`GET /codex/models`): returns the `{"models":[ModelInfo...]}` shape Codex Desktop's `model_catalog_url` expects (not `/v1/models`'s `{object:list,data}`), backed by the same data/auth/allowlist/channel filtering/cache refresh as `/v1/models`; chat models only (`type=embedding` skipped); when `?client_version=` is missing/dirty or below 0.138.0, reasoning levels are restricted to the universal set `{none,minimal,low,medium,high,xhigh}`, newer clients keep custom levels such as `max`. **`n` must be 1**, otherwise 400. **`logprobs` is not forwarded and is always `null`**: every choice (streaming chunk and non-streaming response) carries the `logprobs` key with value `null`, purely to match the OpenAI schema; inbound `logprobs` / `top_logprobs` are accepted and ignored (no 400, no probability computation).

### Streaming details

- **Usage tail frame**: after the finish chunk and before `data: [DONE]`, one `choices: []` frame carries usage; omitted if upstream reported none, unreported fields are `null`. The terminal frame is **deferred until upstream EOF** in all three translators (chat / Anthropic / Responses), so a `… → finish → usage-only chunk` sequence no longer loses the usage frame. **Reasoning tokens**: the client must send `reasoning_effort`; CodeBuddy / WorkBuddy Code defaults to `medium` (otherwise thinking lands in the body), explicit values pass through. **Same-credential reopen before the first byte**: when nothing has been written to the client yet and the failure is a safely retryable one (first-event timeout, `SOFT` / `NETWORK`), the engine reopens the **same** credential once — same model, no cooldown, no rotation, no failure row — to keep the upstream prefix cache. Only if that also fails does it cool and rotate. One budget per chain entry (`reopen_retried`); idle timeouts after frames, `DEAD`, content refusals and queued requests are unchanged.
- **Deferred headers**: the stream does not send 200 immediately but waits for the first upstream frame (5s grace, `api/streaming.STREAM_START_GRACE_SECONDS`). A **request-level error** first frame (11128 content guard, 11115 context overflow, 11133 image/tools shape rejected, 11135 bad image, 11129 tool schema, 4001 model not on that upstream) returns a real **400 JSON** (`invalid_request`); no frame within the grace window → 200 as before (the pending read is not cancelled); errors after the first frame keep `200 + error frame`. CodeBuddy `11101` is split by wording: `unsupported content type` is an unsupported content part → `INVALID` (skip the channel, no cooldown, final 400) instead of rotating the whole pool into a 503, while `Unmarshal chat params failed` stays a request-level rotation. **Stream timeouts (off by default)**: `STREAM_FIRST_EVENT_TIMEOUT_SECONDS` (before any frame, retry another credential, recorded as `upstream_first_event_timeout`, heartbeats do not reset the timer) `STREAM_IDLE_TIMEOUT_SECONDS` (after frames, disconnect without switching), and `MODEL_IDLE_TIMEOUT_SECONDS` (JSON object overriding the idle timeout per `model` / `model|effort`, `model|effort` wins, unmatched falls back to the global value). Off by default on purpose: slow-context first tokens measured at 40–71s; enable per deployment (60 / 300 recommended).

### Playground

- Optional `temperature` / `max_tokens` / `reasoning_effort`; **empty means the key is not sent**. Bounds match the backend (`temperature` ≤ 1000, `max_tokens` ≤ 4,000,000). **Image input**: paste or pick files (≤4MB each, up to 4). With attachments `messages[0].content` becomes an OpenAI multimodal block array; without them it stays a plain string (byte-identical request). Unsupported models are rejected upstream (CodeArts maps to `model_capability`, no penalty).

## Channels

> Channel coverage versus one-api / new-api / LiteLLM / claude-code-router, candidate priorities and the "not this round" list live in [PROPOSAL.md §8](PROPOSAL.md) (Chinese). Verdict: the gap is overseas / IDE subscriptions — `qwen_code` (Qwen Code Subscription OAuth) and `copilot` (GitHub Copilot) are integrated; Cursor and Windsurf are not taken.

> CodeBuddy / WorkBuddy Code (incl. international) / TRAE / Qoder / CodeArts / OfficeAce / Raccoon / Lingxi / Copilot / Qwen Code / MiniMax Code need credentials; **Zen and Kilo are credential-free free tiers** — a single virtual row in the pool (scheduling / cooldown / stats as usual), quota column "free tier (no quota API)", health always "no probe". Deleting the row resurrects it on restart; to disable permanently use *Pause*.

### CodeBuddy / WorkBuddy Code China (`codebuddy`)

[copilot.tencent.com](https://copilot.tencent.com), real account required, device-code login (or paste `{"token":"..."}`). The vendor renamed the product to **WorkBuddy Code** (announced 2026-12-14, 5.0 shipped 2026-12-15); the provider id stays `codebuddy`, and outbound identity headers now claim CLI `2.190.0` (`CODEBUDDY_CLI_VERSION`, `2.107.0` works as a rollback). Upstream `POST /v2/chat/completions` is **streaming only**; built-in retrieval (`/v1/tools/search` + `/v1/fetch`) is implemented for the CodeBuddy channels (China + international) only; growth center is this channel only. Check-in, quota probing, activity reporting and token pre-refresh are all enabled. Error-code mapping (`11128` content guard, `11140` account risk, `6004` / `11102` / `11158` / `14401` model-level, `11115` context overflow …) is in [TECHNICAL.md §5.9](TECHNICAL.md).

### CodeBuddy / WorkBuddy Code international (`codebuddy_intl`)

[www.codebuddy.ai](https://www.codebuddy.ai), same protocol as the China site but a separate account system → separate channel; the provider id stays `codebuddy_intl`. Login is the same (device code). Not merged because `CODEBUDDY_API_ENDPOINT` is a single process-wide value: switching would send existing China credentials to the international site. **The allowlists deliberately exclude each other** (pointing at the China host fails at startup). Outbound CLI version is `2.190.0` (`CODEBUDDY_INTL_CLI_VERSION`). Capability differences: chat, model list, quota probing, refresh, activity reporting and check-in are enabled (upstream 5.12.5 measured `checkin-activity-status` → `active: true`, `daily-checkin` → `credit: 25`, re-verified 2026-12-17; credits always come from the upstream `credit` value); **growth center is not**. Model list is probed per plan (`11158` / `11102` / `14401` dropped, `429` / 5xx / timeouts kept, cached per account for 6 hours). Models shared by both sites appear once in `/v1/models` attached to both channels; genuinely distinct ones (`-x` / `-sg`) get their own entry.

### OpenCode Zen (`zen`)

[opencode.ai](https://opencode.ai) free models, no login. The catalog is a **multi-modal directory** (chat / decision / embedding / image / video / realtime / transcription) → keep `type=chat` (`type=embedding` feeds the vector endpoint); "free" is the union of the `-free` suffix **or** zero price (on 2026-12-01: 10 suffixed + 11 zero-priced, and `big-pickle` is zero-priced without a suffix); display names prefer the upstream `name`. **Probing is off by default** (`ZEN_PROBE_ENABLED=false`): it really runs inference once per free model and burns free quota per request, so turning it on drains the quota and makes real chats hit a permanent 429; when the catalog carries `type` / `cost`, judge from the directory.

- **Stable session**: every request carries `x-opencode-session` derived from the conversation identity (`conversation_id` / `conversationId` / `prompt_cache_key` / session headers → hashed into 14 base62 chars, time prefix bucketed to 5 minutes), so upstream prompt caching can hit; without any hint it falls back to a fresh id per request. **Free-tier gate**: upstream expects an official-client shape (UA, session headers, `stream:true`, gate tools); the service satisfies it automatically and filters real calls out of the injected stub tools. The gate is a moving target, all configurable: `ZEN_USER_AGENT` / `ZEN_API_ROOT` / `ZEN_MODELS_ROOT` / `ZEN_GATE_TOOLS` / `ZEN_CLIENT_PROFILE` (`legacy` default / `v2`).
- **The free tier must go through the Bun bridge** (`ZEN_BRIDGE_URL`, default `http://127.0.0.1:18799`; the image starts `bridge/zen/bridge.ts` with the container): measured 2026-12-01, upstream buckets the free tier by **outbound TLS/HTTP stack fingerprint** — same body / header / IP, Bun fetch returns 200 while Python (OpenSSL) hits a permanent `429 FreeUsageLimitError`. The bridge supplies the official harness shape (`stream:true`, `You are an AI agent running in OpenCode` preamble, the `bash/glob/grep/read` tool set, session headers); `v2` mirrors the official 2.x header set (four session copies, `x-opencode-client/project`, `b3`/`traceparent`) and injects an `<env>` block. When 2.x splits endpoints set `ZEN_API_ROOT=/inference/openai/v1` + `ZEN_MODELS_ROOT=/inference/v1`.
- **Paid tier (Console credits + API key)**: store `{"api_key": "oc_sk_…"}` (the "Zen API Key" field, or the same key in a batch import) to switch to the paid tier — chat goes to `/inference/openai/v1` with `Bearer <key>`, no gate tools / `<env>` injection; the model list comes from `/inference/v1` with `-free` and zero-priced models stripped (both still return 429 with a key, and that 429 is account-scoped, so it would cool down the paid credential too), no per-model probing. `401` splits by body: anonymous `Missing API key` → `INVALID` (only this model needs a paid key), paid `Invalid credential` → `DEAD`. `usage.cost` is mapped into `credit`, and `opencode.estimated` sets the `≈` marker. zen is a **single-slot** channel: importing a key updates the existing virtual row and clears stale cooldowns, never adding a second row that out-competes the anonymous one; leaving the key empty keeps the anonymous free tier.

> Measured 2026-12-01: `/zen/v1/*` and `/inference/*` are the **same gateway** (identical model ids, identical 401 for a bogus key, identical 429 for free models), `/zen/v1` is only an alias root; while the anonymous quota is exhausted, `429 FreeUsageLimitError` is returned before identity checks, so gate spoofing is not the current bottleneck. See `docs/zen-console-scan-2026-12-01.md`.

### OpenCode Go (`opencode_go`)

The $10 Go subscription of [opencode.ai](https://opencode.ai) — the same vendor as `zen` but a **different plan**: base `/inference/go`, auth `Bearer <Go key>` plus `x-opencode-session`, and its own model directory (35 entries on 2026-12-01, each with a `go` field). Hence a separate channel with its own credential pool, stats key and client — `zen`'s client is not reused. Store `{"api_key": "sk-…"}`.

- **Three protocols, one chosen for egress** (`OPENCODE_GO_PROTOCOL`, default `openai`): `/openai/v1/chat/completions`, `/anthropic/v1/messages`, `/google/v1beta/models/<m>:streamGenerateContent`. One Go key works for all three; the service translates the internal chat payload into that family (Anthropic gets a top-level `system`, Gemini gets `contents` + `generationConfig`) and folds the response back into neutral events, so **the four outbound endpoints are unchanged**. **`x-opencode-session` is a hard gate**: omitting it returns `400 MissingSessionID` (measured without a key too — the check runs before auth). Every request carries it; a conversation derives a stable value from session hints so upstream prompt caching can hit.
- **Classification follows a real key**: `401` → `DEAD` (revoked key / expired plan), `403` → `RESTRICTED`, `400/404/422` → `INVALID` (model not in the Go directory), `402` → `CREDIT`, `429` → `SOFT` (with `Retry-After` honoured). Deliberately the opposite of zen's free-tier `401 → INVALID`. **The model directory is the Go endpoint only** (`/inference/go/v1/models`); no static Go-vs-metered diff is kept, and non-chat entries are skipped. **Quota probe** reads `GET /inference/go/v1/usage`: three windows `rolling` / `weekly` / `monthly`, each a 0-100 used percentage plus `resetsAt`; the tightest window's remainder is the reported balance and the earliest reset feeds "expiring first" ordering. A non-2xx response, a missing window or an out-of-range value makes `probe_quota` report **unknown** (`probe_failed`), never "exhausted". The endpoint shape comes from the official Console docs and is **not yet verified against a real Go key**.

### Kilo (`kilo`)

[Kilo](https://kilo.ai) (`api.kilo.ai/api/gateway`) free models, no login. Standard OpenAI protocol; every `/models` entry carries `isFree` → filtered directly, **no probing** (saves quota). Gateway limit is roughly 200 requests/hour/IP; upstream 429 and 502/503/504 are model-level → only that model cools down.

### Qoder (`qoder`)

[Qoder](https://qoder.com), real account required: *Sign in to Qoder* uses device-code authorization. Upstream speaks a private COSY protocol → this service signs and unwraps it; outbound is still standard OpenAI.

- **Quota & check-in**: `/api/v2/quota/usage`; check-in is campaign-based via `/sash/api/v1/me/campaigns` (accumulating credits), legacy `daily-check-in` only as fallback. **Campaigns refresh daily at 10:00 (UTC+8)**, claimed credits valid 30 days. The check-in endpoints are shape-identical across regions (`/sash/api/v1/me/campaigns` and `.../claim`); the host follows the **credential's region** (its realm, or the domain when realm is absent): CN credentials hit `openapi.qoder.com.cn`, intl credentials hit `openapi.qoder.sh`, and the international site's daily 100 Credits claim runs the same flow. A missing/unknown region falls back to the China host. **Per-package expiry (web cookie)**: `/api/v2/quota/usage` only gives two bucket totals (its top-level `expiresAt` is the period-reset sentinel `9999-12-31`). The account page's `GET {website}/api/v2/me/usages/big_model_credits` exposes per-package `expires_at` but only accepts a web session (device tokens get 401). Paste it via *More → Web cookie* and probing switches to the web API: packages expand individually and expiry feeds "expiring first" ordering. The cookie is encrypted, never echoed, excluded from exports; on 401 it silently falls back to the summary view.
- **Endpoints**: China by default (`openapi.qoder.com.cn` + `gateway.qoder.com.cn`). Business endpoints follow the **credential's region**; `QODER_API_ENDPOINT` is only the fallback host for credentials that declare no region (legacy rows / manual setup) and cannot reroute CN credentials to the international site. Same for inference: set `QODER_GATEWAY_ENDPOINT=https://api1.qoder.sh` for the international gateway. `QODER_ALLOWED_ENDPOINTS` already ships both regions' hosts. **Error semantics**: node faults wrapped as 400 (`[FAIL]node:…`) cool only that model; `body:"null"` keep-alive frames are skipped; "queued" arrives as 403 with the marker hidden in a serialized string → wait the named seconds, reopen on the same credential, and write that wait as a short credential cooldown (`cooling_kind=queue`) so concurrent requests stop selecting it; "daily billing count exhausted" (403 `code 110`) is a quota error cooling until 04:00 next day, not a hard disable.

### CodeArts (`codearts`)

[Huawei Cloud CodeArts](https://codearts.huaweicloud.com), real account required: *Sign in to CodeArts* → the browser lands on an unreachable local address → paste the **whole link** back to exchange for STS credentials (AK/SK + security_token + refresh_token + DPoP key), encrypted at rest.

- **Rigid refresh**: refresh_token is bound to `client_id=codearts-agent` and the DPoP key, single-use; the new refresh_token must be written back. The pre-refresh task does this (DPoP ES256/P-256), window capped at 45 minutes. Invalid credentials → "re-login required" and retries stop. **Check-in**: `GET /v1/ops/delivery?channel=IDE` → `POST /v1/ops/claim` → `POST /v1/ops/confirm`. The campaign is chosen by `type=USER_LOGIN` (falling back to `extra.triggerEvent` = `user.login`), and **`campaignId` comes from the current response** (upstream moved it from id 1 to 34 and the amount from 1000 to 100 in 2026-11; hardcoding gives "check-in succeeded, credits unchanged"). Missing `campaignId` fails the round and retries. `CLAIMED` means claimed-but-unconfirmed → run both steps; **claim success + confirm failure counts as failure**. Failures back off exponentially (10m → 20m → 40m → capped at 1h).
- **Re-login merges**: the same `uid` updates the existing row in place and clears the hard disable; upstream-named cooldowns (rate limit / balance / entitlement / risk) are preserved. `paused` / `pinned` / tags / stats attribution unchanged; different accounts still add rows. **Quota = credit balance**: `GET {snap}/snap-manager/v1/statistics/plugin` (the `snap-manager` prefix is required, header `Agent-Type: PromptCenter`), no conversion. **Per-item expiry (web cookie)**: portal `GET /portal/promptcenter/v1/ops/credit/overview` plus `.../campaign/{id}?pageNum=&pageSize=` expose per-grant `expireAt`; the portal only accepts a console session cookie (and needs `X-Requested-With: XMLHttpRequest`). On failure it silently falls back to the 7-day window. `expiredAmount` / `status` lag, so death is judged solely by `expireAt <= now`; expired items are hidden.
- **Signing / cumulative SSE / throttling**: `SDK-HMAC-SHA256` (AK/SK + `X-Security-Token`); streamed `text` is cumulative (replacement semantics) → converted to deltas. Upstream hard limit is 3 concurrent per account → `CODEARTS_MAX_CONCURRENCY` + `CODEARTS_REQUEST_WINDOW_SECONDS`. **Content refusal (`81011`)**: `InferHub.ModelArts.81011.403` is a content-safety refusal, not a credential or parameter fault → same `content_rejected` path as CodeBuddy `11128` (no rotation, no cooldown, no health write, attributed to the requester, counts toward the freeze threshold). It never falls to `OTHER` accumulation or to `DEAD` via the 403 branch. **Image size guard**: the total base64 text of `image_url` / `input_image` parts in one request is capped at 9.5 MiB (`MAX_IMAGE_BASE64_BYTES`); beyond it `prepare_body` raises a local 400 asking to compress or drop images — nothing is sent upstream, no credential is cooled, and the message is passed through on both streaming and non-streaming paths.

### OfficeAce (`officeace`)

[Huawei Cloud OfficeAce](https://www.huaweicloud.com/product/agentarts.html), real account required: *Sign in to OfficeAce* completes Huawei Cloud authorization (callback handled in the cloud); the backend polls `/v1/claw/auth/code` every 2.5s for the code.

- **Prerequisite**: the account must first sign in to the OfficeAce client and redeem an invite code, otherwise login "succeeds" but yields no model key → an explicit "account has not activated OfficeAce" error. **Two credential sets**: `Basic model_app_key:model_app_secret` (never expires, chat forwarding) and temporary AK/SK + `security_token` + `project_id` (~2 hours, quota queries / check-in). Mixing them yields `APIG.0303 app not found`. Temporary credentials are renewed by pre-refresh; `refresh_token` rotates once and is bound to `client_id=pdp5_for_agentarts` + the DPoP key (not interchangeable with CodeArts). **Re-login merges**: same `account_id` updates in place, clears "re-login required", preserves cooldowns, adds no duplicate.
- **`APIG.1009` cannot be fixed by re-login**: when the model gateway returns `401 AppKey or AppSecret is invalid`, the OAuth flow's `client-permission-validate` hands back the **same** `model_app_key/secret` already stored (measured 2026-12-01: three re-logins each returned the key the gateway was already rejecting). After saving a login, a read-only `list_models` check validates the chat credential; if upstream still classifies it DEAD, the credential is marked with "re-login is useless — re-attach the model in the OfficeAce client (Model → Attach model)" and that reason is returned to the UI (`warning`). The hard-disable reason is likewise no longer reported as a bare `session dead`.
- **Three protocol quirks**: rate limits arrive as fake 200 (`data:{"error":…}`, `81111/81114` cool only that credential × model); `81004` / `81009` are judged by business code before HTTP status → model-level negative cache (cleared on success); `max_tokens` is the total budget for reasoning + body (`≥16` adds 1024 then clamps to the model ceiling, `<16` passes through, absent stays absent). **Credits are the ledger**: unit `officeace_points`, each reward expires independently → "per-item expiry". **Check-in**: `POST /v1/subscription/bonus/claim` (a write; body must be `{}` with a JSON `Content-Type`; upstream is idempotent per day). Gains are computed from the remaining-balance delta and booked until the next Beijing midnight. **No active probing / no credit estimation**: probing burns real credits and the `cost_coefficient × tokens_per_point` relation is undocumented; model-level rejections are handled by real traffic through the `BLOCKED` negative cache. **Signing and endpoints**: control plane `/v1/claw/*` uses `SDK-HMAC-SHA256`; the model gateway only accepts `V11-HMAC-SHA256` (wrong one → `APIG.0624` or 401). The allowlist only needs the control-plane host (each model gateway is issued per account and stored with the credential). **One account, one user** (per the official plan policy); switch accounts via *Switch account* next to sign-in (`force_login=true`).

### Raccoon (`raccoon`)

[SenseTime Raccoon](https://xiaohuanxiong.com), real account required. **No login button**: the credential is a web session JWT — DevTools → Application → Cookies → copy `xhx_token`, paste `{"access_token":"<value>"}` (bare JWT, full cookie header, or Copy as cURL also work). Expires in ~30 days; **just import the fresh one again**: the same `uid` (JWT `sub`) updates in place and clears the hard disable, with no duplicate row (duplicates are treated as two accounts running concurrently, doubling stats and bypassing the per-account throttle).

- **Protocol**: standard OpenAI-compatible (`/api/web/llm/v2/chat/completions`), no signing, no device fingerprint; `tool_calls`, `role=tool` round-trip and `include_usage` all verified (411K input tokens in 14.2s). **Unknown models silently fall back to the default model** (measured) → two guards: validate against the catalog before sending, then compare the `model` echoed in the first frame and fail on mismatch. **Quota = credits**: 1 credit per request (independent of tokens), 300 credits granted daily at 00:00 (valid 7 days). `billing_effective_multiplier` is used as the multiplier, **0 = free** (e.g. `sn-sensenova-6-8-flash`), preferred by the scheduler. **Quota detail**: upstream splits credits into four pools (daily / reward / monthly / top-up) and expands plan detail per grant (`type=income` `daily_grant` / `reward_grant`). Upstream provides no per-grant remainder → daily credits are allocated "earliest expiry first" (inferred); reward credits are measured to be consumed only after daily quota runs out, so they are listed at face value. Falls back to the four pools when the ledger is unavailable. The expiry ladder shares this source and feeds "expiring first" ordering.
- **Daily check-in**: since 2026-12 upstream requires claiming in the web UI. Read `setting_info.daily_point_claim`; when `claimable`, the optional sidecar [bridge/raccoon_captcha](bridge/raccoon_captcha/README.md) signs in to the official web UI and clicks the real "claim" button (the slider check and the claim live in one official callback, so assembling the parameter ourselves always returns `1000201`). **The backend no longer claims directly**: without a sidecar or stored phone/password it reports "claim manually on the web" and retries next day; a rejected sidecar login stops for the day and asks for re-login; captcha failure retries next day, `503 claim_busy` in 30 minutes, and other transient failures use local exponential backoff (at most 3 sidecar attempts per day). `alreadyClaimed` counts as checked in. Accounts without the gray release fall back to the legacy `daily_grant` ledger.
- **Session needs re-login vs. one bind away** (`trusted_device` in `GET /api/web/auth/v1/user_info`): `device_bind_state=suspicious` (`reason=device_session_mismatch`) / `needs_relogin=true` means the session is bound to another device — the heartbeat always returns `400 200811 device_bind_required`, no `daily_grant` arrives that day, and **there is no self-healing path** (`devices_current_bind` also 400s; `refresh` returns the same token), so check-in and activity reporting say "sign in on the web and re-import the credential". `device_bind_state=unbound` (`session_without_bound_device`; `trusted` is necessarily `false`) only **lacks one bind**: check-in calls `devices_current_bind` once, the session becomes `trusted=true` and that day's credits land — **the two states must not be merged**, or a freshly imported account never gets its only bind entry point and reports "re-login required" forever. **Re-binding permanently bricks an account**: upstream assigns its own device_id on the first bind, so binding again with the derived value is judged `device_session_mismatch` (bind and heartbeat then 400 forever); bound sessions therefore reuse the device from `user_info` and never bind again.
- **On-demand login (optional, off by default)**: fill phone and password under *More → Account password* (or include `phone`/`password` / `phone_number` in the import JSON), then enable `RACCOON_AUTO_LOGIN`: when check-in finds today's grant missing it calls `POST /api/web/auth/v1/login_with_password` for a fresh session and re-checks. Measured details: `phone`/`password` use **AES-CFB (key `senseraccoon2023`, 16-byte random IV prefix, Base64)**, password ≥8 chars, and **no captcha is required**. Limits: at most once per credential per day; an explicit rejection (`200004 phone_or_password_verify_error`) marks "re-login required" and stops; `password_status=unset` accounts cannot log in this way. Endpoint `PUT /api/credentials/{id}/login-secret` (both empty = clear); the password is encrypted, **never echoed**, and excluded from exports. After login it binds the new session via `devices_current_bind` (unbound sessions stay `trusted=false` and heartbeat 400s); binding failure is not a login failure. `derive_device_id` is capped at 64 chars (upstream returns `500 value too long for character varying(64)`).
- **Activity reporting**: `POST /api/web/auth/v1/devices_current_heartbeat` with the `x-client-*` header family returns 200 and is idempotent. Off by default, sharing `ACTIVITY_REPORT_ENABLED` / `ACTIVITY_REPORT_HOUR` with CodeBuddy. **Concurrency limit ~5** (the 6th returns `429 user_model_rate_limited`) → `RACCOON_MAX_CONCURRENCY` defaults to 2 with its own throttle. That 429 is really an account × model rate window (median recovery 25min); cooldowns start at 60s, double along the chain, capped at 30min.
- **Account-level risk control `200108` / `200109`** (HTTP 429 + `"type":"rate_limit_error"`, but **not** rate limiting) → `RESTRICTED`: long account-level cooldown and the whole provider is skipped. `200108` bans were all under 24h (n=36, median 388min), so it starts at 12h and doubles up to 24h; `200109` ("unofficial client") starts at 3h (measured: still blocked at 2h33m, recovered by 3h21m). The provider-wide pause only fires when **every** credential on the channel is hit within 10 minutes, and raccoon pauses for just 1h — its risk control is account-level (measured: 2 of 3 accounts hit, the third still returned 200), so a 24h pause only idles healthy accounts. **Chat requests must carry the device headers** (`x-client-device-id` etc.), otherwise upstream treats "bound device + unknown session" as abnormal usage — that, not concurrency or frequency, is the main cause of these codes.

### Lingxi (`lingxi`)

[WPS Lingxi](https://lingxi.wps.cn), real WPS account required. **No login button**: the credential is the WPS cookie `wps_sid` (`lingxi.kdocs.cn` also works) — after signing in, copy the whole cookie header or the bare sid into the *Sign-in channel* page. Upstream has **no refresh endpoint**; the real signal is a 401, so re-paste when it expires.

- **One login per browser profile**: signing into another WPS account in the same profile makes the previous `wps_sid` 401 immediately (measured). Use separate profiles / incognito windows; old credentials are confirmed 401 on the next probe and marked "re-login required". **Three requests per conversation**: create cowork session → claim credits run → `agent-runtime/chat/completions` (private SSE). Billing is **per run** → session + run are cached per "account × model" for 1 hour (no sliding renewal) with single-flight; `SQLNoRows` / "session not found" discards the cache and rebuilds once. **Private SSE and usage semantics**: content is in `choices[].text` (not `delta.content`) and **no `[DONE]` is sent** (terminated by `finish_reason`); `usage.total_tokens` is the current context size → compute `prompt+completion` locally; `cached_tokens` / `reasoning_tokens` are flat fields with the opposite direction from OpenAI. **Tool schemas must be flattened first**: `anyOf` / `oneOf` / `$ref` / array-typed `type` make upstream answer "AI service error"; `max_tokens` must go into `base_llm_arguments`, and `reasoning_effort` must appear both top-level and in `llm_arguments`. **Quota = credits**: `total_balance` maps directly to balance, bonus batches' `bonus_credits[].expire_time` feed the expiry ladder (15-day window); the ledger records credits; `multiplier` is used as-is.
- **Check-in**: task center `daily_check_in`, `status=claimed` means done today. Upstream fakes 200 on repeat claims (balance unchanged) → rewards are computed from the **before/after balance delta**, and a zero delta reads the task status; never trust HTTP 200. **Error classification**: 401 → credential invalid; 402 / quota wording → exhausted; 403 → transient; 404 → bad request; 429 → that model; `AuditFailed` → switching credentials is useless; expired run → rebuild once.
- **`PermissionDenied` (`403` / `403000001` / "无权限") → `RESTRICTED`, *not* transient**: this is the **account's chat-channel permission being revoked**, distinct from both throttling and credential death — the cookie is perfectly valid (account endpoints `profile` / `balance` / `tasks` / `plans` all return 200, quota still there) and only the chat plane is refused. Handling: account-level long cooldown (6h base, doubling per hit, capped at 3 days), the current request stops rotating, and the admin UI marks "upstream denied this account's chat channel (switching accounts / re-pasting does not help)". Measured 2026-12-01: three accounts × four planes (agent-runtime HTTP / `cowork_web` WS / `cowork_client` WS / `ai-gateway`) × all 10 `X-Client-Type` enum values — **every one hit it**, so `magpie-wps-lingxi`'s "403 → fall back to `cowork_web`" does **not** hold on this channel. Predicate: `_PERMISSION_DENIED` in `provider/lingxi/events.py`. **ToS grey area**: reuses the desktop/web session and impersonates the desktop client (`X-Client-Type: lingxi_claw` + fixed `x-kso-app-name/app-version/device-id`), see `provider/tos.py`.

### GitHub Copilot (`copilot`)

GitHub Copilot personal subscription (PROPOSAL §8.3, integrated). **Two layers of credentials**: you hold a long-lived GitHub token (`gho_…`), upstream only accepts a ~30-minute **short-lived Copilot token** — exchanged on demand by `provider/copilot/client.exchange`, force-re-exchanged once on a 401 before any frame, and pre-refreshed at `expires_at - 5min`. Only the GitHub token is persisted, so the credential self-heals.

- **Login**: GitHub OAuth device code (`poll` track, `app.state.upstream_auth["copilot"]`). Manual import of `{"github_token": "gho_…"}` also works. **Endpoints**: chat at `api.githubcopilot.com` (with `Copilot-Integration-Id` + `Editor-Version` spoofing), token exchange / quota at `api.github.com`; both in `COPILOT_ALLOWED_ENDPOINTS`. **Quota**: `quota_snapshots` from `copilot_internal/user`, picking the snapshot that actually constrains chat: paid tier `premium_interactions`; free tier (`free_limited_copilot`) reports that snapshot as `0/0` meaning "not entitled", not exhausted, so it falls to `chat`. When neither is usable (new plan / renamed upstream field) the result is **unknown**, never a number: `completions` is the inline code-completion quota and is **not** chat quota, so it is never used as a fallback. If the exchange endpoint returns 403 (GitHub anti-scraping), falls back to using the GitHub token itself as Bearer.
- **Errors**: 401/403 → `DEAD` (fresh token recovers); 402 → `CREDIT`; 400/404/422 inspect the body first: "model unavailable" (`model_not_supported` / `unsupported_api_for_model` / `not accessible via`) → `BLOCKED` ((account, model) negative cache), else `INVALID`; 429 → `SOFT`; 5xx → `OTHER`. **Model list**: upstream `/models` is a "product-line candidate list", not "usable by this account", so entries are filtered before listing: non-`chat` types (embedding / decision), `policy.state=disabled`, and those whose `supported_endpoints` lack `/chat/completions` (newer `/responses`-only models). Free-tier quota shortfalls fall back to the `BLOCKED` negative cache + probing. **ToS grey area**: personal subscription terms forbid resale / seat sharing, see `provider/tos.py`.

### Qwen Code (`qwen_code`)

Qwen Code's Qwen Subscription tier (PROPOSAL §8.3, integrated). Chat uses an OpenAI-compatible endpoint (`api.qwen.ai/compatible-mode/v1`) + device-code login, no private signing, no device fingerprint.

- **Login**: device code on the `poll` track (`app.state.upstream_auth["qwen_code"]`), identical to the official CLI: `auth.qwen.ai/api/oauth/device/code`, `client_id=qwen-code-cli`, `scope=model:invoke profile:read`, form-urlencoded, UA `QwenCode/…`. Aliyun WAF returns a 200 verification page (not JSON) for the default httpx/Python UA, so login and refresh must send the CLI UA. **The old `chat.qwen.ai/api/v2/oauth/*` is gone** (returns WAF HTML; calling `response.json()` 500s). Manual `{"access_token": "…"}` import also works. **Models**: `GET /models` (`display_name` / `context_window_tokens` / `input_modalities` pass through). **Refresh**: `auth.qwen.ai/api/oauth/token`, standard `grant_type=refresh_token`, **refresh_token rotates once** → write the whole thing back; upstream marks like `invalid_grant` raise `UpstreamReloginRequired`, the refresh task marks "re-login required" without retrying forever. **Gateway**: the credential's `resource_url` wins, else `api.qwen.ai/compatible-mode/v1`. **Quota**: this tier has no quota endpoint → always "unknown" (chat still works), never "exhausted". **Errors**: 401/403 → `DEAD`; 402 → `CREDIT`; 400/404/422 → `INVALID`; 429 → `SOFT`; 5xx → `OTHER`. **ToS grey area**: terms forbid automation and sharing, throttled per account + IP, see `provider/tos.py`.

### Kiro (`kiro`)

Kiro (CodeWhisperer lineage, PROPOSAL §8.2 P1 → integrated). AWS EventStream wire format (`runtime.*.kiro.dev/generateAssistantResponse`) with AWS Builder ID device code + PKCE (AWS SSO OIDC: `client/register` → `device_authorization` → `token`). Login runs on the `poll` track (`app.state.upstream_auth["kiro"]`), refresh via `client.refresh` (carrying the registered `clientId`/`clientSecret`); there is no public model/quota API, so models come from a built-in static table and quota is reported "unknown". **Deployer-owned accounts only** — the AWS terms forbid sharing/resale. Contract under `src/provider/fixtures/kiro/`, replay under `tests/provider/kiro/`. Manual `{"access_token": "…"}` import also works.

### MiniMax Code (`minimax_code`)

The MiniMax Code desktop OAuth tier (PROPOSAL §8.4). **Two distinct channels, do not confuse them**: a paid M Plan subscription key goes through the official public endpoint, configured as `GENERIC_CHANNELS=name=https://api.minimax.cn/anthropic#anthropic` (see the next section) — it does not need this channel. This channel spends **daily check-in credits** (400/day, 1000 on days 4 and 7, 4000/week, valid 30 days), which the vendor restricts to "MiniMax Code only", so this is the only path that can use them.

- **Login**: device code + PKCE on the `poll` track (`app.state.upstream_auth["minimax_code"]`), same as the official client: `client_id=mcode-public`, `scope=agent.default`, `audience=agent-backend`, host `account.minimax.cn` (`account.minimax.io` on the international site, selected by `MINIMAX_CODE_REGION`). Two upstream quirks are handled: when there is no `device_code` the poll parameter switches to `user_code`; `interval` is in milliseconds (converted to seconds). After login it reads `data.userInfo.{userID,name}` for the account identity: the nickname is the upstream `name` (falling back to a masked phone / account id), so credentials are no longer all called "MiniMax Code". Manual `{"access_token": "…", "refresh_token": "…"}` import also works (the nickname can be typed in).
- **Chat**: `{region host}/mavis/api/v1/llm/v1/messages`, standard Anthropic Messages (reusing `provider/generic/protocol.py` for payload translation and SSE parsing). The header family impersonates the official desktop client (`X-Mavis-*` / `MiniMaxAgent` UA). `M3.1-Flash` / `M4` are `forced_on` models and the gateway rejects `thinking.type=disabled`; when the request carries no explicit `thinking`, an adaptive block is added (`{"type": "adaptive"}`), otherwise it is treated as disabled and answered with 400. **Models**: read the public `{region host}/mavis/api/v1/models?region=&buildEnv=prod` catalog first (same as the desktop client: `model_order` / `whitelist`, `enabled:false` withheld), then keep only models whose `get_membership_info.model_display.access_state` is `available` — a free account's `M4` is marked `upgrade` and would only 402 if listed. Fall back to the built-in static table when the catalog or membership is unavailable. `MINIMAX_CODE_MODELS` fully overrides it in `id:name:context:output` form (name and both numbers optional). Free credits can only call `M3.1-Flash`; `M4` / `M3` require M Plan or purchased credits.
- **Quota**: four fallbacks. (1) The current path: `token_plan_credit` (OAuth) hands out an `sk-cp-` plan key, then `{open-platform}/v1/token_plan/remains` (M Plan 5h/weekly windows); (2) the legacy `coding_plan/remains` (OAuth + `X-Group-Id`); (3) the **credit ledger** `{matrix}/minimax-cloud/api/v1/credit/details` — the only real balance for free accounts, returning per-grant `granted_amount` / `remaining_amount` / `expire_at_ms`, so it also yields an **expiry ladder** (the scheduler spends soon-to-expire credits first); (4) the aggregate `get_membership_info.op_credit_summary.total_remaining_amount` as a fallback (`token_plan_credit`'s `total_credits` is always 0 for free accounts). M Plan responses carry `model_remains[]` **percentage** windows (`current_interval_*` 5-hour, `current_weekly_*` weekly; legacy `*_used_percent` strings and `usage_count` remaining amounts are accepted); the tightest window is reported. Only when every source fails is it reported as **unknown** (`probe_failed`), never "exhausted".
- **Check-in**: `signin/status` / `signin/claim` (host `agent.minimaxi.com`). The `user_id` query parameter **must be the numeric `realUserID`** (the official `resolveAuth` requires it before it will check in) — sending the short `userID` or an empty string still answers 200, but the grant lands elsewhere, which looks exactly like "check-in succeeded, no credits in the ledger". Check-in / credit requests use the **desktop browser UA** (`MiniMaxAgent Mozilla/5.0 … MiniMax/3.1.27 …` + `X-Mavis-Desktop-Channel: desktop`, `desktop_version=3.1.27`) and the gateway query `client=desktop`: since 2026-12-17 the gateway downgrades script UA, and since 2026-12-30 also `client=mcode` (TUI / scripts), to a synthetic `claim_result` that never reaches the ledger. A response missing `data` or `claim_result` is treated as a protocol violation; after `claim_result=1/2` the service also re-reads `credit/details` (flat or `data`-wrapped) and fails the check-in when there is no Beijing-today grant, instead of booking the day as done. If the ledger is temporarily unreadable it stays successful but reports `credit=None` rather than inventing points. **Refresh**: refresh_token rotates once → write the whole thing back. **Errors**: 401/403 → `DEAD`; 402 → `CREDIT`; 400/404/422 → `INVALID`; 429 → `SOFT`; 5xx → `OTHER`; business code `1000048` → re-login required. **ToS grey area**: reuses desktop OAuth and impersonates the official header family; the official FAQ only says "usable in several tools at once, credits shared" and does not explicitly allow third-party relay, see `provider/tos.py`.

### Generic upstream (`generic`, optional)

Connects to a **standard OpenAI-compatible endpoint** (Command Code, Kimi Code, MiniMax, Zhipu free tier, self-hosted vLLM / LiteLLM, …): no reverse engineering, no private protocol; you supply the endpoint, and the credential is a real API key you own.

```bash
# .env
GENERIC_API_ENDPOINT=https://api.example.com/v1
GENERIC_MODELS=gpt-6.2,kimi-k3.1-pro     # optional: static list when upstream has no /models
GENERIC_CHAT_MIN_INTERVAL=0
# Extra instances (multi-channel) - each is its own provider id, optional `#protocol` suffix
GENERIC_CHANNELS=groq=https://api.groq.com/openai/v1;minimax=https://api.minimax.io/anthropic#anthropic
```

- **Empty = disabled**: without `GENERIC_API_ENDPOINT` the channel does not exist in that deployment (absent from `/v1/models`, credentials page and ToS notices). **Credentials**: `{"api_key": "sk-…"}` (bare key / `token` / `accessToken` also accepted), encrypted, multiple keys rotate. **Endpoint validation**: with `GENERIC_ALLOWED_ENDPOINTS` set only listed hosts pass; when empty any **https** endpoint is allowed, and `http://` is only permitted for loopback (`localhost` / `127.0.0.1` / `::1`) — the credential is a real API key, so plain http to an internal host hands the key to anyone on that segment. Non-HTTP schemes such as `file://` are always rejected. **Error mapping is the opposite of Zen / Kilo**: those have no credentials, so 401 just means "this model needs a paid key" → skip the channel; here **401/403 = dead key → hard disable**; 402 → out of balance, 429 → rate limited, 5xx → other.
- **Capabilities**: chat and model listing. No check-in / growth / activity / refresh / quota queries; the corresponding tasks are skipped. **Multiple channels** (`GENERIC_CHANNELS`): `name=endpoint[#protocol]` pairs separated by `;`. Each instance is a **separate provider** — its own stats key, throttle bucket, `@name` suffix, credential pool and `PROVIDER_PROXIES` entry. The name is the provider id: it must match `[a-z][a-z0-9_-]*`, be unique, and not be `generic` (use `GENERIC_API_ENDPOINT` for that one). Endpoints go through the **same** allowlist check as the built-in one (`GENERIC_ALLOWED_ENDPOINTS` applies to all instances, against the endpoint with the suffix stripped) and share `GENERIC_MODELS`. ToS rating inherits the built-in `generic`'s green. The admin import dropdown lists these names — the backend ships them via `generic_providers` in `GET /api/credentials` rather than hard-coding them in the UI.
- **Optional protocol suffix**: default `#openai` (existing configs unchanged). With `#anthropic` the request goes to `{endpoint}/v1/messages` with `x-api-key` + `anthropic-version: 2023-06-01` and a Messages-shaped body (`system` / `max_tokens` at the top level); responses are folded back into neutral events, so the wire format for clients stays OpenAI. The translation preserves prompt-cache structure: `cache_control` markers (including `ttl`) on system / content blocks / `tool_result` / `tools` are kept, only the **leading** consecutive `system` messages are lifted to the top-level `system` field while a mid-session `system` stays in place, `tool_result` blocks keep their images and markers, and assistant `reasoning_content` becomes a `thinking` block with a placeholder signature. Use it for official plans that only expose an Anthropic-native endpoint (MiniMax M Plan's `https://api.minimax.io/anthropic`, Command Code, …). Such instances have no embeddings endpoint. Suffixes other than `openai` / `anthropic` fail config parsing at startup with a readable message.

### Per-channel outbound proxy (optional)

```
PROVIDER_PROXIES="codebuddy=http://127.0.0.1:7890;qoder=socks5://127.0.0.1:1080"
```

Format `channel=proxyURL;channel2=proxyURL2`, schemes `http/https/socks5/socks5h`, empty = direct. Applies to all egress of that channel (chat, quota, model fetch, background tasks, OAuth). **Startup-time setting**; unknown channel / bad scheme / missing `=` fails startup. `HTTP_PROXY` and friends are ignored (`trust_env=False`). Inside a container `127.0.0.1` is the container itself — for a host proxy use `host.docker.internal` (compose already declares `extra_hosts`); only the format is validated, not reachability.

## Outbound protocols

### Responses API (Codex CLI)

`POST /v1/responses` implements a Responses subset sharing selection / cooldown / rotation / stats / stickiness with chat:

```bash
export CODING2API_KEY=sk-your-key
codex -c "model_providers.coding2api={ name='coding2api', base_url='http://127.0.0.1:8000/v1', wire_api='responses', env_key='CODING2API_KEY' }" \
      -c model_provider=coding2api -c model='glm-5.2' 'your task'
```

Supports text, streamed body, reasoning summaries, function tools, **freeform `custom` tools** (Codex `apply_patch`), and `finish_reason=length` → `response.incomplete`; `text.format` → chat `response_format`; parts `input_text` / `text` / `output_text` → text, `input_image` → `image_url`. **Unsupported**: `store=true` / `previous_response_id` / `input_file` → 400; `include=["reasoning.encrypted_content"]` is accepted and ignored. Tools: `function` passes through; `custom` is bridged into a single-parameter `{input: string}` function and restored as `custom_tool_call` + `input` on the way out (streaming adds `response.custom_tool_call_input.delta/.done`; malformed arguments fall back to `function_call` so no data is lost); `namespace` expands only the default `functions` group (others are dropped — clients look tools up by `(namespace, name)`, so flattened names would look nonexistent); hosted tools like `web_search` / `tool_search` are **skipped without error** (`web_search` is executed by the gateway itself). Historical `custom_tool_call` / `custom_tool_call_output` items replay inbound instead of returning 400, and adjacent reasoning / assistant / tool-call items are merged into one assistant turn so multi-turn Codex editing keeps working.

### chat inbound validation

- **`response_format`**: only `{"type":"text"}`, `{"type":"json_object"}`, `{"type":"json_schema","json_schema":{name, schema, description?, strict?}}` pass; malformed / unknown → 400. Responses `text.format` shares this code. **`messages[].role` allowlist**: only `system` / `user` / `assistant` / `tool` / `developer`; anything else is a local 400 (`messages[i].role must be one of ...`) with no upstream call, no cooldown, no failure record. `developer` passes and is normalized to `system` on egress (`provider.base.normalize_developer_role`). Non-string roles keep `role must be a string`. **Inbound compression**: `Content-Encoding: gzip` is supported (several clients and reverse proxies compress request bodies by default). It is inflated streaming at the receive layer, and the 16MB / 8KB caps are checked against the **inflated** size (previously the compressed size was counted, effectively turning the cap into "16MB compressed ≈ hundreds of MB plaintext"). Other encodings (`br` / `zstd`) return `415 unsupported_content_encoding` naming what is supported; a corrupt gzip body is left to JSON parsing and becomes the existing 400.

### Anthropic Messages API (Claude Code)

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8000/anthropic
export ANTHROPIC_AUTH_TOKEN=sk-your-key     # or ANTHROPIC_API_KEY (x-api-key header)
claude
```

- **Endpoints**: the `/anthropic` prefix mirrors the Anthropic chain (`/v1/models`, `/v1/messages`, `/v1/messages/count_tokens` — same handlers), so point the base at `.../anthropic` and every `{base}/v1/*` Claude Code builds resolves; the root `/v1/*` paths are unchanged. **Auth**: both `x-api-key` and `Authorization: Bearer` are accepted (`/v1/models` too). **Model names**: `GET /anthropic/v1/models` returns `anthropic/<channel>/<model>` synthetic ids in Anthropic shape (`limit` defaults to the full list, and `has_more` flips to `true` when `limit` truncates the page, meaning another page exists; `after_id` / `before_id` are still ignored — no cursor pagination) — with the base at `.../anthropic`, Claude Code discovers the synthetic ids, no hand-written `ANTHROPIC_MODEL` needed; set `ANTHROPIC_MODEL=anthropic/<channel>/<model>` only to pin a channel (the root-path `/v1/models` still serves flat names, with no synthetic ids); `<channel>` is the channel key from `model@channel` (`codebuddy` / `trae` / `kilo` / `generic`, or an instance name from `GENERIC_CHANNELS`), and submitting the id unchanged to `/v1/messages` pins that channel.
- **Streaming**: `message_start` → `content_block_*` → `message_delta` → `message_stop`, no `[DONE]`; thinking blocks get a `signature_delta` before `content_block_stop`. The terminal frame is deferred until upstream EOF, so a `usage`-only tail chunk still lands in `message_delta` (previously `output_tokens` came back as 0). **Thinking tokens**: `output_tokens_details.thinking_tokens` is read from Anthropic upstreams into `Usage.reasoning_tokens` and written back on Anthropic egress when known (streaming and non-streaming); OpenAI egress keeps reporting `reasoning_tokens`. **Cache hits**: usage splits into `input_tokens` (misses only) and `cache_read_input_tokens`. **`count_tokens`**: estimated locally, not forwarded. **Images**: `image` blocks map to chat `image_url`.
- **Unsupported → 400**: `document` blocks, `source.type=file`, Anthropic server-side tools. **HTTP errors use the Anthropic envelope**: `/v1/messages`, `/v1/messages/count_tokens` and their `/anthropic` aliases answer `{"type":"error","error":{"type":…,"message":…}}` for every layer (auth 401, bad model / parameter 400/404, key quota 429 with `Retry-After`, oversized body 413, paused / pool exhausted 503, unhandled 500); `/v1/chat/completions`, `/v1/responses` and the admin endpoints keep the OpenAI envelope. Types follow the code map in `compat/anthropic/response.py` (`invalid_request_error` / `authentication_error` / `not_found_error` / `rate_limit_error` / `permission_error` / `request_too_large` / `overloaded_error` / `api_error`). **`cache_control` passthrough** (on by default): same placements as Anthropic (`system`, content blocks, `tool_result` / `tool_calls` top level, `tools` top level), structure validated only. Verified against codebuddy / codebuddy_intl / trae / qoder / codearts / kilo; zen (`403 FreeTierError` upstream) and officeace / Raccoon / Lingxi (no credential in the probe environment) are recorded as **not verifiable** — per-channel evidence and the three-state wording live in `PROPOSAL.md` §7.1. Script: `scripts/probe_cache_control.py` (dry-run by default, real egress needs `--real-upstream`).

### Gemini (google-genai / REST)

```bash
export GEMINI_API_KEY=sk-your-key
export GOOGLE_GENAI_BASE_URL=http://127.0.0.1:8000   # the SDK appends /v1beta
```

- **Endpoints**: `POST /v1beta/models/{model}:generateContent`, `:streamGenerateContent` (`?alt=sse`), `:countTokens`; `GET /v1beta/models`. Auth via `x-goog-api-key` → `?key=` → `Authorization: Bearer`. Also an OpenAI-compatible alias `GET /v1beta/openai/models` (what the SDK calls when `base_url` is `.../v1beta/openai`): same body as `/v1/models`, and it also accepts `x-api-key`. **Inbound mapping**: `contents[].parts` (`text` / `inlineData` / `functionCall` / `functionResponse`), `systemInstruction`, `generationConfig`, `tools[].functionDeclarations`, `toolConfig.functionCallingConfig`. **Outbound**: `candidates[].content.parts` (text / thought / functionCall) + `finishReason` + `usageMetadata`; each stream frame is a complete response, the final frame carries `finishReason` (no `[DONE]`). **Unsupported → 400**: server-side tools (`googleSearch` / `codeExecution` / `retrieval`), `candidateCount != 1`, `responseMimeType` other than `text/plain` / `application/json`. `thinkingConfig` / `topK` are dropped.

### Built-in retrieval (`/v1/tools/search`, `/v1/fetch`)

The official CodeBuddy / WorkBuddy Code CLI ships web search and page fetching; this service exposes them as standalone endpoints — **no third-party search API**, zero external dependencies.

```bash
curl -X POST http://127.0.0.1:8000/v1/tools/search \
  -H "Authorization: Bearer sk-your-key" -H 'Content-Type: application/json' \
  -d '{"query":"opencode zen free models","max_results":5}'

curl -X POST http://127.0.0.1:8000/v1/fetch \
  -H "Authorization: Bearer sk-your-key" -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/post","prompt":"summarize"}'
```

- **Search input**: `query` (required, ≤1000 chars), `max_results` (default 5, clamped 1–20), `allowed_domains`, `blocked_domains` (combined into `-site:`), `freshness`; output `{provider, results:[{title,url,snippet,site?,favicon?}], total_results, response_time_ms}`. **Alpha endpoint** (`/v1/alpha/search`): accepts the real Codex CLI body `{"commands":{"search_query":[{"q":"…"}]}}` as well as the `{query}` shape above (outer fields such as `max_results` still apply); the response adds `results[].text` (backfilled from `snippet`) and `output` — a **string**, one block per result with title / URL / text, empty string when there are no results. **Fetch input**: `url` (http/https only), `prompt`, `max_length` (default 200k chars); output `{url, content, content_type}`; **text pages only**. **Scheduling and failures**: same credential pool, 403 rotates; business-code rejection → 400 / 429 / 403, no usable credential → 503 + `Retry-After`, upstream 5xx → 502. **No usage detail rows** (they consume no tokens and would pollute stats); implemented for CodeBuddy (China / international) only.

### CC Switch one-click import

The *API keys* page generates `ccswitch://` deep links (one each for Claude Code / Codex CLI / OpenCode), available in the post-creation dialog and per row. The link contains the key in plaintext → generated only on demand. Requires CC Switch v4.0.10+; the endpoint follows `apiFormat` (Anthropic at root, OpenAI at `/v1`); no Gemini target.

### Balance query

`GET /v1/user/balance` is DeepSeek-shaped so Cherry Studio / cc-switch can show a balance; data comes from the quota-probe cache:

```json
{
  "is_available": true,
  "balance_infos": [{"currency": "credits", "total_balance": "60.00",
                     "granted_balance": "0.00", "topped_up_balance": "0.00"}],
  "balance_known": true,
  "providers": [{"provider": "codebuddy", "remaining": 50.0, "total": 150.0, "credentials": 2}]
}
```

Never probed successfully → `balance_known` = `false` (unknown, not zero).

### Pool health and metrics

- `GET /health`: returns `{"status":"ok"}` — **use this for liveness**.
- `GET /healthz`: adds pool counts, `ready == 0` → 503 (readiness / alerting).
- Neither requires auth; both accept `HEAD`. The four counts are mutually exclusive (`ready` / `cooling` / `paused` / `disabled`) and sum to `total`. **Upgrade note**: `/healthz` changed from always-200 to 503 when `ready == 0`.
- `GET /metrics` (Prometheus): on by default and **unauthenticated**; `METRICS_ENABLED=false` (hot-reloadable) → 404; with `METRICS_TOKEN` set, requests need `Authorization: Bearer <token>`. **OTLP export (optional)**: with `OTLP_ENDPOINT` set, every `OTLP_EXPORT_SECONDS` seconds the service `POST`s `{endpoint}/v1/metrics` (OTLP/HTTP JSON, **no SDK**). Only `gen_ai.*` metrics (provider / model / tokens / latency / TTFT / error type); it **never** exports `gen_ai.input.messages` / `output.messages` / `system_instructions` or any content. Non-loopback endpoints must be https; failures log once and never take the service down.

| Metric | Type | Labels | Source |
|---|---|---|---|
| `coding2api_requests_total` | counter | `provider` / `model` / `status` | `usage_hourly` |
| `coding2api_tokens_total` | counter | `provider` / `type` | `usage_hourly` |
| `coding2api_credentials` | gauge | `state` | credential pool |
| `coding2api_upstream_errors_total` | counter | `provider` / `kind` | in-process (reset on restart) |
| `coding2api_task_failures_total` | counter | `task` | in-process task state (reset on restart) |

No `credential_id` / `api_key_id` / `username` (high cardinality). `requests_total` / `tokens_total` read permanent hourly rollups and stay monotonic across restarts.

## Policies and guards

### API keys

- **Channel binding**: the key only picks credentials from that channel; a model owned by another channel → 400 naming the owner. Empty = automatic across channels. **Source IP allowlist**: comma-separated IP / CIDR, normalized on write (`10.0.0.1` → `10.0.0.1/32`), outside → 403. `X-Forwarded-For` is ignored unless `TRUST_PROXY=true`, which takes the last entry. **Model allowlist**: comma-separated names or fnmatch globs (`glm-*,kimi-k3`), case-insensitive, `model@channel` suffix ignored; outside → 400 and `/v1/models` only lists allowed models. **Expiry**: epoch seconds, empty = never; after expiry → 401 (same message as "unknown key"). **Quotas**: six independent limits, `0` / empty = unlimited — `daily_requests` / `daily_tokens` / `daily_cost_usd` / `rpm` / `tpm` (estimated) / `max_concurrency`. Daily ones use Beijing calendar days; rate and concurrency are in-process sliding windows. Exceeding → 429 + `quota_exceeded` with `Retry-After`; errors fail open with a warning. **Self-service**: `GET /v1/usage?days=1|7|30` returns your own usage, remaining quota and current rate usage.

### Credential pause and batch operations

- **Pause** = remove from chat plus skip check-in / pre-refresh; other background tasks (quota probe, growth, activity) continue. Intended for "no chat, keep earning credits". Different from **disabled** (system disable after the channel rejects the session; requires re-login then *Revive*). Same toggle: `POST /api/credentials/{id}/toggle`. Zen / Kilo are virtual rows, so **pause is the only way to disable them permanently**; pausing also removes the channel from the model list.
- **Batch**: `POST /api/credentials/batch` with `{action: "probe"|"toggle"|"checkin"|"revive", ids: [...], enabled?, force?}`, ≤200 ids, duplicates removed. **Batch import**: `POST /api/credentials/batch-import` with `{items: [{provider, credential, nickname?, tags?}]}`, ≤100 items; bad items go to `failed` (with `index` and reason), identical decrypted content in the same channel goes to `skipped`. Accepts JSON arrays / JSONL or a file. **Single export**: `GET /api/credentials/{id}/export` returns the same shape as import (plaintext credential, admin / operator only, audited as `credential.export`). **Revive ≠ unpause**: `revive` clears a system hard disable (re-login first); `toggle enabled=true` unpauses. **`revive` keeps upstream-named cooldowns by default** (rate limit / balance / entitlement / risk): clearing them just hits the same limit again. Use `force=true` (UI: *Force revive*). Failed check-ins return `ok=false` with a readable message, not 500. Audit records one summary row; audit write failures only warn.

### Credential limits and in-flight cap

- **Limit guards** (*Set limits* in the row menu; four independent, all empty = unlimited, evaluated before selection): reserve credits (remaining ≤ value → disable the whole credential, unknown balance is never guessed), daily token cap, daily credit cap, per-model token cap (`{model: limit}`, disables that model only). "Today" = Beijing calendar day. Written via `PUT /api/credentials/{id}/limits` (full replace, immediate, audited as `credential.limits`). **Credential-level model allowlist** (same dialog): `allowed_models` = comma-separated fnmatch globs, `''` = unrestricted, same syntax as API Key allowlists. It only narrows **chat / inference** candidate selection: a credential is skipped for models outside its list, but it is **not** disabled and no cooldown is written, so switching models works immediately. Background paths (check-in / refresh / probes / quota / model lists) ignore it. Undeterminable model names (empty / `auto`) are allowed, so the pool is never emptied.
- **Account-level model denylist** (`blocked_models`, same syntax and scope; intersected with the allowlist, the denylist wins): when one credential is banned for one model (`11102` negative cache / `6004` model throttle), only that model is dropped — the credential is not disabled as a whole. Selection-only, never disabled, never cooled. Undeterminable model names are **not** dropped (denylist fails open — dropping the wrong credential directly reduces capacity).
- **Unrenewable marker**: the credential row appends "unrenewable" after the remaining time — this credential has **no refresh credential** (a manually pasted bearer-only token) and can only be re-pasted on expiry. The flag is derived at write time from the credential structure (`refresh_token` / `wps_sid` / `access_token`, any one counts as renewable) and is only evaluated **when an expiry time exists**; legacy rows are derived lazily on read. It is distinct from "refresh token rejected" (needs re-login, `disabled_reason`): the former is structural and retrying is pointless. **Batch export** `POST /api/credentials/export` (`{ids: [...]}`, ≤200) returns `{credentials: [...], failed: [...]}` with entries shaped exactly like *batch import* items, so the output can be fed straight back. Isolated per item (undecryptable / missing only lands in `failed` with a controlled reason), same redaction as the single-item `/export` (drops `web_cookie` / `password`), same `credential.export` audit, `no-store`. **Concurrent edit conflicts**: the edit endpoint takes `expected_updated_at` (already returned on every list row); a mismatch returns `409 credential_conflict` with the current row snapshot, and the console tells the user to refresh. The version only advances on **manual edits** — background polling and cooldown writes never bump it, so an open editor never becomes stale by itself.
- **In-flight cap** `MAX_INFLIGHT_PER_CREDENTIAL` (default 0 = unlimited, hot-reloadable): a credential stops being selected once it reaches that concurrency. Counted in-process, leases released at request end with a 600s TTL fallback. **Also acts as the load key**: placed after "free first" and before "expiring quota", so concurrency spreads to idle credentials. **Exhaustion semantics**: all candidates skipped by limits / in-flight → `no_healthy_credential` 503; model-level cooldown → `model_unavailable`; upstream rate-limit / quota cooldowns are recorded as `rate_limit` in stats (external code stays `no_healthy_credential`).

### Credential pool UI

- **Filters**: search (nickname / channel / id) × channel × state × tag, all AND, client-side; tags are not matched by the search term. **Tags**: comma-separated, ≤16 tags, ≤24 chars each; filtering and display only, never affect selection. **Nickname**: *More → Edit nickname* changes `credentials.nickname` (the list's primary display name and search field) via `PUT /api/credentials/{id}/nickname` (`{nickname}`, empty string clears it, audited as `credential.nickname`). It shares the same validation as add / batch import: ≤64 characters, control characters rejected, non-string → 400; display and search only, never affects scheduling or auth, and **does not bump `updated_at`** so open editors are not invalidated. **Group ordering**: reorders channel groups only (default quota descending, can switch back to fixed channel order); free tiers without a quota API sink to the bottom. **Grouped by channel**: each header is a compact dashboard (icon, channel, account count, models and lowest multiplier, state distribution, total quota, expiring credits, today's check-in). All collapsed by default, expanded while filtering. Column headers render inside each expanded group and stick; tables cap at 70vh. The growth-center column appears for CodeBuddy / WorkBuddy Code only.

## Model list

`GET /v1/models` and the Playground dropdown merge only **channels with a usable credential** (cooling ones still count). Order: CodeBuddy / WorkBuddy Code (China → international), TRAE, Qoder, CodeArts, OfficeAce, Raccoon, Lingxi, with Zen / Kilo / Copilot / Qwen Code / MiniMax Code / generic last; alphabetical within a group; a model on multiple channels belongs to the highest-priority one (`_PROVIDER_RANK` in `src/api/model_merge.py`).

- **Routing only trusts this cache**: if the catalog proves ownership, only those channels are candidates, and none usable → 503; a model absent from the catalog routes across all candidates; explicit `@channel` and key channel binding are unaffected. **Snapshot and startup**: besides the single service-layer in-process TTL cache (TTL = `MODEL_LIST_TTL_SECONDS`), every successful fetch writes `DATA_DIR/model_catalog.json`, read synchronously at startup; a corrupt snapshot or one older than 7 days just drops the cache. The `MODEL_CATALOG_MINUTES` task keeps it fresh. **Stale-while-revalidate**: cached lists return immediately, refresh happens in the background at TTL; failures back off as 2^(n-1)×TTL (capped at 2 hours) with WARNING only on the first failure. **Admin *Model list* page** (`GET /api/model-catalog`): read-only view of the public OpenRouter catalog (list prices, context / output limits, modalities, capabilities, knowledge cutoff, three AA indices — not measured here), with `available` and an off-by-default "current channels only" toggle. Floating aliases take the score of the newest snapshot in the same family (by `canonical_slug` date).
- **Suspected-retirement view** (`GET /api/models/availability`, operator): aggregates over the last N days (default 7) by `(channel, model)`. The failure taxonomy has a single source of truth (`stats.query.FAILURE_ERROR_TYPES`; the SQL builds its `IN (?,…)` from it and the response's `error_types` is derived from the same constant, so they cannot diverge) and is split into two columns: **upstream does not know the model** (`upstream_blocked` / `model_not_found` / `model_capability`, counted as suspected down) and **request rejected** (`invalid_request` — both client-side parameter mistakes and upstream 400 rejections land here; alone it only fills this column so a healthy model is not flagged, and it folds into the first column only when an upstream-model type appears in the same group). Each row carries `class` / `upstream_failures` / `rejected_failures` / `type_failures`, and `error_groups` gives both columns' taxonomy and counts. *Add to blocklist* appends to `model_blocklist` with an audit entry.
- **Active probing** (`GET /api/models/probes`, operator): probes entries still locked by a `blocked` negative cache and entries already judged dead (`state='failed'`). **Success** → clear the negative cache and relist (the only recovery path); **`failed`** → keep the cache and increment; **`inconclusive`** (quota, rate limit, network, timeout, empty stream) → never disable, reset the counter. Probes call `provider.stream_chat` directly without writing `usage_events` or touching cooldowns. A dead model is hidden for that (channel, model) only, and **the hiding never expires** — recovery requires a successful re-probe (`MODEL_PROBE_MINUTES` defaults to 0 = off). **Manual takeover** (`POST /api/models/probes/manual`) makes automatic probing skip the row without changing the negative cache. **Token expiry display**: the *token remaining* column turns red below `TOKEN_EXPIRY_WARNING_SECONDS` (default 1 hour). Prefers `expires_at`, falls back to the JWT `exp`, otherwise `—`.

### Upstream status page

`GET /api/upstream-status` (admin / operator) aggregates official status pages to answer "is this an upstream outage or our credential / quota problem": OpenCode Zen, Kilo, Moonshot / Kimi, MiniMax, OpenAI, Anthropic, Together AI, DeepSeek. Six normalized states (`operational` / `degraded` / `partial` / `major` / `maintenance` / `unknown`), overall takes the worst source. **Explains only, never decides**; in-memory only; fetched every `UPSTREAM_STATUS_MINUTES` (default 5), a failing source only marks its own row. HTML-only sources are not covered (Groq, Tencent Cloud, Alibaba Cloud, Huawei Cloud, SiliconFlow, Qoder, Zhipu, TRAE).

### Sidebar badges

One aggregate endpoint `GET /api/nav-badges`, polled every 60s:

| Nav item | Gate | Badge |
|---|---|---|
| Credentials | operator+ | credentials `disabled` or with `health < 0` |
| Alerts | admin | alerts still open |
| Tasks & settings | admin | tasks whose last run failed |
| Upstream status | operator+ | abnormal sources (incl. maintenance) |
| Users | admin | accounts with an activation token |
| API keys | everyone (own only) | expired keys or keys expiring within 7 days |
| Model list | operator+ | stale snapshot (boolean text) |

- **Trimmed by role**: the backend only sends keys you may see; absent = not permitted (not zero); the credential badge is not sent to viewers. **Only to-dos**: the alerts page `total` includes recovered history, the badge counts only open ones deduplicated by `(rule, scope)`; tasks use "last run failed". **Credential badge ≠ `/healthz` ready count** (the latter ignores health, so quota-exhausted credentials still count as `ready`). Alert badges rebuild from unresolved DB rows at startup. **Stale catalog**: never fetched does not count; more than 2× `OPENROUTER_CATALOG_MINUTES` without a refresh does.

## Stats

### Scope

Default is the **last 24 hours** (also 7 / 30 days, all time, custom). Custom uses two `datetime-local` inputs, either may be empty; start not earlier than end invalidates the window. Every endpoint accepts `until` (epoch seconds, half-open `[since, until)`).

- **Failure types** (`CONTROLLED_ERROR_TYPES`): the closing row carries the **real attribution of the last error** — `model_unavailable` / `rate_limit` / `endpoint_rate_limited` (the whole endpoint is rate limiting this caller, e.g. TRAE `llm_utils_chat` `4011`: switching accounts or re-login does not help; zero account penalty, skip the channel on hit) / `upstream_timeout` / `network_error` (local DNS / connect failure, no cooldown) / `context_overflow` (11115) / `model_capability` (CodeArts 001001020) / `model_not_found` (retired model, distinct from "bad request") / `truncated_stream` (stream closed cleanly before any terminal event) / `empty_output` (upstream reached terminal state with no content / reasoning / tool calls / usage — recorded as a failure only after one same-credential retry, zero cooldown) / `unclassified_error` (escaped exceptions `_classify` returns None for, including local `OSError`s such as disk full or fd exhaustion — recorded with zero cooldown, attributed separately from `upstream_protocol` so operators do not always chase the upstream) / `upstream_error` (abnormal stream end: after FINISH the upstream `finish_reason` normalises to `error` / `network_error`, which used to be recorded as a success row; now `ok=0` with this enum, zero cooldown — cooldown cost is the minimum S, the credential is not cooled, cooldown expiry is not extended, and the health tier is not lowered. `truncated` and unknown `finish_reason` attribution is unchanged; non-streaming paths are unaffected). Only when **no credential was ever selected** does it fall back to `no_healthy_credential`. External codes are identical; only stats semantics differ.
- **Request ID**: responses carry `X-Request-ID`; a valid inbound value is reused, otherwise generated (`[A-Za-z0-9._:-]`, 1–128 chars); stored in `usage_events.request_id` and **never forwarded upstream**. **Attempt-chain headers** (only with `EXPOSE_UPSTREAM_HEADERS=true`, off by default): `X-Upstream-Attempts` = credentials actually tried, `X-Upstream-Degraded` = whether `MODEL_FALLBACK_GROUPS` fallback was used. When off, the middleware strips same-named headers (including forged values from upstreams or middleboxes). Off by default because these headers hand out pool size, cost and routing fingerprints. For streams they only reflect attempts **before** the response head is sent; later rotations cannot rewrite an already-sent head.
- **Content-refusal freeze**: upstream content-safety refusals (CodeBuddy / WorkBuddy Code `11128`, CodeArts `81011`) do not rotate or cool a credential; a hit is attributed to the requester (username first, API Key id otherwise). The usage row carries its own controlled `content_rejected` error type and is **excluded from the success-rate denominator** (the refusal is about the user's content, not upstream health: it contributes `0` to `usage_hourly.requests`, so success rate and chart ratios never include it, while per-row counts still show up in failure attribution for appeals; `content_rejected` detail rows are retained permanently regardless of `RETENTION_DAYS` and are only removed by an explicit `--yes` purge after confirming a backup). `scripts/cleanup_invalid_stats.py` only touches `invalid_request` and additionally skips any group whose provider has an `access_freezes` hit within `FREEZE_WINDOW_SECONDS` (default 60s) of that group's ts range, so historical `invalid_request` rows from content refusals are never deleted as no-op calls. Once `ACCESS_FREEZE_THRESHOLD=N` (default `0` = record only) is reached, requests from that requester × provider get `403 provider_access_frozen` before reaching upstream; `GET /api/access-freezes` shows hits/frozen state and `POST /api/access-freezes/unfreeze` clears it (operator+, audited). Hit rows share the detail retention (`RETENTION_DAYS`, 45 days); the list filters and pages in SQL.
- **Credit**: CodeBuddy / WorkBuddy Code uses upstream truth; TRAE is derived from official unit prices and marked `≈` (`src/provider/trae/pricing.py`, unlisted models are not derived). Backfill with `scripts/backfill_trae_credit.py`.
- **TRAE cache is no longer reported**: since 2026-10 TRAE returns `cache_read_input_tokens` as a constant 0 and `prompt_cache_pool_record` as null, yet the **cache discount still applies**. This service records such "unreported" values as NULL (no lying) and shows an **`≈` derived cache rate** (the stored value stays NULL, never counted as reported); credits / cost are estimated with a **calibratable assumed hit ratio** (`TRAE_ASSUMED_CACHE_RATIO`, default `0.95`, measured from production `credit_events` balance deltas). The periodic *cache-ratio calibration* task runs every `CACHE_RATIO_INTERVAL_MINUTES` (default 6h) and re-derives the real ratio from the last 7 days of balance deltas against tokens **over the whole window** (bucketing by UTC day misaligns deltas and tokens); it writes back only when the drift is ≥0.01. **Historical rows**: run `scripts/normalize_trae_cache.py` once to turn post-cutoff zeros into NULL (preview by default, `--apply` writes), then `backfill_trae_credit.py --apply` / `backfill_cost.py --provider trae --apply` to re-estimate credits and cost with the assumed ratio (scoped to the channel so other channels' historical cost is left alone).
- **Cost (estimated ≈)**: tokens × public list price, not the actual upstream charge. `(input−cached)×input + cached×cache + output×output` in USD → converted to CNY at write time using `USD_CNY_RATE`; history is not recomputed. Unmatched models are not priced (cost is a lower bound); channel-specific ids map to base models only via explicit equivalence rules. **Cache hit rate**: cached tokens ÷ input tokens **of requests that reported cache details** (one decimal). Unreported channels / requests stay out of the denominator (otherwise one huge input drags the whole figure to 0); all-unreported or zero denominator → `—`.
- **Output speed** = total tokens ÷ total generation time (not an average of per-request ratios). Two views: **body speed** `output_tokens - reasoning_tokens` and **total throughput** including reasoning. Only successful requests routed through this service with ≥1 output token; generation time = `latency_ms - ttfb_ms`; samples under 200ms or above 1000 tok/s are dropped. No samples → estimated mode (prefixed `≈`); neither → `—`. **Charts**: requests / tokens / cost / cost per request / latency / TTFB / success rate / cache hit rate. Derived metrics are `sum ÷ sum`, no samples render as `—` (gap) not 0; latency and TTFB also get a percentile chart (P50 + P95 from details, 45 days only). The time axis is filled hourly. Out-of-domain `metric` is an explicit 400; an invalid custom range pauses fetching.
- **Compression gains panel**: trigger counts (tool output / context trimming), characters and tokens saved (lower-bound estimate), the concurrent prefix-cache hit rate, and both compression switches, on one screen. Savings must be read next to the cache cost, otherwise "keep it on or turn it off" is unanswerable; `GET /api/stats/compression?since=&until=` (operator+, hourly buckets summed over the same window as the overview; omit both ends for the lifetime total). Hourly buckets and lifetime totals are persisted to `DATA_DIR/compress_buckets.json` (60s throttle, flushed on shutdown), surviving restarts for 45 days. **Failure details can be deleted by ops scripts (irreversible)**: failure attribution aggregates `ok=0` rows straight from the detail table, so there is no separate table to clear — if "why is the failure panel empty" or "why did the historical success rate change", first check whether somebody ran a delete-details script rather than suspecting a scope change. Three scripts **really delete** `usage_events` rows with `ok=0` (successful rows are never touched) and, in the same transaction, recompute `usage_hourly` / `usage_hourly_dim` and drop orphan rows in the hours covered by the delete that no longer have matching details:
  - `scripts/cleanup_invalid_stats.py`: conservative, deletes only `invalid_request` groups where this upstream never succeeded for the model while the other upstream did; confirm with `--apply`.
  - `scripts/purge_failure_stats.py`: deletes by explicit `--provider` / `--error-type` / `--days` conditions; `--all` deletes every failure detail unconditionally and is the most dangerous, requiring `--apply --yes` together. The `--days` cutoff is rounded up to the whole hour; hours whose details are already incomplete are skipped (the rollup keeps its old value and a warning explains the skip). **`content_rejected` is the per-row evidence for content-refusal appeals** (the real attribution lives in `access_freezes`): **whenever this delete actually covers it** (decided by whether that `error_type` shows up in the preview groups, so `--provider` / `--days` hits count too) a warning line is printed to stderr, and `--apply` additionally requires `--yes` — without it the script exits with code 2 and deletes nothing; an explicit `--error-type content_rejected` without `--yes` is rejected before the database is even opened. Afterwards it also notes that `access_freezes` counts are kept (matching the protection `cleanup_invalid_stats.py` applies to the same data).
  - `scripts/cleanup_orphan_dim.py`: clears only orphan failure groups in `usage_hourly_dim` without touching details; a **one-off historical repair tool** — `scripts/_common.sync_hourly` already clears orphans for the same hour range on every detail delete, so it needs no routine run. Confirm with `--apply`. It also removes historical test/load-test rows whose model **exactly equals** the whitelist (`does-not-exist`) from `usage_events` / `usage_hourly` / `usage_hourly_dim` (no fuzzy matching, other models untouched); the default `--dry-run` only lists candidates and counts. `glm-latest` is a real channel model (kilo success rows) and is **not** whitelisted, so its stats are kept (COD-357); use a separate database or API key for load tests and integration runs so test traffic never pollutes the production failure-attribution panel.
  - `scripts/cleanup_stale_blocked.py` (**the fourth cleanup script**): it really deletes **`credential_model_cooldowns`** rows with `reason='blocked'` whose model is absent from that channel's model catalog (`data/model_catalog.json`) — those rows are fan-out noise: the channel never had the model, so the cache blocks nothing. It never touches `usage_events` and changes no rollups (negative cache is not part of the stats). Preview by default; confirm with `--apply` (back up first, then delete; a failed backup deletes nothing and exits non-zero). Its evidence reads `credential_model_cooldowns` (not the three detail tables) and it uses the same four-state conclusion and exit codes as the other three; no catalog snapshot means no criterion, handled as "no data · undecidable".
  - All four **preview by default and never write**; add `--apply` once confirmed (they back up before writing; `purge_failure_stats.py --all` additionally needs `--yes`, while `cleanup_stale_blocked.py --all` just widens the negative-cache delete to rows whose model *is* in the catalog and needs no `--yes`). Deletion is irreversible: the failure details are gone, the rescue count (`failures − rescued`) with them, and that hour's `requests` drop while the success rate "improves" — the inevitable result of deleting data. **A delete permanently rewrites the hourly rollups and success-rate history**. `--apply` also writes one audit record in the same transaction as the delete (actions `stats.purge_failure` / `stats.cleanup_invalid` / `stats.cleanup_orphan_dim` / `stats.cleanup_stale_blocked`, `actor` recorded as `system:script:<script name>`, `detail` carrying the eight keys `filter` / `deleted` / `now` / `backup` / `db` / `groups` / `range` / `script` (`purge_failure_stats.py` adds the optional `skipped_hours` key: ISO8601 UTC hour strings, `[]` when nothing was skipped, answering "which hours' rollups did not follow their details"), where `db` and `backup` are absolute paths in the same directory, `groups` records the matched groups and the deleted count per group, `range` records the filter lower bound and the matched time range, and `script` records the script name) — "which database was hit, what was deleted, under which conditions, and which backup exists" is answered straight from `audit_events` (`select action, detail from audit_events where action like 'stats.%'`), while rolling back still relies on that backup (its path is in `detail.backup`).

- **Failure trend vs failure attribution (an explainable gap)**: `GET /api/stats/error-trend` sums `requests - ok_count` over the permanent `usage_hourly_dim` rollup and **never filters** history (filtering would delete data); attribution (`GET /api/stats/errors`) drops `client_disconnect` (the client closing the page) and lists it separately. The trend response therefore adds a `client_disconnect` total and a `non_upstream` flag on every `error_types[]` entry, so `failures − client_disconnect` reconciles with attribution once the windows match — the defaults differ (trend 7 days, attribution 24 hours). Account probe rows (`system:account_probe`) are **also counted here**: their failures land in the main series at their real hour bucket and cannot be split out.

### Credits and check-in records

- **Change ledger** (arrow after the quota figure) = **net change between two quota probes**, not per-action attribution (check-in, growth and chat all move the balance and upstream logs nothing → the UI says "net change"). The first probe only establishes a baseline; unchanged balances are not recorded; a change to "unknown" is recorded without a delta; retained 45 days (`RETENTION_DAYS`). **Split by ledger**: entries carry `ledger` (`pool` / `credits`); CodeArts and Raccoon use `credits` (both are credit-based), everything else `pool`. `GET /api/credentials/{id}/credit-events?ledger=`. **Check-in records** (*More → Check-in records*) = the check-in audit log, one row per round (time / result / credits claimed / upstream business code / message / trigger), retained 45 days (`RETENTION_DAYS`); `GET /api/credentials/{id}/checkin-events?limit=`. This is the **per-action result**, independent of balance diffs, so "shows success but no credits" can be checked directly against the upstream reply.
- **Availability timeline** (*credential detail → View timeline*) = history of state transitions (cooldown start / cooldown end / hard failure / revived / enabled / disabled), each row carrying the model (for model-level cooldowns), a redacted reason, a readable detail and the triggering request ID; `GET /api/credentials/{id}/timeline?since=&until=&limit=` (operator+), retained 30 days. Complements the **current state** in `credential_model_cooldowns`: answering "why was this credential unavailable at 14:00 yesterday" no longer requires digging through server logs. **Today's check-in summary**: `GET /api/credentials` attaches `checkin_today` (the latest entry for today from the local audit log, `null` if none). `null` means "no conclusion yet" (task not due / paused / channel has no check-in), not failure.

### Grouping

Four tabs (channel / model / user / credential) sharing one table (channel / requests / credit / cost / tokens / speed / average latency / P95 latency), endpoints `GET /api/stats/by-provider|by-model|by-user|by-credential`. **Latency percentiles P50 / P90 / P95 / P99** (default P95, nearest-rank). User / credential dimensions are admin / operator only.

- **Scope differences**: channel / model / user read hourly rollups (permanent, last 5 minutes not yet included); credentials read the detail table (45 days only). **Latency**: successful requests only. Average = `latency_sum ÷ successes`; percentiles come from details (45 days). Rows with `ttfb_ms = NULL` are ranked independently.
- **Failure attribution** (`GET /api/stats/errors`, operator+, details can be permanently deleted by ops scripts — see "Scope"): aggregates `ok=0` by `(channel, model, error type)`, returning failures / **unrecovered** / latest failure (desc, `limit` ≤5000). **Row policy**: hard failures (`credential_unavailable` / `account_restricted` / `invalid_request` / `model_capability`) write one row per attempt; other categories write one closing row per request. A successful row for the same user and `request_id` counts as recovered. Special cases: a 401 becomes `credential_unavailable`, **but when quota exhaustion is proven** (officeace `401 APIG.1009`) it is reclassified as `CREDIT` (cooldown to 04:00 next day, no hard disable); `11140` → `account_restricted` (2h account cooldown; a channel-wide backoff only when every credential on that channel is hit within 10 minutes); `11102` / `11158` → `model_not_found` (negative cache, no account cooldown); `11115` → `context_overflow` and `001001020` → `model_capability` (no credential penalty); `001001044` → `invalid_request`. When no credential was selected the row names the **candidate channel**. Full taxonomy and cooldown durations: TECHNICAL.md §3.2. **Account probe rows are included**: an `ok=0` row written by the admin *probe* button (`username=system:account_probe`) shows up in this ranking, and neither this endpoint nor the trend has a probe dimension to split it out — a single probe failure is not a channel outage.
- **Drill-down**: clicking a group row filters details by it, conditions stack; `GET /api/stats/events` accepts `provider` / `model` / `credential_id` (AND) plus `ok=0`. **Merged columns**: tokens, latency, speed, channel / credential are each one column, expandable on hover; the merged header offers a sub-column sort (`sort=cache_rate` / `tps_visible` / `tps` / `provider` / `credential`). **CSV export**: `GET /api/stats/events?format=csv`, UTF-8 BOM, `\r\n`, ISO 8601 UTC; cells starting with `= + - @` get a leading quote to prevent formula injection. Up to 10000 rows, truncation sets `X-Export-Truncated: 1`. **Live stream**: `GET /api/stats/events/stream` (SSE) pushes newly persisted requests, the UI keeps the last 50. Payloads omit credential nicknames (the server adds them for admin / operator); each subscriber has a 200-event buffer, concurrency capped at 8 (429 beyond), 15s comment keep-alive. **Recompute history** (**required** when upgrading to v45 or later, or verify the automatic backfill already ran): `uv run python scripts/rollup_hourly.py --apply` (preview by default, backs up before writing, idempotent).
  - **Automatic backfill since v45**: on startup the service detects "`usage_hourly_dim` empty while `usage_events` has rows" and runs one full rollup in the background (non-blocking, idempotent), so pre-upgrade history still inside the detail retention window lands in the table without any manual command. Once it finishes the condition no longer holds, so later startups skip the full scan.
  - The stats page shows a notice plus a "Recompute history" button when data is missing (operator+, the recompute writes the `stats.hourly_backfill` audit entry); the notice can be dismissed.
  - **What cannot be recovered**: history older than the detail retention window (`RETENTION_DAYS`, 45 days by default) has neither details nor rollups, so nothing is fabricated — the backfill only covers ranges that still have details, which is why upgrading should be followed by a restart soon after.

### Sorting and pagination

- **Sorting**: clickable headers, natural first direction (numeric desc, text asc), click again to flip; the backend accepts `sort` (allowlisted) and `order`, invalid values fall back silently. Applies to `/api/credentials`, `/api/users`, `/api/api-keys`, `/api/audit`, `/api/alerts`, `/api/model-catalog`, `/api/credentials/{id}/credit-events`, `/api/credentials/{id}/accounts`, `/api/stats/by-*`, `/api/stats/events`. **Pagination**: `page N / M`, 10 / 20 / 50 / 100 per page (default 50); the backend takes `limit` + `offset` and returns the filtered `total`. Grouped tables (credentials page, stats group table) are not paginated.

## Background tasks and alerts

Fourteen tasks run through `TaskRunner`, failures isolated: quota probe, token pre-refresh, check-in, growth center, activity reporting, detail cleanup, DB backup, channel model refresh, catalog refresh, ops alerts, upstream status, active model probing, OTLP metric export, cache-ratio calibration. The *Tasks & settings* page shows last run / result / error (30s refresh; runtime state is per-process); each card has *Run now* (admin + CSRF) which bypasses the time window but not the switch, and reports `busy=true` instead of queueing.

- **Activity reporting** (off by default): `ACTIVITY_REPORT_ENABLED=true` sends one `chat_request_send` per account daily at `ACTIVITY_REPORT_HOUR` (default 10) to keep streaks alive; unrelated to credits or scheduling; applies to CodeBuddy and the international site. **Risk**: upstream terms forbid scripting activity data (penalty: disqualification + clawback); off by default. **Growth center** is CodeBuddy-only, period `GROWTH_INTERVAL_MINUTES` (default 60).

### Operations alerts

Ten rules feed `alert_events` (`/alerts`, admin only):

| Rule | Condition |
|---|---|
| `pool_empty` | ready count below `ALERT_POOL_READY_MIN` |
| `task_failed` | a task failed `ALERT_TASK_FAILURES` times in a row |
| `token_expiring` | token lifetime within `ALERT_TOKEN_EXPIRY_HOURS` (**silenced when a channel's lifetime is ≤ that window**, so the condition isn't permanently true — e.g. CodeArts 2h STS, MiniMax Code ~12h) |
| `error_rate` | failure ratio in the window reaches the threshold with enough samples |
| `key_burst` | one key's token usage in the window reaches the threshold (abuse / leak signal) |
| `off_hours` | requests outside working hours reach the threshold |
| `budget` | monthly cost reaches a level of `ALERT_BUDGET_CNY`; only the highest level is reported, 100% is critical |
| `channel_dead` | a channel's requests in the window reach the threshold with **zero successes** (catches a whole channel dying, which fallback would dilute) |
| `checkin_failing` | the last N check-in rounds for one credential all failed (covers "task succeeded, upstream said no") |
| `credit_expiring` | a `quota_expiry_ladder` entry expires within `QUOTA_EXPIRY_WINDOW_SECONDS` with remaining > 0, grouped by credential + expiry tier; skipped when expired / remaining 0 / ladder or window unset |

- **Silence window**: one DB row / push per `(rule, object)` **per alert episode** — until the alert is confirmed resolved (writes `resolved_at`) further hits only count as `suppressed`, no reminder rows are written even after the window passes; `ALERT_SILENCE_MINUTES` is an extra lower bound (`0` = disable suppression entirely, every round records/pushes, for debugging); a fresh hit after a recovery starts a new row. The background-failure ledger (`task_failed` scopes `quota_probe:` / `refresh:` / `model_probe:`) likewise records one row per episode until the task succeeds once and clears the aggregate. **Hysteresis**: alert after N consecutive hits, resolve after M consecutive misses; resolving stamps `resolved_at` on all open rows for that `(rule, object)` and emits a `status="resolved"` webhook. **Multiple sinks**: generic webhook (full JSON + signature), Feishu bot and Slack incoming webhook may be configured together; one failing does not block the others but marks delivery as failed overall. **Self-healing**: hysteresis counters live in-process, "which alerts are open" is rebuilt from the DB. Manual *Mark resolved* needs admin + CSRF + audit. Retention matches details (`RETENTION_DAYS`, 45 days).

### Backup and restore

**Automatic backup** (`BACKUP_INTERVAL_MINUTES`, default daily) writes a consistent snapshot into `DATA_DIR/backups/`, keeping the last `BACKUP_KEEP` copies (default 7). It uses `VACUUM INTO` (plain `cp` under WAL loses uncheckpointed transactions), runs `PRAGMA integrity_check` immediately and deletes the artifact on failure; files are `0600`, the directory `0700`; failures only log.

```bash
uv run python scripts/backup_db.py                 # back up, keep 7
uv run python scripts/backup_db.py --keep 14       # keep 14 (0 = never prune)
uv run python scripts/backup_db.py --out /path/dir
```

**Purging failure details (`usage_events.ok = 0`)**: never preview or delete against the live production DB. The order is fixed: snapshot → read-only preview → human confirmation → `--apply` on a snapshot copy.

```bash
uv run python scripts/backup_db.py                                     # 1. consistent production snapshot
uv run python scripts/purge_failure_stats.py --db <snapshot> --provider qoder   # 2. read-only preview (groups / rows / time range)
uv run python scripts/purge_failure_stats.py --db <snapshot copy> --provider qoder --apply   # 3. apply after confirming
```

Preview is read-only by default (`mode=ro`: no file writes, no WAL, no backup artifact) and prints row counts plus earliest/latest timestamps per provider + model + error type. **An empty local DB (or a backup holding only `log_events`) previewing "0 rows in every group" is baseline evidence only, never a "nothing to purge" conclusion** — take a production snapshot first.

All four cleanup scripts first collect read-only evidence — absolute DB path, file size, mtime and row counts of `usage_events` / `usage_hourly` / `usage_hourly_dim` (three detail-deleting scripts) or `credential_model_cooldowns` (`cleanup_stale_blocked.py`) — and then print one of four conclusion states (same contract in all four scripts): `empty_dataset` "无数据·无法判定" (exit 3, the local DB is empty and proves nothing; not a script failure), `no_matches` "有数据·无需清理" (exit 0, data present but nothing matched, and the arguments are valid), `invalid_arg` "参数取值无效" (exit 2: either checked after opening the DB — `--provider` is not among the DB's `DISTINCT provider`, or `--error-type` is not in the `CONTROLLED_ERROR_TYPES` whitelist, a typo must never read as "already clean", the empty-DB case included — or an illegal/invalid explicit `--state` value, same contract in all four scripts, no `IndexError`) and `matches` "有待清理行" (exit 4, data present and rows are pending, both in preview and `--apply`). `invalid_arg` uses exit 2 (same code as argparse usage errors), so a mistyped argument is distinguishable from "there really is nothing to purge". Empty DBs and no-match runs never write `audit_events`.

**Production inspection snapshot (Docker named volume, COD-342)**: the in-repo `data/coding2api.sqlite3` is a dev baseline (all three usage tables empty, only `log_events`), so previewing it yields only `empty_dataset` (COD-292). **Never preview against the in-repo empty `data/` DB.** The production DB lives in the running container `coding2api-coding2api-1`'s named volume `coding2api_coding2api-data` (in-container `/app/data/coding2api.sqlite3`). Inspection always follows "consistent in-container snapshot → pull a host temp copy → `mode=ro` read-only preview → delete afterwards":
```bash
# 1. VACUUM INTO a consistent snapshot inside the container (do NOT docker cp the live WAL DB: un-checkpointed txns would be lost)
docker exec coding2api-coding2api-1 python scripts/backup_db.py --keep 7
# 2. Pull the newest snapshot to the host (inspection temp copy + periodic backup into a host dir)
mkdir -p data/tmp data/backups
SNAP=$(docker exec coding2api-coding2api-1 sh -c 'ls -t /app/data/backups/coding2api-*.sqlite3 | head -1')
docker cp "coding2api-coding2api-1:$SNAP" data/tmp/prod-snapshot.sqlite3   # inspection temp copy
docker cp "coding2api-coding2api-1:$SNAP" data/backups/                     # periodic backup kept on host
# 3. Read-only preview (mode=ro: no DB writes, no migration, no touching the docker volume)
uv run python scripts/purge_failure_stats.py --db data/tmp/prod-snapshot.sqlite3 --all
# 4. Delete the temp copy (data/tmp/ is never committed; never overwrite the in-repo data/coding2api.sqlite3)
rm -f data/tmp/prod-snapshot.sqlite3
```
Production row-count baselines: `usage_events≈205446`, `usage_hourly=3552`, `usage_hourly_dim=6671`, `alert_events≈743`, `audit_events≈362`. A preview returning these non-empty numbers instead of `empty_dataset` confirms you are reading production data. The temp copy is opened read-only and deleted afterwards: no writes to the production DB in the docker volume, no migration, and the container `coding2api-coding2api-1` keeps running.

Restore (**stop the service first**):

```bash
uv run python scripts/restore_db.py data/backups/coding2api-20261014-030000.sqlite3            # preview: validate only
uv run python scripts/restore_db.py data/backups/coding2api-20261014-030000.sqlite3 --apply    # validate → safety copy → atomic swap
```

Flow: integrity check → `.pre-restore-<timestamp>` copy of the live DB → atomic swap → remove `-wal` / `-shm`. **Restart afterwards.** The admin *Backup & restore* page offers the same: `GET /api/backups`, `POST /api/backups`, `GET|DELETE /api/backups/{name}`, `POST /api/backups/restore?filename=…` (upload → validate → stage at `DATA_DIR/restore/pending.sqlite3`; **the live DB is not swapped while running** — it is swapped at the next startup before connections open; a failing pending file is kept as `.rejected-*` and the current DB is used).

## Configuration

The authoritative list is `src/config.py`; every item is passed through `docker-compose.yml`. Inside a container use `HOST` / `PORT` to change the listen address.

| Variable | Default | Notes |
|---|---|---|
| `APP_SECRET` | **required** | Credential encryption key, ≥16 chars; losing it loses all credentials. Low-entropy and known placeholder values are rejected. **Changing it makes stored credentials undecryptable**: re-encrypt first with `scripts/rotate_app_secret.py` (downtime + backup) |
| `ADMIN_USERNAMES` | empty | Bootstrap only (while no active admin exists): promoted to `admin` on first start |
| `USERS_FILE` | `secrets/users.txt` | Bootstrap only: legacy user file, imported once |
| `PUBLIC_BASE_URL` | `http://127.0.0.1:8000` | Browser-reachable base; TRAE login callback; HSTS over https. Does not control session cookie `Secure`. Loopback / `0.0.0.0` → callback base falls back to the request origin |
| `DATA_DIR` | `./data` | SQLite and runtime data directory. **Bare-metal** uses `./data`; **Docker deploys use the named volume `coding2api-data`** (mounted at `/app/data` in the container) — do not bind-mount the host directory; see "Deployment notes" (SQLite on virtiofs corrupts the database) |
| `DEFAULT_MODEL` | `deepseek-v4.1-flash` | Used when the model is empty / `auto` |
| `QUOTA_PROBE_MINUTES` | `60` | Quota probe period (min 1) |
| `REFRESH_INTERVAL_MINUTES` | `30` | Token pre-refresh period (min 5) |
| `MODEL_CATALOG_MINUTES` | `30` | Channel model list refresh period (min 5) |
| `OPENROUTER_CATALOG_MINUTES` | `1440` | Catalog refresh period (min 60) |
| `OPENROUTER_MODELS_URL` | `https://openrouter.ai/api/v1/models` | Catalog source (public); restart to change |
| `TOOL_OUTPUT_COMPRESS_ENABLED` | `false` | Compress long plain `role=tool` text (strip ANSI + fold repeats); hot-reloadable |
| `TOOL_OUTPUT_COMPRESS_MAX_CHARS` | `8000` | Compression threshold, `≤0` disables; hot-reloadable |
| `USD_CNY_RATE` | `6.70` | Cost estimate FX rate; hot-reloadable, affects future writes only |
| `GROWTH_INTERVAL_MINUTES` | `60` | Growth center period (min 5) |
| `GROWTH_IRREVERSIBLE_ACTIONS` | `true` | Allow lottery / streak exchange / blind boxes / makeup cards |
| `ACTIVITY_REPORT_ENABLED` | `false` | Activity reporting, off by default |
| `ACTIVITY_REPORT_HOUR` | `10` | Local hour window for activity reporting |
| `CHECKIN_TIMES` | `""` | Check-in times `HH:MM` comma-separated; empty = every 10 minutes all day. Hot-reloadable |
| `CHECKIN_JITTER_MINUTES` | `0` | Random early jitter in minutes; hot-reloadable |
| `CHECKIN_SKIP_PROVIDERS` | `""` | Channels to skip for check-in (e.g. `raccoon`); chat unaffected. Hot-reloadable |
| `LOG_BUFFER_LINES` | `500` | Server log page buffer; `0` disables the page. Hot-reloadable |
| `LOG_PERSIST_LINES` | `2000` | Log persistence rows (`log_events` ring); `0` disables. Hot-reloadable |
| `ALERT_ENABLED` | `true` | Ops alerts switch |
| `ALERT_WEBHOOK_URL` | empty | Generic webhook, comma-separated (≤16, http(s) only, private / loopback rejected against SSRF), signed with `X-Coding2API-Signature` |
| `ALERT_FEISHU_WEBHOOK_URL` | empty | Feishu bot (`msg_type=text`), same URL validation |
| `ALERT_SLACK_WEBHOOK_URL` | empty | Slack incoming webhook (`{text}`), same URL validation |
| `ALERT_INTERVAL_MINUTES` | `5` | Alert evaluation period |
| `ALERT_SILENCE_MINUTES` | `30` | Suppression lower bound (an alert episode never records/pushes twice); `0` disables suppression (debug only) |
| `ALERT_FOR_TICKS` | `1` | Hits before alerting |
| `ALERT_CLEAR_TICKS` | `2` | Misses before resolving |
| `ALERT_POOL_READY_MIN` | `1` | Pool-empty threshold; `0` disables |
| `ALERT_TASK_FAILURES` | `3` | Consecutive task failure threshold; `0` disables |
| `ALERT_TOKEN_EXPIRY_HOURS` | `24` | Token remaining-hours threshold; `0` disables |
| `ALERT_ERROR_RATE_THRESHOLD` | `0.5` | Error-rate threshold; `0` disables |
| `ALERT_ERROR_RATE_MIN_REQUESTS` | `20` | Minimum samples |
| `ALERT_ERROR_RATE_WINDOW_MINUTES` | `15` | Error-rate window |
| `ALERT_KEY_BURST_TOKENS` | `0` | Per-key burst threshold (tokens); `0` disables |
| `ALERT_KEY_BURST_WINDOW_MINUTES` | `15` | Per-key window; `0` disables |
| `ALERT_CHANNEL_DEAD_MIN_REQUESTS` | `20` | Minimum requests for the zero-success rule; `0` disables |
| `ALERT_CHANNEL_DEAD_WINDOW_MINUTES` | `60` | Zero-success window |
| `ALERT_CHECKIN_FAIL_MIN_STREAK` | `3` | Consecutive failed check-in rounds; `0` disables |
| `ALERT_CHECKIN_FAIL_WINDOW_HOURS` | `24` | Check-in failure lookback |
| `ALERT_OFF_HOURS_START` / `_END` | `0` / `0` | Working hours `[start, end)` local time, may wrap midnight; equal = disabled |
| `ALERT_OFF_HOURS_MIN_REQUESTS` | `0` | Off-hours request threshold; `0` disables |
| `ALERT_BUDGET_CNY` | `0` | Monthly cost budget in CNY; `0` disables. Priced details only |
| `ALERT_BUDGET_LEVELS` | `50,80,95,100` | Budget levels; only the highest is reported, 100% is critical |
| `BACKUP_INTERVAL_MINUTES` | `1440` | Backup period (min 60) |
| `BACKUP_KEEP` | `7` | Backups retained; `0` = never prune |
| `RETENTION_DAYS` | `45` | Detail and ops-record retention in days; shared by audit / check-in / credit ledger / alerts / growth / logs / content freezes. Hourly rollups are permanent |
| `UPSTREAM_STATUS_ENABLED` | `true` | Upstream status page switch |
| `UPSTREAM_STATUS_MINUTES` | `5` | Status fetch period (min 1) |
| `UPSTREAM_STATUS_TIMEOUT_SECONDS` | `10.0` | Per-source HTTP timeout |
| `MODEL_PROBE_MINUTES` | `0` | Active probe period (`0` = off). Success restores the model and clears the negative cache; nothing else ever disables. Hot-reloadable |
| `QUOTA_EXPIRY_WINDOW_SECONDS` | `129600` | Primary expiry window for ordering; `≤0` disables |
| `QUOTA_EXPIRY_SECONDARY_WINDOW_SECONDS` | `604800` | Secondary expiry window; `≤0` disables |
| `CONVERSATION_STICKY_SECONDS` | `3600` | Conversation stickiness TTL. Priority: body session id > request header > message-prefix fingerprint; pins win. `≤0` disables |
| `MODEL_BLOCKLIST` | see `src/config.py` | Listing blocklist (fnmatch, display only), matched against normalized names |
| `TRAE_ACCOUNT_IDENTITIES` | `0` | Access identities owned by this TRAE account (`0` = free tier; `1/2/3/5/100` = paid/team/internal). Member-only models whose whitelist excludes these identities always fail with 1005, so they are filtered at fetch time; empty = no filtering. Hot-reloadable |
| `TRAE_ASSUMED_CACHE_RATIO` | `0.95` | Assumed cache-hit ratio (`[0,1]`) when TRAE does not report cache; affects credit / cost estimation only, reports still store NULL. Hot-reloadable, written back by the calibration task |
| `CACHE_RATIO_INTERVAL_MINUTES` | `360` | Cache-ratio calibration period (min 60). Re-derives the real ratio from the last 7 days of balance deltas over the whole window; writes back only on ≥0.01 drift. Hot-reloadable |
| `MODEL_FALLBACK_GROUPS` | `""` | Cross-channel fallback groups: `name=member1,member2;…`. Empty = disabled |
| `ALLOWED_HOSTS` | empty | Host allowlist (DNS rebinding defense) |
| `ALLOW_TEST_HOST` | `false` | Allow `testserver`, tests only |
| `CORS_ALLOW_ORIGINS` | empty | Cross-origin allowed origins (comma-separated full origins, e.g. `https://chat.example.com`). Empty = CORS fully off (default). When set, only exactly matching origins get `Access-Control-Allow-Origin` (no `*`, no subdomain wildcards); OPTIONS preflight is answered 204 by the middleware before authentication, real requests keep their auth and 4xx/5xx responses carry the header too. **Scope is `/v1/*` only, with `Authorization: Bearer` / `X-Api-Key` auth; `Access-Control-Allow-Credentials` is never sent, and the admin API is same-origin only** |
| `TRUST_PROXY` | `false` | Trust `X-Forwarded-For`; only behind exactly one trusted proxy |
| `TRUSTED_PROXIES` | empty | With `TRUST_PROXY=true`, only parse XFF from peers in this list (IP/CIDR, comma-separated); empty = any peer |
| `REQUIRE_TRUSTED_PROXIES` | `false` | When `true`, `TRUST_PROXY=true` with an empty/unparsable list makes startup fail. Default `false` keeps existing "empty list" deployments working; doctor still reports a WARN |
| `BLOCKED_IPS` | `""` | Site-wide IP blocklist (IP/CIDR, comma-separated): a match returns 403 before authentication and applies to every path. Independent from the per-key `allowed_ips` allowlist (that one is per key, empty = allow; this one is site-wide, empty = block nothing). Not a replacement for a reverse proxy / firewall — the read path **fails open**; hot-reloadable |
| `ENABLE_DOCS` | `false` | Expose `/docs` and `/openapi.json` |
| `DUMP_REQUEST_BODIES` | `false` | Dump raw `/v1` request bodies (contains conversations, debugging only). Hot-reloadable, dir 0700 / files 0600 / ≤200 files and ≤24h; changes audited |
| `GATEWAY_PAUSED` | `false` | Global kill switch: every key-authenticated `/v1` endpoint returns 503 (`code=service_paused`), admin console unaffected. Hot-reloadable, audited and logged as WARNING |
| `GATEWAY_PAUSE_REASON` | empty | Pause reason, logs and audit only (never echoed to callers) |
| `LOG_LEVEL` | `INFO` | Log level; audit logs are INFO, so WARNING also silences them |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | Listen address and port (compose defaults to `0.0.0.0`); `PORT` also drives the host mapping |
| `CODEBUDDY_API_ENDPOINT` | `https://copilot.tencent.com` | Upstream address; keep the allowlist in sync |
| `CODEBUDDY_ALLOWED_ENDPOINTS` | official hosts (see compose) | Endpoint allowlist; real tokens only go to listed hosts |
| `CODEBUDDY_CLI_VERSION` | `2.190.0` | Outbound CLI version (X-IDE-Version / UA) for the China site; WorkBuddy Code 5.0 ships 2.19x, `2.107.0` works as a rollback |
| `CODEBUDDY_INTL_API_ENDPOINT` | `https://www.codebuddy.ai` | International site |
| `CODEBUDDY_INTL_CLI_VERSION` | `2.190.0` | Outbound CLI version for the international site; check npm latest before changing |
| `CODEBUDDY_INTL_ALLOWED_ENDPOINTS` | `https://www.codebuddy.ai` | International allowlist, deliberately excludes the China site |
| `ZEN_API_ENDPOINT` | `https://opencode.ai` | Zen upstream |
| `ZEN_ALLOWED_ENDPOINTS` | `https://opencode.ai` | Zen allowlist |
| `ZEN_OPENCODE_VERSION` | `1.18.0` | Gate-spoofing UA version (below the threshold → 426) |
| `ZEN_API_ROOT` | `/zen/v1` | Upstream API root; `/inference/v1` also works |
| `ZEN_MODELS_ROOT` | empty | Model list root; empty = follow `ZEN_API_ROOT`. Set `/inference/v1` when 2.x splits endpoints |
| `ZEN_CLIENT_PROFILE` | `legacy` | Client fingerprint profile: `legacy` (1.x) / `v2` (2.x) |
| `ZEN_GATE_TOOLS` | `bash,read` | Gate tools; may switch to `bash,glob,grep,read` (v2 needs only `read`) |
| `ZEN_USER_AGENT` | empty | UA template (`{version}` substituted); empty = legacy `opencode/<version>`, v2 `opencode/latest/<version>/cli` |
| `ZEN_PROBE_ENABLED` | `false` | Free-tier model probing switch. Probing really runs one inference per model and burns upstream free quota (counted per request), so enabling it makes real chats hit a permanent 429; unnecessary when the catalog carries `type`/`cost` |
| `ZEN_BRIDGE_URL` | `http://127.0.0.1:18799` | Free-tier outbound bridge (Bun sidecar) base URL. Upstream buckets the free tier by outbound TLS/HTTP stack fingerprint, Python/OpenSSL is a permanent 429, so the Bun sidecar is mandatory; empty = free tier goes direct (paid tier only). Sidecar liveness is observable: `zen_bridge.status` in `/health` (`degraded` when `down`, still HTTP 200 for liveness), `coding2api_zen_bridge_up` in `/metrics`, and the "zen sidecar" item in `uv run python scripts/doctor.py`; the image CMD restarts it within 2s of exit |
| `ZEN_BRIDGE_PROXY` | empty | Sidecar outbound proxy (e.g. `http://host.docker.internal:7897`). Free quota is also bucketed by **egress IP**: when the local IP is drained, switching egress continues to work |
| `KILO_API_ENDPOINT` | `https://api.kilo.ai/api/gateway` | Kilo upstream |
| `KILO_ALLOWED_ENDPOINTS` | `https://api.kilo.ai/api/gateway` | Kilo allowlist |
| `QODER_API_ENDPOINT` | `https://openapi.qoder.com.cn` | Qoder openapi fallback host (used when the credential declares no region); international `https://openapi.qoder.sh` |
| `QODER_GATEWAY_ENDPOINT` | `https://gateway.qoder.com.cn` | Qoder inference gateway; international `https://api1.qoder.sh` |
| `QODER_ALLOWED_ENDPOINTS` | China + international (see compose) | Qoder allowlist |
| `CODEARTS_API_ENDPOINT` | `https://snap-access.cn-north-4.myhuaweicloud.com` | CodeArts snap engine |
| `CODEARTS_ALLOWED_ENDPOINTS` | snap engine + STS + portal (see compose) | CodeArts allowlist |
| `OFFICEACE_API_ENDPOINT` | `https://agentarts.cn-southwest-2.myhuaweicloud.com` | OfficeAce control plane |
| `OFFICEACE_ALLOWED_ENDPOINTS` | `https://agentarts.cn-southwest-2.myhuaweicloud.com` | Control plane only (model gateway is issued upstream) |
| `OFFICEACE_CHAT_MIN_INTERVAL` | `0` | OfficeAce chat min interval; hot-reloadable |
| `GENERIC_API_ENDPOINT` | `""` | Generic OpenAI-compatible upstream; empty = channel disabled |
| `GENERIC_CHANNELS` | `""` | Extra generic upstream instances: `name=endpoint[#protocol];name2=endpoint2`. Each is its own provider id (separate stats / throttle bucket / `@name` suffix / credential pool); endpoints use the same `GENERIC_ALLOWED_ENDPOINTS` check. `#protocol` is `openai` (default) or `anthropic` (native `/v1/messages` with `x-api-key` + `anthropic-version`). Names must match `[a-z][a-z0-9_-]*`, be unique, and not be `generic` |
| `GENERIC_ALLOWED_ENDPOINTS` | `""` | Generic allowlist; empty = any **https** (`http://` only for loopback) |
| `GENERIC_MODELS` | `""` | Static model list when upstream has no `/models` (comma-separated) |
| `GENERIC_USER_AGENT` | `""` | Override outbound UA; empty = no custom UA |
| `GENERIC_CHAT_MIN_INTERVAL` | `0` | Generic chat min interval; hot-reloadable |
| `PROVIDER_PROXIES` | `""` | Per-channel outbound proxy; startup-time |
| `CREDENTIAL_PROXY_POOL` | `""` | Egress IP stickiness: global proxy pool (semicolon-separated), hashed per credential id; startup-time |
| `PRIVACY_RULES` | `""` | Outbound redaction rules (conn-string userinfo / emails / phone numbers / internal IPs) applied to the outbound copy only; `request.raw`, `tool_calls` arguments and JSON schemas untouched, placeholders never restored. `""` = off |
| `PRIVACY_PLACEHOLDER_ROUNDTRIP` | `false` | Works with `PRIVACY_RULES`: matches become `{{KIND_xxxx}}` placeholders and are restored in response content, reasoning and tool_calls.arguments (including streamed chunks) from a per-request map capped at 8192 entries (overflow falls back to one-way redaction). Off by default |
| `RESPONSE_CACHE_ENABLED` | `false` | Exact response cache: same API key + same model + same body (ignoring `stream` / `stream_options`) returns the previous event sequence before the first frame without touching upstream. **Exact match only** (no semantic cache, no cross-key / cross-user sharing); tool calls, in-stream errors and already-emitted responses are neither cached nor served. Hits record `error_type=cache_hit` / `usage_events.cache_hit=1` with token / credit / cost **NULL** — upstream was never called, so billing and key quotas never count a request that did not happen. The cache key includes the API key id, so keyless Playground calls bypass it. In-process LRU, cleared on restart; keep it off when compliance requires a fresh answer per prompt. Hot-reloadable |
| `RESPONSE_CACHE_TTL_SECONDS` | `3600` | Cache entry lifetime; `0` = effectively off. Hot-reloadable |
| `RESPONSE_CACHE_MAX_ENTRIES` | `600` | In-process entry cap (LRU); `0` = no caching. Hot-reloadable |
| `MODEL_CHAT_MIN_INTERVALS` | `""` | Per (channel, model) pre-flight min interval: `channel:model=seconds` (channel optional = all, model globs, `;` or `,` separated, e.g. `codebuddy:glm-*=6`). Orthogonal to the channel/credential buckets below: a model-level upstream throttle only slows the matching model. `""` = off; hot-reloadable |
| `CODEBUDDY_CHAT_MIN_INTERVAL` | `5` | CB chat throttle (per credential); hot-reloadable |
| `CODEBUDDY_INTL_CHAT_MIN_INTERVAL` | `5` | CB international throttle, independent; hot-reloadable |
| `ZEN_CHAT_MIN_INTERVAL` | `0` | Zen throttle; hot-reloadable |
| `KILO_CHAT_MIN_INTERVAL` | `0` | Kilo throttle; hot-reloadable |
| `RACCOON_API_ENDPOINT` | `https://xiaohuanxiong.com` | Raccoon upstream |
| `RACCOON_ALLOWED_ENDPOINTS` | `https://xiaohuanxiong.com` | Raccoon allowlist |
| `RACCOON_CHAT_MIN_INTERVAL` | `0` | Raccoon chat min interval; hot-reloadable |
| `RACCOON_MAX_CONCURRENCY` | `2` | Per-account in-flight cap; `0` disables; hot-reloadable |
| `RACCOON_CAPTCHA_URL` | empty | Optional claim sidecar URL (e.g. `http://host.docker.internal:8791`); empty = off and check-in only reports "claim manually on the web". Requires phone/password on the credential; the sidecar signs in to the official web UI to claim |
| `RACCOON_AUTO_LOGIN` | `false` | On-demand login when today's credits are missing, using the stored `phone`/`password`. Once per credential per day, stops on rejection. Hot-reloadable; enabling puts the password inside the `APP_SECRET` trust boundary |
| `LINGXI_API_ENDPOINT` | `https://lingxi.wps.cn` | Lingxi upstream |
| `LINGXI_ALLOWED_ENDPOINTS` | `https://lingxi.wps.cn,https://lingxi.kdocs.cn` | Lingxi allowlist (chat falls back across both hosts) |
| `LINGXI_CHAT_MIN_INTERVAL` | `0` | Lingxi chat min interval; hot-reloadable |
| `COPILOT_API_ENDPOINT` | `https://api.githubcopilot.com` | Copilot chat endpoint |
| `COPILOT_GITHUB_ENDPOINT` | `https://api.github.com` | Short-lived token exchange / quota endpoint |
| `COPILOT_ALLOWED_ENDPOINTS` | `https://api.githubcopilot.com,https://api.github.com` | Copilot allowlist |
| `COPILOT_GITHUB_CLIENT_ID` | `Iv1.b507a08c87ecfe98` | OAuth app client id for device-code login (the official VS Code extension's public value; replaceable with your own) |
| `COPILOT_CHAT_MIN_INTERVAL` | `0` | Copilot chat min interval; hot-reloadable |
| `QWEN_CODE_API_ENDPOINT` | `https://api.qwen.ai/compatible-mode/v1` | Qwen Code chat upstream |
| `QWEN_CODE_ALLOWED_ENDPOINTS` | `https://api.qwen.ai/compatible-mode/v1` | Qwen Code allowlist |
| `QWEN_CODE_CHAT_MIN_INTERVAL` | `0` | Qwen Code chat min interval; hot-reloadable |
| `MINIMAX_CODE_API_ENDPOINT` | `https://agent.minimax.cn` | MiniMax Code chat host |
| `MINIMAX_CODE_OAUTH_ENDPOINT` | `https://account.minimax.cn` | MiniMax Code login host |
| `MINIMAX_CODE_ALLOWED_ENDPOINTS` | `https://agent.minimax.cn,https://account.minimax.cn,https://agent.minimaxi.com,https://www.minimaxi.com` | MiniMax Code allowlist (OAuth tokens must not reach unauthorized hosts) |
| `MINIMAX_CODE_REGION` | `cn` | `cn` / `en`; a wrong value fails at startup (two separate account systems) |
| `MINIMAX_CODE_MODELS` | empty | Model table override, `id:name:context:output`, comma separated; empty = read the live catalog, fall back to the built-in table |
| `MINIMAX_CODE_CHAT_MIN_INTERVAL` | `0` | MiniMax Code chat min interval; hot-reloadable |
| `QODER_CHAT_MIN_INTERVAL` | `5` | Qoder throttle; hot-reloadable |
| `CODEARTS_CHAT_MIN_INTERVAL` | `5` | CodeArts throttle; hot-reloadable |
| `CODEARTS_MAX_CONCURRENCY` | `3` | Per-account in-flight cap; `0` disables; hot-reloadable |
| `CODEARTS_REQUEST_WINDOW_SECONDS` | `60` | CodeArts per-account sliding window; `0` disables; hot-reloadable |
| `CODEBUDDY_SANITIZE_CHANNEL_MARKERS` | `true` | Replace client-spoofing fingerprints and neutralize third-party agent identity/tool-guidance text in outbound message/tool text (upstream 11128 guard). **Global default**, used when the per-provider policy leaves `enabled` unset; precedence: per-credential three-state > provider policy > global env |
| `CODEBUDDY_SANITIZE_POLICY` / `CODEBUDDY_INTL_SANITIZE_POLICY` | empty | Fingerprint sanitize rule table (JSON, issue #327): `{"enabled": true\|false\|null, "rules": [...]}`. Missing/null `enabled` follows `CODEBUDDY_SANITIZE_CHANNEL_MARKERS`; a rule is `{"from": text, "to": replacement}` (`to: ""` strips it, `to: null` disables a built-in rule), or `{"from": phrase, "action": "strip_paragraph", "match": phrase, "strong": true}` to drop a whole paragraph. Built-in rules always apply; entries here only override or append. One table per site (domestic / international), hot-reloadable from the "Provider settings" page |
| `REFRESH_SKEW_HOURS` | `24` | Pre-refresh window before expiry; short-lived channels cap it themselves |
| `TOKEN_EXPIRY_WARNING_SECONDS` | `3600` | Expiry warning threshold; `≤0` disables. Display only |
| `PACER_MIN_SECONDS` / `PACER_MAX_SECONDS` | `5` / `20` | Global pacing random wait range |
| `AUTO_CONTINUE_MAX` | `10` | Auto-continue count on the same credential when `finish_reason=length`; `0` disables |
| `CONTEXT_COMPRESS_ENABLED` | `true` | Trim over-long conversations to the model input limit |
| `CONTEXT_COMPRESS_RESERVE_TOKENS` | `4096` | Output tokens reserved for the reply |
| `CONTEXT_COMPRESS_MIN_KEEP_MESSAGES` | `4` | Recent messages always kept |
| `CONTEXT_COMPRESS_SAFETY_RATIO` | `0.95` | Compression budget as a fraction of the model limit |
| `CONTEXT_COMPRESS_STICKY_ENABLED` | `true` | Sticky trimming: cut to 60% of budget and pin the window start so prefixes stay stable across turns (upstream cache hits) |
| `PREFIX_DEBUG_ENABLED` | `false` | Prefix cache diagnostics: one payload fingerprint line per request (digest only). Hot-reloadable |
| `UPSTREAM_COMPLETE_TIMEOUT_SECONDS` | `600` | Non-stream aggregate timeout; `≤0` disables |
| `STREAM_FIRST_EVENT_TIMEOUT_SECONDS` | `0` | First-event timeout (switchable before any frame). **Must stay off by default**; 60 recommended. Hot-reloadable |
| `STREAM_IDLE_TIMEOUT_SECONDS` | `0` | In-stream idle timeout (disconnect only, no switch); 300 recommended. Hot-reloadable |
| `MODEL_IDLE_TIMEOUT_SECONDS` | empty | Per-model stream idle timeout overrides: JSON object `{"model": 300, "model|effort": 600}`, positive seconds up to 3600; `model|effort` wins over `model`, unmatched falls back to the global value. Invalid values are rejected on write; dirty stored entries are ignored with a warning. Hot-reloadable |
| `STREAM_USAGE_INCLUDE` | `true` | Adds `stream_options.include_usage=true` to OpenAI-compatible streaming requests (an explicit client value is kept; Anthropic / Gemini outbounds are untouched). Without it most upstreams never report usage, leaving cost columns and key daily quotas NULL. Hot-reloadable |
| `SHORT_COOLDOWN_WAIT_SECONDS` | `60` (compose sets `0`) | Wait out short pool-wide cooldowns (≤ this value) then re-pick once; `0` = fail fast. Hot-reloadable; pair with `NONSTREAM_KEEPALIVE_SECONDS=15` for non-stream |
| `NONSTREAM_KEEPALIVE_SECONDS` | `0` | Non-stream responses switch to chunked whitespace heartbeats after N seconds; `0` = off, only needed behind CDNs, 15 recommended. Hot-reloadable |
| `MODEL_ALIASES` | `""` | Custom aliases; empty = disabled. Hot-reloadable |
| `MODEL_TIER_RULES` | `""` | Route by request traits: `background:512=cheap-model;think=…;long_context:64000=…`; empty = disabled. Hot-reloadable |
| `MAX_INFLIGHT_PER_CREDENTIAL` | `0` | Per-account in-flight cap; `0` = unlimited. 600s TTL fallback |
| `METRICS_ENABLED` | `true` | Expose `/metrics`. Hot-reloadable |
| `METRICS_TOKEN` | empty | When set, `/metrics` requires `Authorization: Bearer <token>`; **empty = loopback peers only** (non-loopback gets 401). Startup-time |
| `EXPOSE_UPSTREAM_HEADERS` | `false` | Adds `X-Upstream-Attempts` / `X-Upstream-Degraded`. Off by default: leaks pool size, cost and routing fingerprint; when off, same-named headers are stripped. Hot-reloadable |
| `ACCESS_FREEZE_THRESHOLD` | `0` | Content-refusal freeze threshold: after N hits from the same requester × provider, requests get 403 `provider_access_frozen`; `0` = record only. Hot-reloadable |
| `OTLP_ENDPOINT` | empty | OTLP/HTTP JSON metric export (`POST {endpoint}/v1/metrics`); empty = disabled, zero egress. Only `gen_ai.*` metrics, never prompts/answers. Non-loopback requires https. Startup-time |
| `OTLP_EXPORT_SECONDS` | `60` | OTLP export interval in seconds (min 15) |
| `OTLP_HEADERS` | empty | Extra OTLP headers, `k:v;k2:v2` |
| `REQUEST_LOG_ENABLED` | `true` | Request-level structured logs (logfmt); no query, body or username. Hot-reloadable |
| `FORCE_DISABLE_THINKING` | `false` | Strip reasoning from outbound responses; response filtering only. Hot-reloadable |
| `REASONING_EFFORT_MAP` | `""` | Outbound effort mapping `channel=from:to;*=from:to` (`KNOWN_PROVIDERS`); `none` removes the key. Hot-reloadable |
| `ANTHROPIC_THINKING_EFFORTS` | `""` | Anthropic `thinking.budget_tokens` → upstream `reasoning_effort`. Hot-reloadable |

### Runtime settings

The table above marks only common hot-reloadable items; **110 items** in total (`HOT_SETTINGS` in `src/runtime_settings.py`) can be changed from *Tasks & settings* without touching `.env` or restarting.

**Priority: DB override > `.env`.** While an override exists the `.env` value is ignored and the page shows "DB override"; *Restore default* deletes the row. Values live in `runtime_settings` (new items need no migration); keys outside the allowlist and invalid types / ranges are rejected on write. Startup-only items are excluded: `APP_SECRET` / `PORT` / `DATA_DIR` / `USERS_FILE` / `OPENROUTER_MODELS_URL` / upstream endpoint allowlists. `GET /api/settings` reads a snapshot, `PUT /api/settings` writes (admin + CSRF, `null` restores the default).

## Deployment notes

- **Platform: Linux / macOS only.** The single-instance lock (`src/instance_lock.py`) relies on `flock`; on Windows it exits with a readable Chinese message — use WSL2 / Docker. The `data/` `0700` trust boundary is enforced on Windows via `icacls` in `src/security/private_files.py`. **One writer per `DATA_DIR`**: never run a host process (`python -m src.main` / launchd) and a Docker container against the same `./data` at the same time. On macOS virtiofs, `flock` does not cross the host/container boundary: the container acquires the lock even while the host holds it, so the single-instance guard is void and two writers corrupt SQLite (observed as `database disk image is malformed`). When switching deployment modes, stop one side first (`launchctl bootout` or `docker compose stop`) and confirm the other is not running. Do not delete/modify `-wal`/`-shm` from the host while the container is running — that yields `disk I/O error`; stop the container for maintenance.
- **Docker deploys: `DATA_DIR` must be a named volume — never bind-mount the host directory** (`./data:/app/data`). `docker-compose.yml` already defaults to the named volume `coding2api-data`; **do not switch it back to `./data`**. Why: on macOS, Docker (Docker Desktop / colima, `vmType: vz` + `mountType: virtiofs`) exposes a bind-mounted host directory to the container as a **virtiofs/FUSE shared filesystem** — the `flock`/POSIX-lock, `mmap`, `fsync`, and atomic-rename semantics SQLite relies on do not hold across the VM boundary, so WAL writes get corrupted. Observed symptoms: repeated `database disk image is malformed`, `integrity_check` reporting missing index rows, and in the worst case **the main database header zeroed out entirely** (`0000...`, the file will not open) — recoverable only from a backup. A named volume lives on the VM's local ext4, where the locking semantics are sound. Verify with `docker exec coding2api stat -f -c '%T' /app/data`: it should print a local fs such as `ext2/ext3`; **`fuse` / `virtiofs` means it is wrong**. To migrate historical data see `scripts/migrate-data-to-volume.sh`.
- **Multiple checkouts / worktrees: deploy only from the primary checkout**. There is exactly one long-running service — the primary checkout's (published on the primary `.env`'s `PORT`, data in the primary project's named volume). The `coding2api-data` volume name carries a **project-name prefix** (e.g. `coding2api_coding2api-data`), and each worktree / checkout has a different Compose project name (derived from its directory name). So `up`-ing from a worktree gets a **different volume + different port** (worktrees usually ship their own `.env`, e.g. `PORT=8000`) → a second service instance with data forked from production, and it may fight over the same host port. Use git worktrees only to run PR tests / contribute code: merge into main, then rebuild the single production container from the **primary directory** with `docker compose up -d --build`. Don't `up` a long-running service from a worktree.
- **Mount ownership**: the container runs as uid 1001 (`appuser`) → `mkdir -p data secrets && sudo chown -R 1001:1001 data secrets`. **Time zone**: the image defaults to `TZ=Asia/Shanghai`; `TZ` from `.env` passes through. Check-in and quota periods key off "9am today", so it must match the host. **TRAE callback**: `PUBLIC_BASE_URL` is local-only by default; remote / container deployments must set a browser-reachable address. Forgetting it fails loudly: a loopback / `0.0.0.0` base falls back to the request origin and the *Add credential* dialog shows the effective address. If the callback is unreachable from the browser (common NAS / remote "network error"), paste the whole link from the address bar into the TRAE box — login works without the browser reaching this service. **Port**: in compose `PORT` drives both the container listen port and the host mapping.
- **Multiple workers / sidecar: the check-in attempt counter is per-process.** The daily attempt counter that guards auto check-in against password-login brute force (`_bridge_attempts` / `_bridge_login_rejected`) lives **only in the process that owns the provider singleton**. Clicking *Check in now* in the admin UI clears that copy first (the response carries `scope: process_local`, and the toast says so), but if the admin UI and the check-in worker are **not in the same process** (several `uvicorn` workers, or check-in running in a separate sidecar / scheduler process), the click cannot clear the other copy and you may still see *today's automatic claim attempts are used up*. Fix: **restart the worker that actually runs check-in** (`docker compose restart` / `systemctl restart`) and retry — the counter resets with the process. Every reset also writes an audit event `credential.reset_checkin_attempts` (with before/after counts) so you can tell which copy was cleared. Sharing the counter across processes is not supported (no Redis / broadcast). **Rebuild after code changes**: `docker compose up -d` without `--build` runs the old image; after changing `src/` or the frontend use `docker compose up -d --build`.

### Pre-flight check (doctor)

```bash
uv run python scripts/doctor.py                 # full check, PASS/WARN/FAIL + exit code
uv run python scripts/doctor.py --skip-upstream # offline / internal network: skip upstream reachability
uv run python scripts/doctor.py --json          # machine-readable (CI / deploy gate)
```

Covers: Python version and key imports, `APP_SECRET` strength, `DATA_DIR` writability and permissions, `PUBLIC_BASE_URL` vs `ALLOWED_HOSTS`, SQLite `integrity_check` + pending migrations, port binding, whether the js/css referenced by `web/dist/index.html` exist, and per-channel endpoint reachability (no credentials sent). **Read-only** (no migrations, no `runtime_settings` writes, no plaintext credentials); exit `0` = no FAIL (WARN does not block), `1` = FAIL; upstream `401/403` counts as passing (the link works, auth is the service's job).

### File permissions

One implementation (`src/security/private_files.py`) is shared by `data/`, `backups/` and `dumps/`: on POSIX, `chmod` then **read back** and verify `mode & 0o077 == 0`; on Windows, `icacls /inheritance:r` replaces the DACL with "current user + SYSTEM" and verifies no inherited ACEs remain. **Why not just `os.chmod`**: on Windows it only toggles the read-only bit, while `data/` and `.env` usually inherit `Everyone:(F)` from a parent — encrypted credentials readable next to `APP_SECRET` equal plaintext.

- **`data/` (trust boundary)**: verification failure **fails startup** with manual-repair instructions. **backups / dumps and other side artifacts**: failures only `logger.warning`.

`scripts/doctor.py` re-checks `data/` permissions read-only before startup (same rules).

### Rotating APP_SECRET (only if you suspect a leak)

`APP_SECRET` is the sole source of the Fernet key (unsalted SHA-256), so **changing it makes every stored credential undecryptable**; re-encrypt instead:

```bash
uv run python scripts/backup_db.py                      # 1. consistent backup
sudo systemctl stop coding2api                    # 2. stop the service
uv run python scripts/rotate_app_secret.py \
    --db data/coding2api.sqlite3 \
    --old-secret-file /path/to/old.env \
    --new-secret-file /path/to/new.env            # 3. decrypt all → verify → single transaction
# 4. swap .env, chmod 600 .env, restart
```

If any row fails to decrypt, everything rolls back. The script accepts a `.env` file or a one-line key file; never pass the key on the command line (it lands in history and `ps`).

### Restart the backend after upgrading

**Restarting is mandatory after changing `src/`**; otherwise you get "new frontend + old backend": pages load but new endpoints 404. The frontend needs no restart (the backend re-reads `web/dist` per request).

```bash
docker compose up -d --force-recreate   # Docker / compose
sudo systemctl restart coding2api       # systemd
```

Verify the upgrade:

```bash
sqlite3 data/coding2api.sqlite3 "PRAGMA user_version; SELECT username, role, enabled FROM users;"
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/api/users   # expect 401; 404 = old backend
```

**Frontend assets share the backend port**: the backend serves `web/dist` at `/` (re-read per request), so frontend-only changes just need a rebuild and refresh; `localhost:5173` is the Vite dev server. Build with `./scripts/build-web.sh` (`--force` to rebuild unconditionally).

> **Do not delete `web/.npmrc`**: it disables `auto-install-peers` (otherwise `@lobehub/icons` drags in `@lobehub/ui` / `antd`) and is tightly coupled to the lockfile's `settings.autoInstallPeers`; the `Dockerfile` must `COPY web/.npmrc`, otherwise `--frozen-lockfile` fails with `ERR_PNPM_LOCKFILE_CONFIG_MISMATCH`.

> **Deployment runbook**: process management, paths, tool versions → `docs/local-environment.md` (gitignored).

## Public deployment (Docker + Caddy automatic HTTPS)

For a VPS with a public IP: one compose file starts "Caddy entry + app", certificates are issued and renewed automatically, and the app port is not exposed.

```
client ──443/TLS──> Caddy (TLS termination) ──compose network──> coding2api:8000
```

Requires Docker Compose ≥ 2.24 (the override uses `!override`), A / AAAA records for the site address pointing here, and ports 80 and 443 (tcp + udp) free (80 is needed for ACME HTTP-01).

```bash
PUBLIC_DOMAIN=ai-api.example.com     # required: certificate name and allowed host
# PUBLIC_BASE_URL=https://tunnel.example.com  # optional: overrides the outward base only
#                                     # does not replace PUBLIC_DOMAIN (Caddy site uses that)
ACME_EMAIL=ops@example.com           # required for domain mode: Let's Encrypt expiry notices
# TLS_MODE=                          # empty = automatic certificates; set internal for a public IP
# ALLOWED_HOSTS may stay empty: the public override appends PUBLIC_DOMAIN to it
```

```bash
docker compose -f docker-compose.yml -f docker-compose.public.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.public.yml logs -f caddy
curl -fsS https://ai-api.example.com/health
```

What the override (`docker-compose.public.yml`) changes:

| Change | Why |
|---|---|
| App port bound to `${APP_BIND_ADDR:-127.0.0.1}:${PORT}` (**host side**) | The exposure surface comes from this mapping alone: loopback by default, so Caddy is the only entry and no plaintext-http bypass exists. Set `APP_BIND_ADDR` to the host NIC IP (e.g. `192.168.31.20`) only when something must reach it over the LAN; binding a host LAN IP inside the Docker Desktop / colima VM often fails with `cannot assign requested address` — then leave it empty, **never `0.0.0.0`** |
| `TRUST_PROXY=true` | Exactly one proxy (Caddy) in front, so key `allowed_ips` sees the real source IP |
| `ALLOWED_HOSTS` adds the domain + `127.0.0.1` | Non-empty means full replacement: values in `.env` would drop the domain (site-wide 400); omitting loopback makes the container healthcheck 400 forever |
| `HOST=0.0.0.0` (**inside the container**) | The container must bind `0.0.0.0` for Caddy on the same compose network to reach it; `.env.example`'s `HOST=127.0.0.1` only applies when running outside Docker and is overridden here. Do not confuse “in-container listen address” with the host-side mapping above |
| New Caddy service (`deploy/caddy/`) | Automatic HTTPS + HTTP→HTTPS 308; `flush_interval -1` keeps streaming per-frame; `X-Forwarded-For` overwritten (client spoofing ineffective); no proxy timeout (the app's `STREAM_*` / `UPSTREAM_COMPLETE_TIMEOUT_SECONDS` own that) |
| `TLS_MODE` | `acme` (default, domains) issues via Let's Encrypt; `internal` (public IP) self-signs with Caddy's CA |
| `/metrics` returns 404 | The endpoint is unauthenticated by default, so it is removed at the public entry; use `curl 127.0.0.1:${PORT}/metrics` on the host when needed |

### Public IP only, no domain

Caddy's ACME only works with domains, not bare IPs. Two options:

1. **A browser-trusted certificate** → use a wildcard-DNS service like sslip.io / nip.io as the domain: `203-0-113-10.sslip.io` (or `203.0.113.10.sslip.io`, `.nip.io`) resolves to that IP automatically. Set `PUBLIC_DOMAIN` to it and `ACME_EMAIL` as usual; regular ACME applies. Caveat: certificates are rate-limited per registered domain and both are shared by all users — if issuance fails, try the other or fall back to self-signed.
2. **API clients only** → `PUBLIC_DOMAIN=<public IP>` + `TLS_MODE=internal`. Caddy self-signs: traffic is still encrypted but the certificate is not publicly trusted (`curl -k`, or install the root from the `caddy_data` volume: `docker compose ... exec caddy cat /data/pki/authorities/local/root.crt`).

> Self-signed mode relies on `default_sni {$PUBLIC_DOMAIN}` in the Caddyfile: browsers and curl send **no SNI for IP literals** (RFC 6066 allows hostnames only), so without it Caddy cannot pick a certificate and clients see `tlsv1 alert internal error`. Already set by default.

- **Certificates live in the `caddy_data` volume**: never `down -v`, or you re-issue and hit Let's Encrypt's 5-per-domain-per-week limit. **Rebuild the app container after changing `src/`** (restarting Caddy alone does nothing).
- Home connections behind CGNAT have no inbound address → use the next section.

## Public entry point (VPS + frp reverse tunnel)

Behind CGNAT there is no inbound address, so the public entry must dial out. Cloudflare Tunnel's free tier routes mainland traffic via Los Angeles (measured 1.1–2.4s, ~60% loss); "offshore VPS entry + frp tunnel" brings it to 80–150ms. Only ingress changes; egress still uses `PROVIDER_PROXIES`.

```
client ──443/TLS──> VPS(nginx) ──frp tunnel──> home Mac:8000
```

Artifacts: `deploy/frp/`, `deploy/nginx/`, `deploy/systemd/frps.service`, `deploy/launchd/com.coding2api.frpc.plist` (frp v0.71.1 TOML).

VPS side:

```bash
sudo apt install -y nginx certbot python3-certbot-nginx
sudo install -m 755 frps /usr/local/bin/frps          # extracted from the frp release
sudo useradd --system --no-create-home --shell /usr/sbin/nologin frps
sudo install -d -m 755 /etc/frp && sudo install -m 644 deploy/frp/frps.toml /etc/frp/
openssl rand -hex 32 | sudo tee /etc/frp/frps-token >/dev/null
sudo chmod 600 /etc/frp/frps-token && sudo chown frps:frps /etc/frp/frps-token
sudo install -m 644 deploy/systemd/frps.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now frps
sed 's/__TUNNEL_DOMAIN__/ai-api.example.com/g' deploy/nginx/coding2api.conf \
    | sudo tee /etc/nginx/sites-available/coding2api.conf >/dev/null
sudo ln -sf /etc/nginx/sites-available/coding2api.conf /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d ai-api.example.com
```

Point the domain's A record at the VPS public IP; an offshore VPS needs no ICP filing.

Home Mac side:

```bash
brew install frp
./scripts/install-frpc.sh --server <VPS public address> --token <same token as the VPS>
launchctl print gui/$(id -u)/com.coding2api.frpc | grep -E 'state|pid'
./scripts/install-frpc.sh --uninstall
```

`frpc.toml` templates with `{{ .Envs.FRP_SERVER_ADDR }}`; the address and token are injected by the plist, with the token stored at `secrets/frpc-token` (600, gitignored).

`.env` needs three values:

| Variable | Value | If missing |
|---|---|---|
| `ALLOWED_HOSTS` | append the tunnel domain | everything through the tunnel returns 400 `invalid host header` |
| `PUBLIC_BASE_URL` | `https://<tunnel domain>` | TRAE callback base wrong, no HSTS |
| `HOST` | keep `127.0.0.1` | the tunnel only needs to reach loopback |

`TRUST_PROXY`: with exactly one nginx on the VPS you may set `true` so key `allowed_ips` sees real IPs; keep `false` if you also need direct LAN access.

## Logs

The app writes **stdout / stderr** only — no files, no rotation of its own.

| Deployment | Where logs go | Rotation | What to do |
|---|---|---|---|
| Docker / compose | `docker logs coding2api` | json-file (10m × 5) | nothing |
| Linux (systemd) | `journalctl -u coding2api` | journald | nothing |
| Linux (non-systemd) | redirect to a file | `logrotate` | `sudo cp deploy/logrotate/coding2api /etc/logrotate.d/` |
| macOS (launchd) | `logs/launchd.{out,err}.log` | `scripts/rotate-logs.sh` | `./scripts/install-logrotate.sh` |
| Bare run | terminal stderr | none | redirect and rotate yourself |

> **Do not use newsyslog on macOS**: it renames files, but launchd's fd still points at the old inode — the process keeps writing to the archived file and the new path only appears after a restart (we lost 21.7h of logs once). `rotate-logs.sh` does copy → compress → truncate, matching Linux's `copytruncate`.

Level via `LOG_LEVEL` (default `INFO`); **audit logs are INFO**, so `WARNING` silences them too.

### Availability watchdog (macOS, optional)

`scripts/watchdog.sh` probes the `coding2api` container every 30s and only runs `docker compose up -d` after 90s without a running instance — `restart: unless-stopped` cannot rescue a container that compose already deleted ("container removed, new one not created yet"), only an external puller can. A normal stop→create window is seconds long, so it is never interrupted.

```bash
./scripts/install-launchd.sh watchdog              # install com.coding2api.watchdog (render plist + load)
launchctl print gui/$(id -u)/com.coding2api.watchdog | grep -E 'state|last exit'
launchctl bootout gui/$(id -u)/com.coding2api.watchdog   # disable
./scripts/install-launchd.sh watchdog --uninstall  # disable and remove the plist
```

Template `deploy/launchd/com.coding2api.watchdog.plist`: `StartInterval` 30s, `RunAtLoad=false` (does not disturb the main service's cold start), log `logs/watchdog.log` (the script self-truncates atomically past 5 MiB, and `deploy/logrotate/coding2api` has a matching stanza). It writes **no `DATA_DIR`**, so it is exempt from `install-launchd.sh`'s double-write guard — exactly what you want when the main service runs in a container.

### Request-level structured logs

Every business request (`/api/*`, `/v1/*`, `/authorize`) emits one extra logfmt line:

```
event=request request_id=9f2c… method=POST route=/v1/chat/completions status=200 duration_ms=1234
```

`route` is the route template (resource ids excluded), falling back to a sanitized raw path; no query strings, bodies, response bodies, headers or usernames (identity is linked via `request_id` in `usage_events`). `request_id` equals the `X-Request-ID` response header; `5xx` → WARNING, otherwise INFO; static assets and probes are skipped; the uvicorn access log is disabled.

> `data/dumps/` (written when `DUMP_REQUEST_BODIES=true`) is outside docker's log system; the app keeps at most 200 files and no more than 24 hours (by mtime), directory 0700, files 0600 — this is the only switch that writes conversations to disk, turn it off right after debugging.

## Development

```bash
# Backend: lint + tests (100% line/branch coverage gate)
uv run ruff check src tests scripts
uv run pytest -q --cov=src --cov-report=term --cov-fail-under=100

# Frontend
cd web
pnpm exec tsc --noEmit
pnpm exec vitest run
pnpm build
```

Contribution process (issues, PR gates, schema rules) is in [`CONTRIBUTING.md`](CONTRIBUTING.md).

## Documentation

| Document | Contents |
|---|---|
| [`PROPOSAL.md`](PROPOSAL.md) | Goals and non-goals, upstream feasibility, architecture, data model, security boundary |
| [`TECHNICAL.md`](TECHNICAL.md) | Stack, module specs, provider protocols, request sequences, test strategy |
| [`diagrams/coding2api-architecture.html`](diagrams/coding2api-architecture.html) | System architecture |
| [`diagrams/coding2api-request-flow.html`](diagrams/coding2api-request-flow.html) | Main request path (shared by `/v1/responses`, `/v1/messages`) |
| [`diagrams/coding2api-account-flow.html`](diagrams/coding2api-account-flow.html) | Account and API key lifecycle |
| [`diagrams/coding2api-data-model.html`](diagrams/coding2api-data-model.html) | Data model and ownership (`src/db/schema.sql` is authoritative, 19 tables) |
| [`diagrams/coding2api-permission-matrix.html`](diagrams/coding2api-permission-matrix.html) | Role permission matrix |
| [`diagrams/coding2api-request-sequence.html`](diagrams/coding2api-request-sequence.html) | Request sequence diagram |
| [`diagrams/coding2api-credential-lifecycle.html`](diagrams/coding2api-credential-lifecycle.html) | Credential scheduling state machine |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Issue / PR process and gates |
| [`SECURITY.md`](SECURITY.md) | Vulnerability reporting and deployer trust boundary |
| [`CITATION.cff`](CITATION.cff) | Citation metadata (GitHub "Cite this repository") |

## License

MIT, see [LICENSE](LICENSE). Upstream attributions in [NOTICE](NOTICE).
