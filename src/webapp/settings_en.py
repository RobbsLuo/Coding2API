"""管理台「任务与配置」页文案的英文词典（COD-65）。

中文源串留在 `runtime_settings.py` / `tasks/status.py`（中文模式的唯一真理源，
也是本模块的翻译依据）。本模块按 **key** 索引英文：中文串后续改写不会让词典
失配，新增配置项漏翻会被测试挡住。

英文缺项时标签回落 key、描述回落空串——英文界面宁可露出键名，也不把中文丢给
英文用户（与前端 `pickMessage` 的口径一致）。完整性由
`tests/webapp/test_settings_en.py` 对全部配置项 / 任务 / 分组的覆盖断言守住。
"""

from __future__ import annotations

from typing import Any

EN_LABELS: dict[str, str] = {
    "default_model": "Default model",
    "model_blocklist": "Model blocklist",
    "blocked_ips": "Site-wide IP blocklist",
    "trae_account_identities": "TRAE account identities",
    "context_compress_enabled": "Context compression",
    "context_compress_reserve_tokens": "Context compression: reserved output tokens",
    "context_compress_min_keep_messages": "Context compression: minimum messages kept",
    "context_compress_safety_ratio": "Context compression: safety ratio",
    "context_compress_sticky_enabled": "Context compression: sticky trimming",
    "tool_output_compress_enabled": "Tool output compression",
    "tool_output_compress_max_chars": "Tool output compression: character threshold",
    "model_fallback_groups": "Cross-provider fallback groups",
    "model_aliases": "Custom model aliases",
    "model_tier_rules": "Pick model by request tier",
    "model_chat_min_intervals": "Per-model minimum interval (s)",
    "stream_first_event_timeout_seconds": "Stream first-event timeout (s)",
    "stream_usage_include": "Inject stream usage",
    "stream_idle_timeout_seconds": "Stream idle timeout (s)",
    "model_idle_timeout_seconds": "Per-model stream idle timeout overrides",
    "short_cooldown_wait_seconds": "Short cooldown wait limit (s)",
    "nonstream_keepalive_seconds": "Non-streaming keepalive (s)",
    "quota_expiry_window_seconds": "Credit expiry primary window (s)",
    "quota_expiry_secondary_window_seconds": "Credit expiry secondary window (s)",
    "cost_routing_enabled": "Cost-first routing",
    "latency_routing_enabled": "Latency-first routing",
    "latency_window_seconds": "Latency aggregation window (s)",
    "latency_min_samples": "Latency sample threshold",
    "conversation_sticky_seconds": "Conversation stickiness TTL (s)",
    "max_inflight_per_credential": "In-flight limit per account",
    "growth_irreversible_actions": "Growth center irreversible actions",
    "growth_interval_minutes": "Growth center interval (minutes)",
    "refresh_interval_minutes": "Token pre-refresh interval (minutes)",
    "quota_probe_minutes": "Quota probe interval (minutes)",
    "model_catalog_minutes": "Provider model list refresh interval (minutes)",
    "model_probe_minutes": "Model availability probe interval (minutes)",
    "cache_ratio_interval_minutes": "Cache hit-rate calibration interval (minutes)",
    "openrouter_catalog_minutes": "Model catalog refresh interval (minutes)",
    "usd_cny_rate": "USD to CNY exchange rate",
    "codebuddy_chat_min_interval": "CodeBuddy chat minimum interval (s)",
    "codebuddy_intl_chat_min_interval": "CodeBuddy international chat minimum interval (s)",
    "codebuddy_sanitize_policy": "CodeBuddy fingerprint sanitize rules",
    "codebuddy_intl_sanitize_policy": "CodeBuddy international fingerprint sanitize rules",
    "zen_chat_min_interval": "Zen chat minimum interval (s)",
    "kilo_chat_min_interval": "Kilo chat minimum interval (s)",
    "opencode_go_chat_min_interval": "OpenCode Go chat minimum interval (s)",
    "minimax_code_chat_min_interval": "MiniMax Code chat minimum interval (s)",
    "raccoon_chat_min_interval": "Raccoon chat minimum interval (s)",
    "lingxi_chat_min_interval": "Lingxi chat minimum interval (s)",
    "copilot_chat_min_interval": "Copilot chat minimum interval (s)",
    "qwen_code_chat_min_interval": "Qwen Code chat minimum interval (s)",
    "raccoon_max_concurrency": "Raccoon concurrency limit per account",
    "qoder_chat_min_interval": "Qoder chat minimum interval (s)",
    "codearts_chat_min_interval": "CodeArts chat minimum interval (s)",
    "officeace_chat_min_interval": "OfficeAce chat minimum interval (s)",
    "generic_chat_min_interval": "Generic upstream chat minimum interval (s)",
    "codearts_max_concurrency": "CodeArts concurrency limit per account",
    "codearts_request_window_seconds": "CodeArts throttle window (s)",
    "pacer_min_seconds": "Background task throttle floor (s)",
    "pacer_max_seconds": "Background task throttle ceiling (s)",
    "activity_report_enabled": "Activity reporting",
    "activity_report_hour": "Activity reporting hour (0-23)",
    "checkin_times": "Check-in times",
    "checkin_jitter_minutes": "Check-in jitter (minutes)",
    "checkin_skip_providers": "Providers skipped for check-in",
    "raccoon_auto_login": "Raccoon on-demand login",
    "log_persist_lines": "Persisted log rows",
    "log_buffer_lines": "Log page buffer rows",
    "alert_enabled": "Alerting enabled",
    "alert_webhook_url": "Alert webhook URL",
    "alert_feishu_webhook_url": "Feishu bot webhook",
    "alert_slack_webhook_url": "Slack incoming webhook",
    "alert_interval_minutes": "Alerting interval (minutes)",
    "alert_silence_minutes": "Alert silence window (minutes)",
    "alert_for_ticks": "Alert enter hysteresis (consecutive hits)",
    "alert_clear_ticks": "Alert recovery hysteresis (consecutive misses)",
    "alert_pool_ready_min": "Pool exhaustion threshold (available count)",
    "alert_task_failures": "Task consecutive-failure threshold",
    "alert_token_expiry_hours": "Token expiry warning window (hours)",
    "alert_error_rate_threshold": "Upstream error rate threshold",
    "alert_error_rate_min_requests": "Error rate minimum sample size",
    "alert_error_rate_window_minutes": "Error rate window (minutes)",
    "alert_key_burst_tokens": "Single-key usage burst threshold (tokens)",
    "alert_key_burst_window_minutes": "Single-key usage window (minutes)",
    "alert_off_hours_start": "Off-hours start (hour)",
    "alert_off_hours_end": "Off-hours end (hour)",
    "alert_off_hours_min_requests": "Off-hours request threshold",
    "alert_budget_cny": "Monthly cost budget (CNY)",
    "alert_budget_levels": "Budget levels (%)",
    "alert_channel_dead_min_requests": "Channel zero-success minimum samples",
    "alert_channel_dead_window_minutes": "Channel zero-success window (minutes)",
    "alert_checkin_fail_min_streak": "Check-in consecutive-failure rounds",
    "alert_checkin_fail_window_hours": "Check-in failure lookback window (hours)",
    "backup_interval_minutes": "Backup interval (minutes)",
    "backup_keep": "Backups kept",
    "retention_days": "Detail and ledger retention (days)",
    "upstream_status_enabled": "Upstream status page fetching",
    "upstream_status_minutes": "Upstream status page interval (minutes)",
    "prefix_debug_enabled": "Prefix cache diagnostics",
    "gateway_paused": "Gateway paused (kill switch)",
    "gateway_pause_reason": "Pause reason",
    "trae_assumed_cache_ratio": "TRAE assumed cache hit rate",
    "dump_request_bodies": "Dump request bodies for diagnosis",
    "response_cache_enabled": "Exact response cache",
    "response_cache_ttl_seconds": "Response cache TTL (s)",
    "response_cache_max_entries": "Response cache capacity (entries)",
    "privacy_rules": "Outbound privacy redaction rules",
    "privacy_placeholder_roundtrip": "Placeholder round-trip restore",
    "metrics_enabled": "Prometheus metrics endpoint",
    "request_log_enabled": "Per-request structured log",
    "expose_upstream_headers": "Upstream attempt response headers",
    "access_freeze_threshold": "Content-refusal freeze threshold",
    "force_disable_thinking": "Strip thinking content",
    "reasoning_effort_map": "Effort map (outbound)",
    "anthropic_thinking_efforts": "Anthropic thinking to effort",
}

