"""`Executor.create_embeddings` 的分支：无向量渠道、轮换耗尽、上游拒绝。

端到端形状已由 `tests/api/test_embeddings.py` 覆盖，这里专测执行层里那些
**API 层走不到**的分支（多凭证轮换、`NoProviderForModel` 兜底、DEAD 尝试行
已落则不重复记账）。
"""

from __future__ import annotations

import pytest

from src.compat.openai.request import InvalidRequest, ModelNotFound
from src.db.conn import Database
from src.db.crypto import CredentialCipher
from src.db.migrate import apply_schema
from src.db.repo import CredentialRepository
from src.engine.executor import (
    Executor,
    ExecutorDeps,
    NoHealthyCredential,
)
from src.engine.model_resolver import ProviderCatalog
from src.engine.scheduler import Scheduler
from src.provider.base import ErrKind
from tests.helpers.chat import chat_request as _request
from tests.helpers.constants import SECRET


class Rejected(Exception):
    def kind(self) -> ErrKind:
        return ErrKind.INVALID


class Dead(Exception):
    def kind(self) -> ErrKind:
        return ErrKind.DEAD


class EmbeddingProvider:
    """向量替身：脚本里每项是异常类或响应 dict（越界重复最后一项）。"""

    id = "zen"
    # 可选能力标记：路由只看它（不看 `create_embeddings` 存不存在）。
    supports_embeddings = True

    def __init__(self, script) -> None:
        self.script = script
        self.calls = 0

    async def create_embeddings(self, _credential_data, payload, model):
        index = min(self.calls, len(self.script) - 1)
        self.calls += 1
        item = self.script[index]
        if isinstance(item, Exception):
            raise item
        return item

    def list_models(self, _credential_data):
        return []


class ChatOnlyProvider:
    """聊天替身 + **有桩但未声明**向量能力：证明路由不看方法存在性。"""

    id = "trae"

    async def stream_chat(self, *_args, **_kwargs):
        yield None

    async def create_embeddings(self, *_args, **_kwargs):
        raise AssertionError("should never be called")


OK = {"object": "list", "data": [], "usage": {"prompt_tokens": 0}}


@pytest.fixture()
def credentials(tmp_path):
    db = Database(tmp_path / "emb.sqlite3")
    apply_schema(db.connect())
    repository = CredentialRepository(db, CredentialCipher(SECRET))
    yield repository
    db.close()


def _executor(credentials, providers, **kwargs):
    kwargs.setdefault("scheduler", Scheduler())
    return Executor(ExecutorDeps(providers=providers, credentials=credentials,
                                 default_model="glm-5.2", **kwargs))


async def test_create_embeddings_requires_vector_channel(credentials):
    """一个声明了向量的渠道都没有 → 404 `model_not_found`，不是 503 也不是 400。"""
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    executor = _executor(credentials, {"trae": ChatOnlyProvider()})
    with pytest.raises(ModelNotFound, match="not available for embeddings"):
        await executor.create_embeddings(_request(model="glm-5.2"))


async def test_create_embeddings_binding_to_chat_only_channel_is_404(credentials):
    """Key 绑定到没有向量能力的渠道 → 404（`@渠道` 同理，见 API 层用例）。"""
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    executor = _executor(credentials, {"trae": ChatOnlyProvider()})
    with pytest.raises(ModelNotFound, match="not available for embeddings"):
        await executor.create_embeddings(_request(model="glm-5.2"),
                                         provider_binding="trae")


