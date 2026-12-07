#!/usr/bin/env python3
"""只读实测：各渠道上游是否接受 Anthropic 风格的 `cache_control` 标记。

`compat/anthropic/request.py` 把 Anthropic 请求映射成 chat 载荷时**默认原样透传**
`cache_control`（只校验结构，见 TECHNICAL.md §3.8）。要不要对某个渠道放行，取决于
上游是「忽略未知字段」还是「严格校验后 400」——后者会让透传直接把请求打成 4xx
（还会冷却凭证），不能靠猜。

本脚本发一次最小对话，正文是**内容块数组**，块上带
`cache_control: {"type": "ephemeral"}`，并额外给工具定义带同一个标记；对比
`--plain`（同形状但不带 cache_control）判断失败是标记导致还是渠道本身不可用。
不改库、不改 src/。

**默认不发起真实出站**：不带 `--real-upstream` 时只打印将要发出的载荷摘要就退出
（退出码 0），避免误跑消耗上游额度。要实测必须显式加开关。

用法：
    uv run python scripts/probe_cache_control.py --provider officeace --dry-run
    uv run python scripts/probe_cache_control.py --provider officeace --real-upstream
    uv run python scripts/probe_cache_control.py --provider all --real-upstream
    uv run python scripts/probe_cache_control.py --provider trae --plain

每条结论输出一行结构化 JSON（`channel` / `model` / `passthrough` / `failure` /
`exit_code`），正文另附人类可读的两行摘要：

- `passthrough=true`：上游 200 且有正文 → 标记被接受（可透传）；
- `passthrough=false` + `failure=upstream_rejected`：上游因标记报错；
- `passthrough=unknown` + `failure=<原因>`：无凭证 / 上游门禁 / 免费层限制等，
  **无法判定**透传能力（不是透传失败）。

结论回填到 `PROPOSAL.md` §7 的「`cache_control` 透传实测覆盖」一节。
"""


from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import load_settings  # noqa: E402
from src.db.conn import Database  # noqa: E402
from src.db.crypto import CredentialCipher  # noqa: E402
from src.provider.base import EventKind  # noqa: E402

CACHE_CONTROL = {"type": "ephemeral"}
TOOL_NAME = "ping"

# 退出码：报告里的 `exit_code` 与进程真实退出语义一一对应，且与三态同构
# （进程取各渠道最大值，所以「有一家被拒」不会被「其余无法判定」盖住）。
EXIT_OK = 0             # 已验 / 干跑
EXIT_UNKNOWN = 1        # 无法判定：无凭证、上游门禁、免费层限制、环境不可用
EXIT_REJECTED = 2       # 标记被上游拒（passthrough=false）
EXIT_UNKNOWN_PROVIDER = 3  # --provider 不在已知列表

KNOWN_PROVIDERS = ("codebuddy", "codebuddy_intl", "trae", "qoder", "codearts",
                   "kilo", "zen", "officeace", "raccoon", "lingxi")

DEFAULT_MODELS = {
    "codebuddy": "deepseek-v4.1-flash",
    "codebuddy_intl": "deepseek-v4.1-flash",
    "trae": "glm-5.2",
    "qoder": "qmodel",
    "codearts": "Qwen3-VL-235B",
    "kilo": "dots-studio/dots-3-note-preview:free",
    "zen": "space-bunny-free",
    "officeace": "glm-5",
    "raccoon": "sn-glm-5-3",
    "lingxi": "kimi-k3",
}