EN_DESCRIPTIONS: dict[str, str] = {
    "default_model": "Model used when a request omits model (or sends auto/empty).",
    "model_blocklist": "fnmatch globs, comma separated. Only affects /v1/models and the "
                       "Playground list; an explicit model is still served. Empty = no filtering.",
    "blocked_ips": "Comma-separated IPs/CIDRs; a match returns 403 before authentication on "
                   "every path. Independent from an API key allowed_ips: that one is per key "
                   "and empty means allow, this one is site-wide and empty means block "
                   "nothing. Stops credential stuffing and scanners at the app layer; it does "
                   "not replace a reverse proxy or firewall. The read path **fails open** "
                   "(unparseable config counts as unset).",
    "trae_account_identities": "Access identity ids available to this account (comma "
                               "separated; `0` = free tier, `1/2/3/5/100` = paid "
                               "member/team/internal tiers). Upstream authorizes models by "
                               "identity: models outside this account identity always answer "
                               "1005, so they are filtered while fetching. Default `0`; empty = "
                               "no identity filtering (show whatever upstream returns). After "
                               "subscribing, set `0,1,2,3,5` to expose member models.",
    "context_compress_enabled": "Trim over-long conversations against the input limit in the "
                                "model catalog, avoiding hard upstream limits (CodeBuddy 11115 "
                                "prompt is too long). Models with no known limit are unaffected.",
    "context_compress_reserve_tokens": "Output tokens reserved for the model reply inside the "
                                       "compression budget.",
    "context_compress_min_keep_messages": "Most recent messages always kept, however long the "
                                          "conversation is (keeps the current turn intact).",
    "context_compress_safety_ratio": "Compression budget as a ratio of the model limit, "
                                     "leaving headroom for token estimate error.",
    "context_compress_sticky_enabled": "When on, trim once down to 60% of the budget and "
                                       "remember where the kept window starts, so the "
                                       "cross-turn prefix stays stable and the upstream prefix "
                                       "cache still hits (with clients resending full history "
                                       "each turn, non-sticky trimming leaves only the system "
                                       "part reusable and hit rate drops to single digits). "
                                       "Off = recompute the budget every turn.",
    "tool_output_compress_enabled": "When on, only `role=tool` plain-text results above the "
                                    "next threshold are compressed: ANSI escapes stripped, "
                                    "repeated lines folded, lines matching error keywords "
                                    "kept. Deterministic (same input, same output) and "
                                    "prefix-cache safe. Default off; off means bytes unchanged.",
    "tool_output_compress_max_chars": "Compress a single tool result only above this many "
                                      "characters (<=0 disables). Default 8000 (about 2K "
                                      "tokens of pure ASCII).",
    "model_fallback_groups": "When every credential for the requested model is unavailable, "
                             "fall back to other models in the same compatible group. Format "
                             "`group=member1,member2;group2=member3`; a member may pin a "
                             "provider with `@provider`. Empty = disabled. Once the group is "
                             "exhausted (x3 rotation budget) the request fails with 503.",
    "model_aliases": "Give clients a stable public model name (upstream id changes touch only "
                     "this). Format `public=model@provider;public2=model`; listing and request "
                     "resolution share one table. Colliding with a real model id or an "
                     "automatic alias is a config error and is never silently overridden. "
                     "Empty = disabled.",
    "model_tier_rules": "Route cheap small requests to a cheaper model so titles and summaries "
                        "do not eat the main reasoning quota. Format `tier[:arg]=model;...`: "
                        "`background:512` matches max_tokens <= 512; `think` matches requests "
                        "asking for reasoning; `long_context:64000` matches estimated prompt "
                        "tokens at or above the threshold. A target may pin a provider with "
                        "`@provider`. Targets without a usable credential fall back to the "
                        "original model with a warning. Empty = no tiering (unchanged "
                        "behaviour).",
    "model_chat_min_intervals": "Pre-emptive throttle per (provider, model): "
                                "`provider:model=seconds`, provider optional (= all providers), "
                                "model accepts globs, entries separated by `;` or `,` (e.g. "
                                "`codebuddy:glm-*=6`). Orthogonal to the provider/credential "
                                "buckets of chat throttling: only the matching models slow "
                                "down. Empty = off (zero cost, unchanged behaviour).",
    "stream_first_event_timeout_seconds": "When upstream accepts the connection but sends no "
                                          "first frame for too long, rotate to another "
                                          "credential **before any frame** (safe to switch). "
                                          "Comment frames and heartbeats do not reset the "
                                          "timer. 0 = off; slow contexts can take 40-71s to "
                                          "first token, so the built-in default stays off. Set "
                                          "per deployment (60 recommended).",
    "stream_usage_include": "Adds `stream_options.include_usage=true` to streaming requests "
                            "for OpenAI-compatible channels, so upstream reliably reports usage "
                            "in the final frame. Without it most channels report nothing and the "
                            "cost column plus per-key daily quota checks stay NULL. An explicit "
                            "value from the client is respected; Anthropic / Gemini shaped "
                            "outbound bodies are not touched. Turn off if an upstream rejects "
                            "unknown fields.",
    "stream_idle_timeout_seconds": "After frames were sent, cut the stream and end with an "
                                   "error frame when upstream stops sending: partial output "
                                   "cannot be rolled back, rotating would splice two accounts "
                                   "into one answer. 0 = off (300 recommended).",
    "model_idle_timeout_seconds": "JSON object mapping `model` or `model|effort` to a "
                                  "positive number of seconds (<= 3600); `model|effort` "
                                  "wins over `model`, and unmatched requests fall back to "
                                  "the global stream idle timeout. The effort dimension is the "
                                  "effective outbound effort (after the channel effort map, "
                                  "and the channel default when the client gives none), not "
                                  "the raw client value. Empty = disabled "
                                  "(unchanged behaviour).",
    "short_cooldown_wait_seconds": "When the whole pool is in short cooldown and no credential "
                                   "is immediately available, wait for the earliest cooldown "
                                   "if it is within this many seconds instead of failing with "
                                   "503. Credentials already tried this round also count and "
                                   "are re-taken once released. Waiting holds no in-flight "
                                   "lease. Default 60; 0 = off (fail fast).",
    "nonstream_keepalive_seconds": "A `stream=false` request sends no byte until aggregation "
                                   "finishes, so CDN or reverse-proxy idle timeouts cut the "
                                   "connection. With N>0, switch to chunked after N seconds "
                                   "and emit whitespace before the JSON body (legal per RFC "
                                   "8259). 0 = off; only needed behind a CDN, 15 recommended.",
    "quota_expiry_window_seconds": "Sum credit expiring within this many seconds as the first "
                                   "sorting key when picking a credential; <=0 disables expiry "
                                   "sorting (and the secondary window with it).",
    "quota_expiry_secondary_window_seconds": "Only compared when the primary window ties "
                                             "(including both zero); disabled when the primary "
                                             "window is <=0.",
    "cost_routing_enabled": "When enabled, credentials in the same health tier with equal "
                            "scores are ordered by measured unit cost (USD per billed token) "
                            "from the recent window, cheapest first; credentials without enough "
                            "samples sort after those with data and credential_id remains the "
                            "final tiebreak. Off by default: the sort key is byte-identical to "
                            "before. Reads the existing usage_events.cost_usd and token columns "
                            "only (no credit-to-currency conversion).",
    "latency_routing_enabled": "When enabled, credentials in the same health tier with equal "
                               "scores are ordered by p50 latency of successful requests in "
                               "the recent window (fastest first); credentials without enough "
                               "samples sort after those with data and credential_id remains "
                               "the final tiebreak. Off by default: the sort key is "
                               "byte-identical to before. Reads the existing "
                               "usage_events.latency_ms column only.",
    "latency_window_seconds": "Latency routing only looks at successful requests within this many "
                              "seconds; <=0 means an empty window (no latency data, original sort "
                              "order). Default 1800 (30 minutes).",
    "latency_min_samples": "A credential with fewer successful samples than this in the window is "
                           "treated as having no data and sorts after credentials with data. "
                           "Default 5.",
    "conversation_sticky_seconds": "Turns of the same conversation stick to one credential; "
                                   "<=0 disables stickiness.",
    "max_inflight_per_credential": "Stop picking a credential once it has this many concurrent "
                                   "requests, to avoid upstream rate limits or bans (applies "
                                   "across providers). 0 = unlimited. Leases are released when "
                                   "a request ends, with a 600s TTL as backstop. In-flight "
                                   "count is also the load key: requests spread to idle "
                                   "credentials (still counted when 0 = unlimited).",
    "growth_irreversible_actions": "Whether lotteries, streak redemption, blind boxes and "
                                   "check-in cards may be consumed. Travel gifts and task "
                                   "rewards are still claimed when off.",
    "growth_interval_minutes": "Interval of one growth center background round; floor 5 "
                               "minutes (denser only trips upstream risk control).",
    "refresh_interval_minutes": "Interval of one token pre-refresh round; floor 5 minutes. "
                                "Short-lived providers (CodeArts STS 2h) cap the refresh "
                                "window, so this interval must stay below it or the whole "
                                "window is missed and credentials expire before refresh "
                                "(upstream 401 and red marks in the console).",
    "quota_probe_minutes": "Interval of one background quota probe round; floor 1 minute.",
    "model_catalog_minutes": "Interval of the fallback refresh of provider model tables. "
                             "Without it the model list only refreshes when someone hits "
                             "/v1/models or the Playground, so API-only deployments let the "
                             "model-to-provider map and the on-disk snapshot go stale. Floor 5 "
                             "minutes.",
    "model_probe_minutes": "Interval for sending one minimal conversation to (provider, model) "
                           "pairs still negatively cached (upstream says no such model) or "
                           "marked dead: a success restores them immediately and lifts the "
                           "avoidance, quota or rate-limit failures only count as "
                           "inconclusive. A dead pair is removed from the model list with no "
                           "expiry, so probing is the only way back. 0 = off (default): probes "
                           "really call upstream and spend quota. The negative cache starts at "
                           "6 hours; 60 minutes or more is recommended once enabled.",
    "cache_ratio_interval_minutes": "Interval of deriving TRAE's real upstream cache hit rate "
                                    "from `credit_events` balance deltas against "
                                    "`usage_events` tokens and writing back the TRAE assumed "
                                    "cache hit rate. Samples are per credential per day; the "
                                    "default 6 hours is enough. Floor 60 minutes.",
    "openrouter_catalog_minutes": "Interval for fetching the public OpenRouter model list: one "
                                  "fetch covers list prices (cost estimates), detail metadata "
                                  "(the model list page) and Artificial Analysis capability "
                                  "scores (Playground and /v1/models benchmarks). Upstream "
                                  "changes rarely; default daily. A failed fetch only leaves "
                                  "cost and score display empty. Floor 60 minutes.",
    "usd_cny_rate": "Rate used to convert OpenRouter USD list prices into CNY for cost "
                    "estimates (1 USD = this many CNY); a change only affects requests written "
                    "afterwards, history is not recomputed.",
    "codebuddy_chat_min_interval": "Minimum interval between sequential requests on the same "
                                   "credential of the same provider (0 = off). Buckets are per "
                                   "credential and allow concurrency inside a bucket, so "
                                   "parallel requests of one model are not serialized.",
    "codebuddy_intl_chat_min_interval": "Throttle for the international site "
                                        "(www.codebuddy.ai), default 5s, 0 = off. Independent "
                                        "from the domestic site: sharing one queue makes both "
                                        "sides idle-wait on each other.",
    "codebuddy_sanitize_policy": "JSON object `{\"enabled\": true|false|null, \"rules\": "
                                 "[...]}`. `enabled` missing/null follows "
                                 "`CODEBUDDY_SANITIZE_CHANNEL_MARKERS`; each rule is "
                                 "`{\"from\": text, \"to\": replacement}` where `to: \"\"` "
                                 "strips the fingerprint and `to: null` disables a built-in "
                                 "rule; `{\"from\": phrase, \"action\": \"strip_paragraph\", "
                                 "\"match\": phrase, \"strong\": true}` drops a whole "
                                 "paragraph. Built-in rules always apply; entries here only "
                                 "override or append.",
    "codebuddy_intl_sanitize_policy": "Same as above, applied only to international site "
                                      "(www.codebuddy.ai) outbound requests. The two sites "
                                      "are independent because their content guards roll out "
                                      "at different times.",
    "zen_chat_min_interval": "Throttle for the anonymous zen free tier (0 = off, the default). "
                             "Independent from CodeBuddy and TRAE, which would otherwise queue "
                             "behind zen.",
    "kilo_chat_min_interval": "Throttle for the anonymous Kilo free tier (0 = off, the "
                              "default). Independent from zen, CodeBuddy and TRAE.",
    "opencode_go_chat_min_interval": "Throttle for the OpenCode Go subscription (0 = off, "
                                     "the default). Independent from zen: the two tiers "
                                     "use different endpoints and credentials.",
    "raccoon_chat_min_interval": "Throttle for the real-account Raccoon provider (0 = off, the "
                                 "default). Independent from the other providers.",
    "lingxi_chat_min_interval": "Throttle for the real-account Lingxi provider (0 = off, the "
                                "default). Upstream bills per run; run caching and single "
                                "flight already prevent double billing. Independent from the "
                                "other providers.",
    "copilot_chat_min_interval": "Throttle for the real-subscription Copilot provider (0 = "
                                 "off, the default). Independent from the other providers.",
    "qwen_code_chat_min_interval": "Throttle for the Qwen Code free OAuth tier (0 = off, the "
                                   "default). Risk control keys on account plus IP; "
                                   "independent from the other providers.",
    "minimax_code_chat_min_interval": "Throttle for the MiniMax Code desktop OAuth tier (0 = "
                                      "off, the default). Sign-in credits are granted daily; "
                                      "independent from the other providers.",
    "raccoon_max_concurrency": "Upstream limits by request rate (5 concurrent pass, the 6th "
                               "returns 429 user_model_rate_limited). Default 2 leaves "
                               "headroom; 0 disables the limit.",
    "qoder_chat_min_interval": "Throttle for the real-account Qoder provider (default 5s, 0 = "
                               "off). Independent from the other providers.",
    "codearts_chat_min_interval": "Throttle for the real-account CodeArts provider (default "
                                  "5s, 0 = off). Independent from the other providers.",
    "officeace_chat_min_interval": "Throttle for the real-account OfficeAce provider (default "
                                   "0 = off). Upstream has no hard concurrency cap like "
                                   "CodeArts; rate limits surface as fake-200 model cooldowns. "
                                   "Independent from the other providers.",
    "generic_chat_min_interval": "Throttle for standard OpenAI-compatible endpoints (default 0 "
                                 "= off). Only lowers the RPM of self-hosted gateways and "
                                 "official APIs; real rate limits still come back as 429.",
    "codearts_max_concurrency": "CodeArts caps concurrent sessions per account at 3; extra "
                                "requests return 400 TM.00001041 (the main cause of the "
                                "measured 77% failure rate). Default 3 matches upstream; 0 "
                                "disables the cap (any in-flight request passes, which breaks "
                                "again).",
    "codearts_request_window_seconds": "Combined with the per-account concurrency cap this "
                                       "forms a sliding window: at most N starts within the "
                                       "last this many seconds. Upstream allows about 3 "
                                       "sessions per account per 60s and sessions linger for "
                                       "tens of seconds after the stream ends, so a pure "
                                       "in-flight cap cannot stop bursts. Default 60s; 0 "
                                       "disables the window.",
    "pacer_min_seconds": "Minimum interval between consecutive upstream requests of background "
                         "tasks; 0 disables pacing.",
    "pacer_max_seconds": "Maximum interval between consecutive upstream requests of background "
                         "tasks; must not be below the floor.",
    "activity_report_enabled": "Whether CodeBuddy accounts (including international) get "
                               "synthetic conversation events to keep their streak alive. The "
                               "official terms forbid scripting activity data; assess the "
                               "account risk before enabling.",
    "activity_report_hour": "Local (Beijing) hour window; checked every 10 minutes inside that "
                            "hour, at most one report per account per day.",
    "checkin_times": "Local time HH:MM, comma separated (e.g. `09:37,21:10`). Check-ins only "
                     "run at these times; empty = check every 10 minutes all day (legacy "
                     "behaviour). Upstream check-in is idempotent, more times just mean more "
                     "retries.",
    "checkin_jitter_minutes": "Run a random 0..N minutes **before** the configured time so "
                              "several deployments do not hit upstream in the same minute. "
                              "Deduplicated by date and time, so jitter never runs a slot "
                              "twice. 0 = no jitter.",
    "checkin_skip_providers": "Comma-separated provider names (e.g. `raccoon`). Use it when "
                              "upstream stopped granting daily credits: only these providers "
                              "skip check-in, chat and other providers are unaffected. Empty = "
                              "check everything.",
    "raccoon_auto_login": "When no daily credits were granted today, log in once with the "
                          "credential `phone` / `password` for a new session (upstream only "
                          "grants the 300 daily credits at login; `refresh` cannot create a "
                          "session). At most once per credential per day; a rejected password "
                          "marks the credential as needing a new sign-in and stops. Enabling "
                          "brings account passwords into the APP_SECRET trust surface.",
    "log_persist_lines": "Rows kept in the `log_events` ring table: survives restarts and "
                         "supports replaying one request by `request_id`. 0 = memory only. "
                         "Lowering it drops old rows on the next write.",
    "log_buffer_lines": "Rows of the in-process ring buffer behind the log page (this process "
                        "only, no files). 0 = the page is disabled (endpoint returns 404). "
                        "Lines pass a redaction allowlist first: any line containing token, "
                        "secret, authorization or cookie is dropped entirely.",
    "alert_enabled": "Whether background alert evaluation runs. Off means no in-console records "
                     "and no webhook pushes.",
    "alert_webhook_url": "URL receiving a JSON POST when an alert fires, comma separated for "
                         "several; empty = keep records in the console only.",
    "alert_feishu_webhook_url": "Inbound address of a Feishu group custom bot; empty = no "
                                "Feishu pushes. Messages use the Feishu text card format "
                                "(msg_type=text).",
    "alert_slack_webhook_url": "Slack incoming webhook address; empty = no Slack pushes. Body "
                               "is {text}.",
    "alert_interval_minutes": "Interval of one evaluation round over the ten rules; floor 1 "
                              "minute.",
    "alert_silence_minutes": "The same alert (rule plus target) is recorded and pushed only "
                             "once per alert episode — no reminder rows until it resolves. This "
                             "value is an extra lower bound; 0 disables suppression (report "
                             "every round; debugging only).",
    "alert_for_ticks": "An alert must hit this many consecutive rounds before firing "
                       "(filters single-round noise); 1 = no hysteresis, fire immediately.",
    "alert_clear_ticks": "An active alert must miss this many consecutive rounds before it is "
                         "confirmed resolved (writes resolved_at and sends a recovery notice), "
                         "avoiding single-round flapping.",
    "alert_pool_ready_min": "Alert when available credentials drop below this count (service "
                            "alive but unusable); 0 disables the rule.",
    "alert_task_failures": "Alert when a background task fails this many rounds in a row (one "
                           "success resets it); 0 disables the rule.",
    "alert_token_expiry_hours": "Alert when a credential token has less than this many hours "
                                "left; 0 disables the rule.",
    "alert_error_rate_threshold": "Alert when the failure share within the window reaches this "
                                  "value; 0 disables the rule.",
    "alert_error_rate_min_requests": "Do not judge the error rate below this many requests in "
                                     "the window (too small a sample is meaningless).",
    "alert_error_rate_window_minutes": "Window used to compute the upstream error rate; 0 "
                                       "means the current instant only (no samples, never "
                                       "fires).",
    "alert_key_burst_tokens": "Alert when one API key reaches this many tokens in the window "
                              "(a leaked or shared key signal); 0 disables the rule.",
    "alert_key_burst_window_minutes": "Window used to aggregate tokens per key; 0 disables the "
                                      "rule.",
    "alert_off_hours_start": "Together with the end hour this defines working hours "
                             "`[start, end)` in local time, wrapping midnight (e.g. 9 to 19). "
                             "Start equal to end disables the rule.",
    "alert_off_hours_end": "Exclusive right end of the working-hours interval; equal to the "
                           "start disables the rule.",
    "alert_off_hours_min_requests": "Only alert when off-hours requests reach this count "
                                    "(avoids a few retries tripping it); 0 disables.",
    "alert_budget_cny": "Accumulate priced cost over the local calendar month and alert at the "
                        "level thresholds; 0 disables the rule. Only detail rows matching a "
                        "price table and an exchange rate count; unpriced models are ignored.",
    "alert_budget_levels": "Comma-separated percentage levels, default 50,80,95,100; only the "
                           "highest reached level is reported and 100% is critical. Empty = no "
                           "levels (rule inactive).",
    "alert_channel_dead_min_requests": "Alert when a provider reaches this many requests in "
                                       "the window with **zero successes**; 0 disables the "
                                       "rule. Catches a fully broken provider, a case the "
                                       "error-rate threshold dilutes (whole batches of 401 "
                                       "after credits run out).",
    "alert_channel_dead_window_minutes": "Lookback window for deciding a provider is dead. "
                                         "Provider outages usually last hours, so it is longer "
                                         "than the error-rate window.",
    "alert_checkin_fail_min_streak": "Alert only when the same credential failed this many "
                                     "consecutive check-in rounds (one success resets it); 0 "
                                     "disables the rule. Covers tasks that succeed while "
                                     "upstream business calls fail.",
    "alert_checkin_fail_window_hours": "Only check-in records inside this window count, so "
                                       "long-broken credentials do not flap around the "
                                       "retention edge.",
    "backup_interval_minutes": "Interval of writing a consistent snapshot (VACUUM INTO) of the "
                               "main database into DATA_DIR/backups/; default daily. The "
                               "database is small, denser backups only waste disk. Floor 60 "
                               "minutes.",
    "backup_keep": "Keep only this many recent backups, deleting older ones by time; 0 = never "
                   "clean up (backup only).",
    "retention_days": "One shared retention for usage details, audit, check-in, credit ledger, "
                      "alerts, growth records, logs and content freezes; hourly rollups are "
                      "kept forever. Shortening it only affects later cleanups and deleted "
                      "details are unrecoverable, so back up first.",
    "upstream_status_enabled": "Whether official status endpoints of model and gateway "
                               "providers are fetched and shown on the upstream status page. "
                               "When off the page keeps the last snapshot and marks it closed.",
    "upstream_status_minutes": "Interval of one concurrent fetch of all status sources; "
                               "official status pages update at minute granularity, denser "
                               "polling only hits other people's APIs. Floor 1 minute.",
    "prefix_debug_enabled": "Write one payload fingerprint line per request: message count, "
                            "system/tools digest, index of the last message shared with the "
                            "previous request of the same credential and model, and a digest "
                            "of the fork point (all first 16 hex chars of sha256, no content). "
                            "Used to find where a prefix forks when hit rate drops and whether "
                            "compression trims every round. Default off.",
    "gateway_paused": "When on, every API-key authenticated `/v1` endpoint (chat, messages, "
                      "responses, models, usage, balance) immediately returns 503 "
                      "(`type=service_paused`) while the console and login keep working, a "
                      "one-switch stop for runaway spend or an upstream incident. The reason "
                      "goes to logs and audit, never to callers. Default off.",
    "gateway_pause_reason": "Used with the gateway pause switch: state why it stopped "
                            "(incident id, upstream status link). Only logs and audit see it; "
                            "empty is recorded as no reason given.",
    "trae_assumed_cache_ratio": "Upstream stopped reporting cache hits from 2026-10 "
                                "(`cache_read_input_tokens` is always 0, "
                                "`prompt_cache_pool_record` is always null) while billing still "
                                "applies the cache discount. This ratio estimates the effective "
                                "hit rate for credit and cost estimates (reports still record "
                                "NULL). The default 0.95 comes from production "
                                "`credit_events` balance deltas; the cache hit-rate "
                                "calibration task rewrites it automatically. Only applies when "
                                "upstream does not report.",
    "dump_request_bodies": "Write the **raw request body** of every `/v1/chat/completions` "
                          "(full conversation included) into `DATA_DIR/dumps/`, directory 0700, "
                          "files 0600, keeping 200 files for at most 24 hours. Only for "
                          "diagnosing client differences; **turn it off as soon as you are "
                          "done**, it is the only switch that writes user conversations to "
                          "disk. Changes are audited. Default off.",
    "response_cache_enabled": "Serve the previous response for the same API key, model and "
                              "body (ignoring `stream`) before the first frame, without "
                              "calling upstream. Exact match only (no semantic or cross-key "
                              "sharing); responses with tool calls, in-stream errors or an "
                              "already-sent frame are neither cached nor served. Hits are "
                              "recorded as `cache_hit` with empty token/credit/cost columns. "
                              "**Default off**: repeat calls of one prompt stop spending quota, "
                              "but users may mistake a cached answer for a new one.",
    "response_cache_ttl_seconds": "Lifetime of a cache entry; after expiry it counts as a miss "
                                  "and is removed. 0 is equivalent to disabling the cache.",
    "response_cache_max_entries": "Maximum cache entries kept in process (LRU evicts the least "
                                  "recently used). 0 = no caching.",
    "privacy_rules": "Comma or space separated: `url_credentials`, `email`, `cn_mobile`, "
                     "`private_ip`. Only the **outbound copy** changes (message bodies and tool "
                     "descriptions); request.raw is untouched and nothing is restored. Tool "
                     "call arguments and JSON schemas are left alone. Empty = off (default, "
                     "byte for byte unchanged). When on, upstream and clients see placeholders.",
    "privacy_placeholder_roundtrip": "Works with the outbound redaction rules: "
                                    "replace matches with `{{KIND_xxxx}}` placeholders on the "
                                    "way out and restore them in response content, reasoning and "
                                    "tool_calls.arguments (including streamed chunks) from a "
                                    "per-request map capped at 8192 entries (overflow falls back "
                                    "to one-way redaction). Off by default; inert without rules.",
    "metrics_enabled": "Whether `GET /metrics` is exposed (Prometheus text format: request, "
                       "token, pool and failure counters). **Unauthenticated**, same data as "
                       "/healthz; high-cardinality labels are not used (no credential ids or "
                       "usernames). When off the endpoint returns 404.",
    "request_log_enabled": "Write one logfmt line per business request (`/api/*`, `/v1/*`, "
                           "`/authorize`): `event=request request_id=... method=... route=... "
                           "status=... duration_ms=...`. Routes use templates "
                           "(`/api/credentials/{credential_id}`) rather than real ids; **no "
                           "query string, body or username**. 5xx logs at WARNING, the rest at "
                           "INFO. When off only uvicorn's plain access log remains.",
    "expose_upstream_headers": "Write `X-Upstream-Attempts` / `X-Upstream-Degraded` on "
                               "responses so callers see how many credentials were tried and "
                               "whether a fallback group was used. **Default off**: these "
                               "headers leak pool size, cost and routing fingerprints. When "
                               "off the middleware also strips same-named headers to stop "
                               "upstream or middleboxes injecting forgeries. Only enable for "
                               "self-hosted, trusted clients.",
    "access_freeze_threshold": "Once the same (requester, provider) pair accumulates this many "
                               "content refusals, that requester gets 403 "
                               "`provider_access_frozen` from preflight. **Default 0 = record "
                               "only**: a single refusal may be a false positive, freezing "
                               "right away is noisy and needs a manual unfreeze. Above the "
                               "threshold only that requester is blocked, other credentials and "
                               "users of the provider are unaffected.",
    "force_disable_thinking": "When on, outbound responses omit model thinking (chat "
                              "reasoning_content, Anthropic thinking blocks and Responses "
                              "reasoning items are all filtered). **Response filtering only, "
                              "request bodies are not rewritten**: upstream still thinks, it "
                              "just is not handed to the client.",
    "reasoning_effort_map": "Rewrite the client's explicit `reasoning_effort` into the effort "
                            "the provider expects. Format "
                            "`provider=from:to,from:to;*=from:to` (provider from "
                            "KNOWN_PROVIDERS, `*` is the fallback); a target of `none` deletes "
                            "the key and uses the provider default. Empty = pass through. Only "
                            "explicit client values are rewritten, provider-supplied defaults "
                            "are untouched.",
    "anthropic_thinking_efforts": "Translate Anthropic inbound `thinking.budget_tokens` into an "
                                  "upstream `reasoning_effort`. Format "
                                  "`budget:effort,budget:effort,disabled:effort`: `disabled` "
                                  "matches `thinking.type==disabled`, otherwise the largest "
                                  "effort whose threshold is at or below budget_tokens wins and "
                                  "values below the smallest threshold are not mapped. Empty = "
                                  "no mapping (thinking is still ignored). Anthropic publishes "
                                  "no table, so thresholds are up to the operator.",
}