async def test_create_embeddings_rotates_to_second_credential(credentials):
    """第一个号判死 → 换号后成功，且只有成功那一次落统计行。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    credentials.add(provider="zen", credential_data={"api_key": "b"})
    records: list[dict] = []
    executor = _executor(credentials, {"zen": EmbeddingProvider([Dead(), OK])},
                         stats=type("S", (), {"record": lambda _self, **kw:
                                              records.append(kw)})())
    result = await executor.create_embeddings(_request(model="emb"))
    assert result == OK
    # DEAD 先落一条尝试行（ok=False），成功后落成功行——共两条，分属两个号
    assert [row["ok"] for row in records] == [False, True]
    assert records[-1]["input_tokens"] == 0


async def test_create_embeddings_exhausted_rotation_raises_503(credentials):
    """唯一可用号持续失败（轮换预算耗尽）→ 503，只落一条收尾行。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    records: list[dict] = []
    executor = _executor(credentials, {"zen": EmbeddingProvider([RuntimeError("x")])},
                         stats=type("S", (), {"record": lambda _self, **kw:
                                              records.append(kw)})())
    with pytest.raises(NoHealthyCredential):
        await executor.create_embeddings(_request(model="emb"))
    assert [row["ok"] for row in records] == [False]
    assert records[0]["error_type"] is not None


async def test_create_embeddings_invalid_after_budget_raises_404(credentials):
    """轮换预算耗尽时最后一类错误是 INVALID → 404 `model_not_found`（不是 503）。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    executor = _executor(credentials, {"zen": EmbeddingProvider([Rejected()])})
    with pytest.raises(ModelNotFound, match="model not found: emb"):
        await executor.create_embeddings(_request(model="emb"))


async def test_create_embeddings_dead_attempt_row_is_not_duplicated(credentials):
    """DEAD 尝试行已落库 → 耗尽时不再追加收尾行（一次请求一行）。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    records: list[dict] = []
    executor = _executor(credentials, {"zen": EmbeddingProvider([Dead()])},
                         stats=type("S", (), {"record": lambda _self, **kw:
                                              records.append(kw)})())
    with pytest.raises(NoHealthyCredential):
        await executor.create_embeddings(_request(model="emb"))
    # DEAD 的尝试行由 `_note_upstream_error` 落，收尾行被 `attributed` 跳过
    assert len(records) == 1


async def test_create_embeddings_without_selectable_credential_is_503(credentials):
    """池里一个可选凭证都没有（首轮选号即 None）→ 503 + 一条收尾行。"""
    # 一个凭证都不加：渠道有向量能力，但池里没有可选号
    records: list[dict] = []
    executor = _executor(credentials, {"zen": EmbeddingProvider([OK])},
                         stats=type("S", (), {"record": lambda _self, **kw:
                                              records.append(kw)})())
    with pytest.raises(NoHealthyCredential):
        await executor.create_embeddings(_request(model="emb"))
    assert [row["ok"] for row in records] == [False]


async def test_create_embeddings_rejected_with_no_rotation_budget_is_404(credentials):
    """轮换预算只有 1：单次 INVALID 直接 404（不落到「无可用凭证」）。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    executor = _executor(credentials, {"zen": EmbeddingProvider([Rejected()])},
                         scheduler=Scheduler(max_rotate=1))
    with pytest.raises(ModelNotFound, match="model not found: emb"):
        await executor.create_embeddings(_request(model="emb"))


async def test_create_embeddings_dead_with_no_rotation_budget_skips_final_row(
        credentials):
    """预算 1 且已落过 DEAD 尝试行：收尾行被跳过（一次请求一行）。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    records: list[dict] = []
    executor = _executor(credentials, {"zen": EmbeddingProvider([Dead()])},
                         scheduler=Scheduler(max_rotate=1),
                         stats=type("S", (), {"record": lambda _self, **kw:
                                              records.append(kw)})())
    with pytest.raises(NoHealthyCredential):
        await executor.create_embeddings(_request(model="emb"))
    assert len(records) == 1


async def test_create_embeddings_no_usage_keeps_tokens_null(credentials):
    """上游没给 usage：token 记 NULL（不拿 0 冒充「零用量」）。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    records: list[dict] = []
    executor = _executor(credentials, {"zen": EmbeddingProvider([{"data": []}])},
                         stats=type("S", (), {"record": lambda _self, **kw:
                                              records.append(kw)})())
    assert await executor.create_embeddings(_request(model="emb")) == {"data": []}
    assert records[0]["input_tokens"] is None
    assert records[0]["output_tokens"] is None


async def test_create_embeddings_unknown_provider_suffix_is_404(credentials):
    """`emb@nope`（渠道不存在）→ 404：对调用方就是「没有这个模型」。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    executor = _executor(credentials, {"zen": EmbeddingProvider([OK])})
    with pytest.raises(ModelNotFound, match="model not found: emb@nope"):
        await executor.create_embeddings(_request(model="emb@nope"))