def cache_payload(model: str, plain: bool = False) -> dict:
    """覆盖出站映射会产生的**全部** cache_control 落点。

    这些形状与 `compat/anthropic/request.py` 透传后产出的 chat 载荷一一对应：
    1. system 消息内容块数组
    2. user 消息内容块数组
    3. assistant `tool_calls` 顶层（Anthropic `tool_use` 块的标记）
    4. tool 消息内容块数组（Anthropic `tool_result` 块）
    5. 工具定义顶层
    """
    marker = {} if plain else {"cache_control": CACHE_CONTROL}
    tool = {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": "测试用空工具",
            "parameters": {"type": "object", "properties": {}},
        },
    }
    if not plain:
        tool["cache_control"] = CACHE_CONTROL
    tool_call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": TOOL_NAME, "arguments": ""},
    }
    if not plain:
        tool_call["cache_control"] = CACHE_CONTROL
    return {
        "model": model,
        "stream": True,
        "max_tokens": 512,
        "messages": [
            {"role": "system",
             "content": [{"type": "text", "text": "你是回声机。", **marker}]},
            {"role": "user",
             "content": [{"type": "text", "text": "先调用 ping 工具。", **marker}]},
            {"role": "assistant",
             "content": [{"type": "text", "text": "好的。", **marker}],
             "tool_calls": [tool_call],
             **marker},
            {"role": "tool", "tool_call_id": "call_1",
             "content": [{"type": "text", "text": "", **marker}], **marker},
            {"role": "user",
             "content": [{"type": "text", "text": "只回答一个词：pong", **marker}]},
        ],
        "tools": [tool],
    }


def load_credentials(db_path: str, secret: str, provider: str) -> list[tuple[str, dict]]:
    db = Database(db_path)
    cipher = CredentialCipher(secret)
    rows = db.connect().execute(
        "SELECT id, nickname, data_enc FROM credentials WHERE provider = ? "
        "AND enabled = 1 AND disabled = 0 ORDER BY created_at", (provider,)).fetchall()
    out: list[tuple[str, dict]] = []
    for row in rows:
        data = json.loads(cipher.decrypt(row["data_enc"]).decode("utf-8"))
        out.append((row["id"], data))
    return out


async def consume(stream) -> dict:
    content = ""
    error = ""
    finish = ""
    async for event in stream:
        if event.kind is EventKind.CONTENT:
            content += event.content or ""
        elif event.kind is EventKind.ERROR:
            error = f"code={event.error_code} kind={event.error_kind} {event.error_message}"
        elif event.kind is EventKind.FINISH:
            finish = event.finish_reason or ""
    return {"content": content[:80], "error": error, "finish": finish}


def verdict(result: dict, baseline: dict | None = None) -> tuple[str, str]:
    """把一次探针结果压成 `(passthrough, failure)` 两字段。

    `passthrough` 三态：`true` 标记被接受 / `false` 上游因标记报错 /
    `unknown` 无法判定（无凭证、门禁、免费层限制等——不是透传能力问题）。

    `false` 只有拿到 `--plain` 对照才算数：**plain 成功而带标记失败**才是
    「标记被上游拒」；两者都失败就是渠道本身不可用（门禁/免费层/模型不可用），
    归 `unknown`。没有 baseline 时无法归因，同样判 `unknown`。
    """
    error = result.get("error") or ""
    if error:
        if baseline is not None and not (baseline.get("error") or ""):
            return "false", f"marker_rejected:{error[:120]}"
        if baseline is not None:
            return "unknown", f"channel_unavailable:{error[:120]}"
        return "unknown", f"unclassified:{error[:120]}"
    if not result.get("content"):
        return "unknown", "empty_stream"
    return "true", ""


def _provider_impl(provider: str, proxy: str | None):
    """三家「Provider 层带会话/签名」渠道的装配（与 `main.py` 同源导入）。

    `raccoon/__init__.py` 只有模块 docstring、不 re-export，必须走子模块；
    其余两家 `__init__` 有 re-export，这里统一用子模块路径，避免再次踩坑。
    """
    if provider == "officeace":
        from src.provider.officeace import OfficeAceProvider
        from src.provider.officeace.client import OfficeAceClient
        return OfficeAceProvider(client=OfficeAceClient(proxy=proxy))
    if provider == "raccoon":
        from src.provider.raccoon.client import RaccoonClient, RaccoonProvider
        return RaccoonProvider(client=RaccoonClient(proxy=proxy))
    from src.provider.lingxi import LingxiProvider
    from src.provider.lingxi.client import LingxiClient
    return LingxiProvider(client=LingxiClient(proxy=proxy))


def _oneline(error: Exception, limit: int = 200) -> str:
    """把多行异常压成一行可读原因（脚本输出要能直接贴进结论表）。"""
    text = " ".join(str(error).split())
    return text[:limit]