EN_GROUP_LABELS: dict[str, str] = {
    # 网关配置（task is None）的分组
    "model_routing": "Models and fallback",
    "compress": "Context compression",
    "stream_thinking": "Streaming and thinking",
    "gateway_control": "Gateway and billing",
    "affinity": "Credential picking and sessions",
    "privacy": "Outbound privacy",
    "chat_throttle": "Chat throttling",
    "codearts_throttle": "CodeArts throttling",
    "pacer": "Background task throttling",
    "observability": "Observability",
    # 后台任务的分组（TASK_GROUPS）
    "account": "Account maintenance",
    "model": "Models and providers",
    "ops": "Operations and data",
}

EN_SECTIONS: dict[str, str] = {
    # 任务卡片内的分节标题：没有 key（直接写在 HotSetting 的 `section=` 上），
    # 只能按中文源串索引（与前端 tr 的 gettext 口径相同）。
    "基础与迟滞": "Basics and hysteresis",
    "规则阈值": "Rule thresholds",
    "单 Key 与时段": "Single key and off-hours",
    "月度预算": "Monthly budget",
    "渠道与签到": "Providers and check-in",
}

EN_TASK_LABELS: dict[str, str] = {
    "quota_probe": "Quota probe",
    "refresh": "Token pre-refresh",
    "checkin": "Daily check-in",
    "growth": "Growth center",
    "activity": "Activity reporting",
    "retention": "Detail cleanup",
    "model_catalog": "Provider model list refresh",
    "model_probe": "Model availability probe",
    "openrouter_catalog": "Model catalog refresh (OpenRouter)",
    "alert": "Alerting",
    "backup": "Database backup",
    "upstream_status": "Upstream status page",
    "otlp_export": "OTLP metrics export",
    "cache_ratio": "Cache hit-rate calibration",
}

