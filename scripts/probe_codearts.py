#!/usr/bin/env python3
"""一次性验证：codearts 凭证当前是否真的可用（额度满却被打 plan 冷却）。

只读库、不发冷却写库（直接调 provider 客户端，绕开引擎调度），只发极少量
真实请求。用于回答「plan 冷却是真上游拒绝，还是 classify 的 "1005" 子串误判」。

用法：
    docker compose exec -T coding2api python scripts/probe_codearts.py
    docker compose exec -T coding2api python scripts/probe_codearts.py --credential cred_xxx
    docker compose exec -T coding2api python scripts/probe_codearts.py --all
    docker compose exec -T coding2api python scripts/probe_codearts.py --model deepseek-v4.1-flash
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import load_settings  # noqa: E402
from src.db.conn import Database  # noqa: E402
from src.db.crypto import CredentialCipher  # noqa: E402
from src.provider.base import EventKind  # noqa: E402
from src.provider.codearts.client import CodeArtsClient  # noqa: E402
from src.provider.codearts.credential import CodeArtsCredential  # noqa: E402
from src.provider.codearts.events import classify_status  # noqa: E402

MODEL = "deepseek-v4.1-flash"
# 探针的 max_tokens 必须足够大：glm / kimi 这类推理模型先吐几十到上百个
# reasoning token 才出正文，16 会被 reasoning 吃光 → 看起来像 EMPTY 失败。
DEFAULT_MAX_TOKENS = 512


def upstream_model_id(provider: str, model: str) -> str:
    """对外模型名 → 该渠道**真实上游 id**（与生产同一套别名表）。

    **必须解析**：CodeArts 内置目录只挂快照日 id（`deepseek-v4.1-flash-1017`），
    直接拿对外名 `deepseek-v4.1-flash` 打上游会回 `TM.000010051 您当前无权
    调用该模型`——那不是权限问题，而是上游不认这个 id 字符串（2026-12-02 实测：
    同账号发 `-1017` 三条全通，发裸名三条全拒）。探针绕过引擎的别名映射时
    必须自己补这一步，否则会把「名字没映射」误报成「账号没权限」。
    """
    from src.api import model_merge
    from src.provider.base import Model

    try:
        catalog = json.loads(
            (Path(load_settings().data_dir) / "model_catalog.json").read_text())
        models = {m["id"].lower(): Model(id=m["id"], name=m["name"])
                  for m in catalog["providers"][provider]["models"]}
    except (OSError, KeyError, ValueError):
        return model          # 无目录缓存：原样发，由调用方看报错判断
    grouped: dict = {}
    model_merge._merge_provider(grouped, provider, models)
    entries = sorted(grouped.values(), key=lambda entry: entry["key"])
    aliases = model_merge._build_aliases(entries)
    return aliases.get(provider, {}).get(model.lower(), model)


def all_credentials(db_path: str, secret: str):
    db = Database(db_path)
    cipher = CredentialCipher(secret)
    rows = db.connect().execute(
        "SELECT id, nickname, data_enc FROM credentials WHERE provider = 'codearts' "
        "AND enabled = 1 AND disabled = 0 ORDER BY created_at").fetchall()
    return [(row["id"], row["nickname"],
             json.loads(cipher.decrypt(row["data_enc"]).decode("utf-8")))
            for row in rows]


async def attempt(client: CodeArtsClient, data: dict, model: str,
                  max_tokens: int = DEFAULT_MAX_TOKENS) -> tuple[str, str]:
    payload = {
        "stream": True,
        "max_tokens": max_tokens,
        "messages": [
            {"role": "user", "content": "Reply with the single word: pong"},
        ],
    }
    text = ""
    try:
        iterator = client.stream_chat(
            CodeArtsCredential.from_dict(data), payload, model)
        async for event in iterator:
            if event.kind is EventKind.ERROR:
                return "ERROR", event.error_message or "-"
            if event.kind is EventKind.CONTENT and event.content:
                text += event.content
        return ("OK", text[:60]) if text else ("EMPTY", "-")
    except Exception as error:  # noqa: BLE001
        detail = f"{type(error).__name__}: {error}"[:300]
        # 若是 HTTP 错误，顺手打一下业务码分类，看是否会被判 PLAN
        status = getattr(error, "status", None)
        body = getattr(error, "body", b"") or b""
        if status is not None:
            try:
                kind = classify_status(status, body)
                snippet = body.decode("utf-8", "replace")[:200].replace("\n", " ")
                detail += f"\n      → HTTP {status} 分类={kind.value} 正文={snippet!r}"
            except Exception:  # noqa: BLE001
                pass
        return "EXC", detail


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=1)
    parser.add_argument("--credential", default="")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--max-tokens", dest="max_tokens", type=int,
                        default=DEFAULT_MAX_TOKENS,
                        help="必须足够大，否则推理模型被 reasoning 吃光正文")
    args = parser.parse_args()

    config = load_settings()
    client = CodeArtsClient(endpoint=config.codearts_api_endpoint)
    creds = all_credentials(config.db_path, config.app_secret)
    if not creds:
        raise SystemExit("没有可用的 codearts 凭证")
    if args.credential:
        creds = [c for c in creds if c[0] == args.credential] or creds[:1]
    if not args.all:
        creds = creds[:1]

    print(f"模型={args.model} 端点={config.codearts_api_endpoint} "
          f"凭证数={len(creds)} 请求数={args.requests}\n")
    for cred_id, nickname, data in creds:
        model_id = upstream_model_id("codearts", args.model)
        print(f"凭证 {cred_id} ({nickname})")
        if model_id != args.model:
            print(f"  上游 id: {args.model} → {model_id}")
        for i in range(args.requests):
            status, detail = await attempt(client, data, model_id, args.max_tokens)
            print(f"  第 {i+1} 次: {status} {detail}")
            if status != "OK":
                break
    await client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