async def run_once(provider: str, data: dict, payload: dict, model: str,
                   proxies: dict[str, str]) -> dict:
    """按渠道发一次最小对话，返回 `{content, error, finish}`。

    新建 client 并在结束时 `aclose`：探针自己持有连接，不借用应用运行时池。
    """
    from src.provider.codearts.client import CodeArtsClient
    from src.provider.codearts.credential import CodeArtsCredential
    from src.provider.codebuddy.client import CodeBuddyClient
    from src.provider.codebuddy.client import parse_credential as cb_parse
    from src.provider.kilo.client import KiloClient
    from src.provider.qoder.client import QoderClient
    from src.provider.qoder.credential import parse_credential as qd_parse
    from src.provider.trae.client import TraeClient
    from src.provider.trae.credential import parse_credential as tr_parse
    from src.provider.zen.client import ZenClient

    proxy = proxies.get(provider)
    client = None
    try:
        if provider == "codebuddy":
            client = CodeBuddyClient(proxy=proxy)
            return await consume(client.stream_chat(cb_parse(data), payload, model))
        if provider == "codebuddy_intl":
            client = CodeBuddyClient(endpoint="https://www.codebuddy.ai",
                                     require_leading_system=True, proxy=proxy)
            return await consume(client.stream_chat(cb_parse(data), payload, model))
        if provider == "trae":
            client = TraeClient(proxy=proxy)
            return await consume(client.stream_chat(tr_parse(data), payload, model))
        if provider == "qoder":
            client = QoderClient(proxy=proxy)
            return await consume(client.stream_chat(qd_parse(data), payload, model))
        if provider == "codearts":
            client = CodeArtsClient(proxy=proxy)
            return await consume(client.stream_chat(
                CodeArtsCredential.from_dict(data), payload, model))
        if provider == "kilo":
            client = KiloClient(proxy=proxy)
            return await consume(client.stream_chat(payload, model))
        if provider == "zen":
            client = ZenClient(proxy=proxy)
            return await consume(client.stream_chat(payload, model))
        if provider in ("officeace", "raccoon", "lingxi"):
            # 这三家的 `stream_chat` 挂在 Provider 上（多步会话 / 签名 / 设备
            # 指纹），与上面「直接打 client」的渠道不同。
            client = _provider_impl(provider, proxy)
            return await consume(client.stream_chat(data, payload, model))
        raise AssertionError(f"unreachable provider: {provider}")
    finally:
        if client is not None:  # pragma: no branch - 构造即赋值
            close = getattr(client, "aclose", None)
            if close is not None:
                await close()