EN_TASK_DESCRIPTIONS: dict[str, str] = {
    "quota_probe": "Probe remaining upstream quota and write it back to credential health; "
                   "interval is the quota probe interval.",
    "refresh": "Rotate the refresh token inside the pre-expiry window; upstream is only called "
               "once the window is entered.",
    "checkin": "Run at the configured times (empty = every 10 minutes all day), jittered 0..N "
               "minutes early, once per slot per day. A credential is closed for the day after "
               "a success and keeps retrying after a failure.",
    "growth": "Claim travel gifts, dispatch Buddies, claim task rewards, top up, redeem, draw "
              "lotteries and open blind boxes; interval is the growth center interval.",
    "activity": "Send synthetic conversation events for CodeBuddy accounts at the configured "
                "hour; each round is a no-op when disabled.",
    "retention": "Hourly rollups plus retention-based cleanup of details and operational "
                 "ledgers (audit, check-in, credit ledger, alerts, growth records, logs, "
                 "content freezes), and reclaiming expired cooldowns.",
    "model_catalog": "Fallback re-fetch of every provider model table: without it the list only "
                     "refreshes when someone visits /v1/models or the Playground, so API-only "
                     "deployments let the attribution map and the on-disk snapshot go stale.",
    "model_probe": "Send one minimal conversation to (provider, model) pairs still negatively "
                   "cached (upstream says no such model) or marked dead: a success restores "
                   "them and lifts the avoidance, quota or rate-limit failures only count as "
                   "inconclusive. Interval is the model probe interval.",
    "openrouter_catalog": "Fetch the public OpenRouter model list once and persist three data "
                          "sets: list prices (cost estimates), detail metadata (the model list "
                          "page) and Artificial Analysis capability scores (Playground and "
                          "/v1/models benchmarks). A failed fetch only empties cost and score "
                          "display.",
    "alert": "Evaluate the ten rules each round (pool exhausted, task failing repeatedly, "
             "token expiring, upstream error rate jump, single-key usage burst, off-hours "
             "requests, budget levels, provider with zero successes, repeated check-in "
             "failures, credit/package expiry), record hits in the console and optionally "
             "push webhooks; interval is the alerting interval.",
    "backup": "Periodically write a consistent snapshot (VACUUM INTO) of the main database into "
              "DATA_DIR/backups/ and keep only the newest N files; see the backup interval and "
              "backups kept settings.",
    "upstream_status": "Concurrently fetch the official status endpoints of model and gateway "
                       "providers (OpenCode Zen, Kilo, DeepSeek, Together, Moonshot, MiniMax, "
                       "OpenAI, Anthropic), normalize them and keep them in memory for the "
                       "upstream status page. Explanatory only, never used to pick "
                       "credentials; interval is the upstream status page interval.",
    "otlp_export": "Push the same redacted metrics as `/metrics` (latency, time to first byte, "
                   "tokens, error counts) to an external collector over OTLP/HTTP JSON; each "
                   "round is a no-op without `OTLP_ENDPOINT`. Prompts, answers and system "
                   "instructions are never exported.",
    "cache_ratio": "Derive the real upstream cache hit rate from credit balance deltas: TRAE "
                   "no longer reports cache hits but still bills the cache discount. Negative "
                   "deltas in `credit_events` are combined with windowed `usage_events` tokens, "
                   "and the TRAE assumed cache hit rate is rewritten when drift reaches 0.01. "
                   "Non-TRAE deployments have no samples and stay no-op.",
}


