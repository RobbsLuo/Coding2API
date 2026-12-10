#!/usr/bin/env python3
"""只读实测：上游免费档是否放行 images / videos 生成端点（COD-178 的证据脚本）。

`PROPOSAL.md` §1 把 images / video 列为非目标，但扫描文档连续两轮把
P2-12 / P2-13 挂在「未做」，理由都是「仍需真号确认免费号放行 + `data[]` 形状」。
本脚本把这件事一次探完并把结论写死进文档，避免每轮扫描重新评估。

只发**一次最小请求**（单图 / 最小尺寸 / 最低档 prompt），只读凭证池（不改库、
不改 src/），只把「放行 / 拒绝 / 无法判定」压成一行结构化 JSON。

**默认不发起真实出站**：不带 `--real-upstream` 时只打印将要发出的请求形状就退出
（退出码 0），避免误跑消耗上游额度。

用法：
    uv run python scripts/probe_image_video_export.py --dry-run
    uv run python scripts/probe_image_video_export.py --real-upstream
    uv run python scripts/probe_image_video_export.py --real-upstream --kind videos

每条结论一行 JSON（`kind` / `url` / `http_status` / `verdict` / `data_fields` /
`item_fields` / `error` / `exit_code`）：

- `verdict=allowed`：2xx 且回包里有非空 `data[]` → 免费档放行，`data[]` 形状可透传；
- `verdict=rejected`：4xx → 端点/档位不放行（`http_status` 与 `error` 是证据）；
- `verdict=unknown`：5xx、网络错误、无凭证 → 无法判定，别把环境问题当成「不支持」。

退出码与三态同构（进程取各端点的最大值）：0 放行、1 无法判定、2 拒绝。
结论回填 `docs/oss-feature-migration-scan-2026-12-06.md` 的 P2-12 / P2-13 与
`PROPOSAL.md` §1 非目标条目。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import load_settings  # noqa: E402
from src.db.conn import Database  # noqa: E402
from src.db.crypto import CredentialCipher  # noqa: E402
from src.provider.zen.client import (  # noqa: E402
    API_KEY_FIELDS,
    DEFAULT_API_ROOT,
    ZEN_HOST,
    gate_headers,
)

# 退出码：进程取各端点最大值，「有一家被拒」不会被「其余无法判定」盖住。
EXIT_ALLOWED = 0        # 放行（或干跑）
EXIT_UNKNOWN = 1        # 无法判定：无凭证、网络、5xx
EXIT_REJECTED = 2       # 上游 4xx 明确拒绝
EXIT_BAD_ARGS = 3       # --kind 不在已知列表

# 端点 → 探测请求。两处都用**免费档根**（`/zen/v1`）：付费档根 `/inference/openai/v1`
# 是另一套鉴权，与本议题（免费档是否放行）无关。
KINDS = ("images", "videos")
ENDPOINTS = {
    "images": "/images/generations",
    "videos": "/videos/generations",
}
# 最小代价载荷：单张、最小尺寸、最低档、无参考图。
# `n` / `size` 是 images 的官方字段，videos 只认 `prompt`（多余字段由上游忽略）。
PAYLOADS = {
    "images": {"n": 1, "size": "256x256", "response_format": "url"},
    "videos": {},
}
PROMPT = "a red dot"


def endpoint_url(root: str, kind: str) -> str:
    """`root` + 端点路径（`root` 只保留 `/zen/v1` 这样的路径部分）。"""
    return f"{ZEN_HOST}{root}{ENDPOINTS[kind]}"


def build_payload(model: str, kind: str) -> dict[str, Any]:
    """一次最小请求的完整载荷（`model` + 单条 prompt + 最低档参数）。"""
    return {"model": model, "prompt": PROMPT, **PAYLOADS[kind]}


def _api_key(data: dict) -> str:
    """凭证 JSON 里的 API Key（与 `GenericProvider` 同一套别名）；缺则空串。"""
    for field in API_KEY_FIELDS:
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def load_credential(db_path: str, secret: str, provider: str = "zen") -> dict | None:
    """从公共凭证池取一条可用凭证的 JSON；没有返回 None（不抛，交给三态判定）。"""
    try:
        db = Database(db_path)
        cipher = CredentialCipher(secret)
        row = db.connect().execute(
            "SELECT data_enc FROM credentials WHERE provider = ? AND enabled = 1 "
            "AND disabled = 0 ORDER BY health DESC, created_at", (provider,)).fetchone()
    except Exception:  # noqa: BLE001 - 库不存在/密钥不对都归「无法判定」
        return None
    if row is None:
        return None
    try:
        return json.loads(cipher.decrypt(row["data_enc"]).decode("utf-8"))
    except Exception:  # noqa: BLE001 - 解密失败同样是环境问题
        return None


def parse_response(status: int, body: str) -> dict[str, Any]:
    """把回包压成 `{top_fields, data_fields, item_fields, item_count, error}`。

    `item_fields` 是 `data[0]` 的键名并集——`data[]` 形状就是本议题要写死的结论
    （`url` / `b64_json` / `revised_prompt` 决定透传能不能原样返回）。
    """
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError):
        return {"top_fields": [], "data_fields": [], "item_fields": [],
                "item_count": 0, "error": body[:200]}
    if not isinstance(parsed, dict):
        return {"top_fields": [], "data_fields": [], "item_fields": [],
                "item_count": 0, "error": body[:200]}
    items = parsed.get("data")
    rows = items if isinstance(items, list) else []
    item_fields: set[str] = set()
    for row in rows:
        if isinstance(row, dict):
            item_fields.update(row.keys())
    error = parsed.get("error")
    if isinstance(error, dict):
        error = error.get("message") or json.dumps(error, ensure_ascii=False)
    return {
        "top_fields": sorted(parsed.keys()),
        "data_fields": sorted(items.keys()) if isinstance(items, dict) else [],
        "item_fields": sorted(item_fields),
        "item_count": len(rows),
        "error": str(error)[:200] if error else "",
    }


def verdict(status: int, parsed: dict[str, Any]) -> tuple[str, str]:
    """三态判定：`(verdict, error)`。

    只有 **2xx + 非空 `data[]`** 才算 `allowed`——200 但 `data` 为空/缺字段等于
    「端点存在但不出图」，不能当成可透传；4xx 是上游明确拒绝；5xx 是上游自己的
    问题，判 `unknown` 而不是 `rejected`（否则一次抖动会被写成「不支持」）。
    """
    if 200 <= status < 300:
        if parsed["item_count"]:
            return "allowed", ""
        return "unknown", f"empty_data:{parsed['error'] or 'no data[] items'}"
    if 400 <= status < 500:
        return "rejected", parsed["error"] or f"http_{status}"
    return "unknown", parsed["error"] or f"http_{status}"


def exit_code_for(result: str) -> int:
    return {"allowed": EXIT_ALLOWED, "rejected": EXIT_REJECTED}.get(result, EXIT_UNKNOWN)


async def probe(kind: str, model: str, api_key: str, root: str,
                transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """发一次请求并返回结论行（网络异常也压成结论，不抛出）。"""
    url = endpoint_url(root, kind)
    payload = build_payload(model, kind)
    # Zen 免费档要过门禁伪装（UA / session / <env>），裸请求会被 Cloudflare 挡成
    # 403 `error code: 1010`，那不是上游结论。带 Key 时再覆盖成 `Bearer <key>`。
    headers = dict(gate_headers(profile="v2"))
    headers["content-type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        async with httpx.AsyncClient(timeout=60, transport=transport) as client:
            response = await client.post(url, json=payload, headers=headers)
        status, body = response.status_code, response.text
    except Exception as error:  # noqa: BLE001 - 网络问题归「无法判定」
        status, body = 0, f"{type(error).__name__}: {' '.join(str(error).split())}"
    parsed = parse_response(status, body)
    result, error = verdict(status, parsed)
    return {
        "kind": kind, "url": url, "model": model, "http_status": status,
        "verdict": result, "error": error,
        "top_fields": parsed["top_fields"], "data_fields": parsed["data_fields"],
        "item_fields": parsed["item_fields"], "item_count": parsed["item_count"],
        "exit_code": exit_code_for(result),
    }


def report(rows: list[dict[str, Any]]) -> int:
    """逐行打 JSON，返回进程退出码（各端点最大值，放行不会被拒绝盖住）。"""
    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    return max((row["exit_code"] for row in rows), default=EXIT_UNKNOWN)


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="探测上游免费档是否放行 images / videos 生成")
    parser.add_argument("--kind", choices=(*KINDS, "all"), default="all",
                        help="探测哪个端点（默认两个都探）")
    parser.add_argument("--model", default="",
                        help="上游模型名；留空取凭证里的默认模型")
    parser.add_argument("--provider", default="zen", help="凭证渠道（默认 zen，免费档）")
    parser.add_argument("--real-upstream", dest="real_upstream", action="store_true",
                        help="真发请求（默认只干跑，不消耗上游额度）")
    parser.add_argument("--dry-run", dest="real_upstream", action="store_false",
                        help="只打印将要发出的请求形状（默认行为）")
    parser.add_argument("--db", default="data/coding2api.sqlite3", help="主库路径")
    args = parser.parse_args(argv)

    kinds = list(KINDS) if args.kind == "all" else [args.kind]
    # 没有 `.env` / `APP_SECRET` 时不能直接崩：那等于「环境没配好」，按无凭证
    # 处理（干跑仍打印形状，实测则落 `unknown` 而不是假装「上游不支持」）。
    try:
        secret = load_settings().app_secret
    except Exception:  # noqa: BLE001 - 缺配置属于环境问题
        secret = ""
    credential = load_credential(args.db, secret, args.provider) if secret else None
    api_key = _api_key(credential or {})
    model = args.model or str((credential or {}).get("default_model") or "gpt-image-1")
    root = DEFAULT_API_ROOT
    if not args.real_upstream:
        print(f"干跑（未发出站）：{len(kinds)} 个端点，模型 {model}，"
              f"凭证 {'有' if credential else '无'}，根 {root}")
        for kind in kinds:
            print(json.dumps({"kind": kind, "url": endpoint_url(root, kind),
                              "payload": build_payload(model, kind)},
                             ensure_ascii=False))
        return EXIT_ALLOWED
    rows = [await probe(kind, model, api_key, root) for kind in kinds]
    return report(rows)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