async def probe(provider: str, model: str, db_path: str, secret: str,
                plain: bool = False, dry_run: bool = False) -> dict:
    report: dict = {
        "channel": provider, "model": model,
        "mode": "plain" if plain else "cache_control",
        "passthrough": "unknown", "failure": "", "exit_code": EXIT_OK,
    }
    if dry_run:
        # 干跑不看配置也不看凭证：只报告「将要发什么」，缺 APP_SECRET /
        # 库没建表都要能跑通（漏配不该挡住「看一眼载荷」这件事）。
        payload = cache_payload(model, plain=plain)
        report["dry_run"] = True
        print(f"[{provider}] dry-run：将向 {model} 发送 "
              f"{len(payload['messages'])} 条消息 / {len(payload['tools'])} 个工具，"
              f"cache_control={'on' if not plain else 'off'}；未发起任何出站")
        return report

    settings = load_settings()
    from src.provider.proxy import parse_provider_proxies
    proxies = parse_provider_proxies(settings.provider_proxies, tuple(KNOWN_PROVIDERS))

    creds = load_credentials(db_path, secret, provider)
    if provider in ("kilo", "zen") and not creds:
        # 这两家凭证由网关侧虚拟/本地持有，库里无行也能跑。
        creds = [("virtual", {})]
    if not creds:
        report["failure"] = "no_credential:库里没有该渠道的可用凭证，无法发起探针"
        report["exit_code"] = EXIT_UNKNOWN
        return report

    payload = cache_payload(model, plain=plain)
    credential_id, data = creds[0]
    print(f"\n=== {provider} / {model} / cred {credential_id} "
          f"/ {'plain' if plain else 'cache_control'} ===", file=sys.stderr)
    try:
        result = await run_once(provider, data, payload, model, proxies)
        report["raw"] = result
        baseline = None
        if not plain and result.get("error"):
            # 只有「带标记失败」才需要对照：plain 同形状再跑一次。plain 成功
            # 即证明失败由标记引起（passthrough=false）；plain 也失败说明是
            # 渠道本身不可用（门禁/免费层/模型不可用），归 unknown。
            # 对照本身抛错属诊断噪声，不覆盖主结论，只留痕。
            try:
                baseline = await run_once(provider, data,
                                          cache_payload(model, plain=True),
                                          model, proxies)
                report["baseline"] = baseline
            except Exception as error:  # noqa: BLE001
                report["baseline_error"] = (
                    f"{type(error).__name__}:{str(error)[:200]}")
        report["passthrough"], report["failure"] = verdict(result, baseline)
        # 退出码跟着三态走（不是只认 false）：unknown 也要能从进程码看出来。
        report["exit_code"] = {"true": EXIT_OK, "false": EXIT_REJECTED,
                               "unknown": EXIT_UNKNOWN}[report["passthrough"]]
    except Exception as error:  # noqa: BLE001
        # 探针自身抛错属「无法判定」（凭证解不开 / 网络炸），不是标记被拒。
        report["failure"] = f"exception:{type(error).__name__}:{str(error)[:300]}"
        report["exit_code"] = EXIT_UNKNOWN
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", required=True,
                        help="渠道 id；all = 全部已知渠道")
    parser.add_argument("--model", default=None)
    parser.add_argument("--plain", action="store_true",
                        help="对照：同形状但不带 cache_control")
    parser.add_argument("--real-upstream", action="store_true",
                        help="允许真实访问上游（默认干跑，不发请求）")
    parser.add_argument("--dry-run", action="store_true",
                        help="显式干跑（与默认行为一致，用于脚本可读性）")
    parser.add_argument("--db", default=os.environ.get("DB_PATH",
                                                       "data/coding2api.sqlite3"))
    args = parser.parse_args()

    if args.provider != "all" and args.provider not in DEFAULT_MODELS:
        # 唯一一处渠道名校验：probe() 里不再重复判 unknown_provider。
        print(f"未知渠道 {args.provider}；可选：{' / '.join(DEFAULT_MODELS)} / all")
        raise SystemExit(EXIT_UNKNOWN_PROVIDER)

    dry_run = not args.real_upstream
    secret = ""
    if not dry_run:
        try:
            secret = load_settings().app_secret
        except Exception as error:  # noqa: BLE001
            # 缺 APP_SECRET 等必填项时给一行可读原因，不甩 pydantic 整栈。
            print(f"配置不可用（{type(error).__name__}）：{_oneline(error)}；"
                  f"需要 APP_SECRET / DB_PATH，见 .env.example")
            raise SystemExit(EXIT_UNKNOWN) from None

    providers = list(DEFAULT_MODELS) if args.provider == "all" else [args.provider]
    reports = []
    for provider in providers:
        model = args.model or DEFAULT_MODELS[provider]
        try:
            report = asyncio.run(probe(provider, model, args.db, secret,
                                       plain=args.plain, dry_run=dry_run))
        except Exception as error:  # noqa: BLE001
            # 库未建表 / 凭证解不开 / 代理配置非法：同样给可读原因。
            report = {"channel": provider, "model": model,
                      "mode": "plain" if args.plain else "cache_control",
                      "passthrough": "unknown",
                      "failure": f"environment:{type(error).__name__}:{_oneline(error)}",
                      "exit_code": EXIT_UNKNOWN}
            print(f"[{provider}] 环境不可用（{type(error).__name__}）：{_oneline(error)}",
                  file=sys.stderr)
        reports.append(report)
    print(json.dumps(reports, ensure_ascii=False, indent=2))
    # 进程退出码取「最差结论」：拒 > 无法判定 > 全绿。
    raise SystemExit(max(report["exit_code"] for report in reports))


if __name__ == "__main__":
    main()