def _text(
    table: dict[str, str],
    key: str,
    original: str,
    language: str,
    *,
    fallback_to_key: bool,
) -> str:
    """按语言取文案：中文原样返回；英文查表，缺项按 `fallback_to_key` 决定露键还是留空。"""
    if language != "en":
        return original
    translated = table.get(key)
    if translated is not None:
        return translated
    return key if fallback_to_key else ""


def localize_setting(item: dict[str, Any], language: str) -> dict[str, Any]:
    """把一条配置的 label / description / section 换成对应语言（返回副本）。"""
    key = str(item.get("key", ""))
    localized = {
        **item,
        "label": _text(EN_LABELS, key, str(item.get("label", "")), language,
                       fallback_to_key=True),
        "description": _text(EN_DESCRIPTIONS, key, str(item.get("description", "")), language,
                             fallback_to_key=False),
    }
    section = item.get("section")
    if section is not None:
        # 分节标题只在任务卡片内展示：缺英文时留空（舍不得中文），不回落 key
        # （中文串当 key 露出来更难看）。
        localized["section"] = _text(EN_SECTIONS, str(section), str(section), language,
                                     fallback_to_key=False)
    return localized


def _localize_groups(groups: list[dict[str, Any]], language: str) -> list[dict[str, Any]]:
    return [
        {
            **group,
            "label": _text(EN_GROUP_LABELS, str(group.get("value", "")),
                           str(group.get("label", "")), language, fallback_to_key=True),
        }
        for group in groups
    ]