async def test_create_embeddings_unknown_model_with_ready_catalog_is_404(credentials):
    """目录已就绪但没登记该模型 → 404（不扇出到不认它的上游）。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    executor = _executor(credentials, {"zen": EmbeddingProvider([OK])},
                         model_aliases={"zen": {"emb": "emb"}})
    with pytest.raises(ModelNotFound, match="model not found: ghost"):
        await executor.create_embeddings(_request(model="ghost"))


async def test_create_embeddings_known_model_with_ready_catalog_passes(credentials):
    """目录已就绪且登记了该模型 → 正常放行（不被「未知模型」误拦）。"""
    credentials.add(provider="zen", credential_data={"api_key": "a"})
    provider = EmbeddingProvider([OK])
    executor = _executor(credentials, {"zen": provider},
                         model_aliases={"zen": {"emb": "emb"}})
    assert await executor.create_embeddings(_request(model="emb")) == OK
    assert provider.calls == 1


async def test_create_embeddings_capability_rejection_stays_400(credentials):
    """能力类拒绝（CAPABILITY：模型存在但不会向量）仍是 400，不是 404。"""

    class Unsupported(Exception):
        def kind(self) -> ErrKind:
            return ErrKind.CAPABILITY

    credentials.add(provider="zen", credential_data={"api_key": "a"})
    executor = _executor(credentials, {"zen": EmbeddingProvider([Unsupported()])})
    with pytest.raises(InvalidRequest) as caught:
        await executor.create_embeddings(_request(model="emb"))
    assert not isinstance(caught.value, ModelNotFound)
    assert "not available on any configured upstream" in str(caught.value)


# ------------------------------------------------- 候选收窄（向量能力集）

async def test_create_embeddings_narrows_to_vector_capable_provider(credentials):
    """混合候选：只有声明了 `create_embeddings` 的渠道被选中，chat-only 不白打。"""
    credentials.add(provider="trae", credential_data={"accessToken": "a"})
    credentials.add(provider="zen", credential_data={"api_key": "b"})
    vector = EmbeddingProvider([OK])
    chat_only = ChatOnlyProvider()
    executor = _executor(credentials, {"trae": chat_only, "zen": vector})
    # 默认模型 glm-5.2 → 候选含全部内置渠道，但向量能力集只有 zen
    assert await executor.create_embeddings(_request(model="glm-5.2")) == OK
    assert vector.calls == 1


async def test_create_embeddings_generic_provider_is_candidate(credentials):
    """generic 渠道实现了 `create_embeddings` → 它的向量模型不再 404。

    COD-52：任意 OpenAI 兼容上游都走这条路径（generic / GENERIC_CHANNELS
    多实例），未实现时 `/v1/embeddings` 一律 404 model_not_found。
    """
    credentials.add(provider="generic", credential_data={"api_key": "sk-x"})
    vector = EmbeddingProvider([OK])
    vector.id = "generic"
    executor = _executor(credentials, {"generic": vector})
    assert await executor.create_embeddings(_request(model="bge-m3")) == OK
    assert vector.calls == 1


async def test_create_embeddings_dynamic_generic_instance_is_candidate(credentials):
    """`GENERIC_CHANNELS` 的多实例（如 `groq`）同样参与向量路由。"""
    credentials.add(provider="groq", credential_data={"api_key": "sk-x"})
    vector = EmbeddingProvider([OK])
    vector.id = "groq"
    executor = _executor(credentials, {"groq": vector},
                         provider_catalog=ProviderCatalog(dynamic=("groq",)))
    assert await executor.create_embeddings(_request(model="bge-m3@groq")) == OK
    assert vector.calls == 1