def localize_settings_payload(payload: dict[str, Any], language: str) -> dict[str, Any]:
    """`/api/settings` 响应体的本地化：配置项文案 + 网关分组的 tab 名。"""
    return {
        **payload,
        "settings": [localize_setting(item, language) for item in payload.get("settings", [])],
        "groups": _localize_groups(payload.get("groups", []), language),
    }


# 渠道页「启动期项」的英文文案：按 env 名索引（中文源在
# `api/admin_settings.PROVIDER_STARTUP`）。缺项留空，绝不回落中文。
EN_PROVIDER_STARTUP: dict[str, str] = {
    "RACCOON_CAPTCHA_URL": "Raccoon daily-credit bridge URL",
}


def localize_provider_page(page: dict[str, Any], language: str) -> dict[str, Any]:
    """单个渠道页：scoped 配置项文案 + 启动期项 label（值本身不下发）。"""
    return {
        **page,
        "settings": [localize_setting(item, language) for item in page.get("settings", [])],
        "startup": [
            {
                **item,
                "label": _text(EN_PROVIDER_STARTUP, str(item.get("env_name", "")),
                               str(item.get("label", "")), language,
                               fallback_to_key=False),
            }
            for item in page.get("startup", [])
        ],
    }


def localize_providers_payload(payload: dict[str, Any], language: str) -> dict[str, Any]:
    """`/api/settings/providers` 响应体的本地化。"""
    return {
        **payload,
        "providers": [localize_provider_page(page, language)
                      for page in payload.get("providers", [])],
    }


def localize_task(task: dict[str, Any], language: str) -> dict[str, Any]:
    """把一条后台任务运行态的 name / description 换成对应语言。"""
    key = str(task.get("key", ""))
    localized = dict(task)
    if "name" in task:
        localized["name"] = _text(EN_TASK_LABELS, key, str(task["name"]), language,
                                  fallback_to_key=True)
    if "description" in task:
        localized["description"] = _text(EN_TASK_DESCRIPTIONS, key, str(task["description"]),
                                         language, fallback_to_key=False)
    return localized


def localize_tasks_payload(payload: dict[str, Any], language: str) -> dict[str, Any]:
    """`/api/tasks` 响应体的本地化：任务文案 + 任务分组的 tab 名。"""
    return {
        **payload,
        "tasks": [localize_task(task, language) for task in payload.get("tasks", [])],
        "groups": _localize_groups(payload.get("groups", []), language),
    }
