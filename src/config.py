"""启动配置：pydantic-settings 绑定 env。

立项定义的配置项在此定型，缺必填项在进程启动阶段失败。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import cached_property
from typing import Any
from urllib.parse import urlsplit

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 只借用受信反代的**解析口径**（见 trusted_proxies_problem 的复用说明）。
# access.py 不反向依赖 config，不构成循环导入。
from .auth.access import _parse_networks, split_entries
from .netaddr import is_loopback_host
from .observability.otlp import endpoint_problem as otlp_endpoint_problem
from .provider.generic.protocol import split_protocol

_CODEBUDDY_CN = "https://copilot.tencent.com"
_CODEBUDDY_INTL = "https://www.codebuddy.ai"

# 通用上游实例名：会进 `@名字` 后缀与统计键，故限制为 URL-safe 小写。
_GENERIC_CHANNEL_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


def public_base_url_problem(value: str) -> str | None:
    """`PUBLIC_BASE_URL` 的形态问题（None = 合法）。

    必须是 `http(s)://主机` 形态。它是 TRAE 回调的权威基址
    （`admin_auth.resolve_public_callback_url`）：漏写 `://` 会让回调拼成
    相对路径（`127.0.0.1:8000/authorize`），浏览器打开必然「网络错误」，而
    服务本身照常 200——登录静默失败，没有报错可查。所以配置层直接挡下，
    doctor 与运行期改写走同一份判定。
    """
    text = value.strip()
    if not text.startswith(("http://", "https://")):
        return ("PUBLIC_BASE_URL 必须以 http:// 或 https:// 开头"
                f"（当前 {value!r}）；正确示例：https://ai.example.com")
    try:
        hostname = urlsplit(text).hostname
    except ValueError as error:
        return (f"PUBLIC_BASE_URL 无法解析（{error}）；"
                "正确示例：https://ai.example.com")
    if not hostname:
        return (f"PUBLIC_BASE_URL 缺少主机名（当前 {value!r}）；"
                "正确示例：https://ai.example.com")
    return None


def trusted_proxies_problem(*, trust_proxy: bool, trusted_proxies: str,
                            require_trusted_proxies: bool) -> str | None:
    """`TRUST_PROXY` / `TRUSTED_PROXIES` 组合的形态问题（None = 合法）。

    `require_trusted_proxies`（默认 false）是**可选的启动硬拒开关**：默认不判，
    因为存量部署大量是「前面恰好一层受信反代、名单留空」的旧形态
    （`src/auth/access.py` 的 `_peer_trusted` 对空名单返回 True 就是为兼容它），
    默认改成硬拒等于升级即起不来。只有运维明确知道不该留空时置 true。

    置 true 后本函数挡两类配置：
    - `TRUST_PROXY=true` 且名单为空：采信任意对端的 `X-Forwarded-For`，
      该头由客户端可写 → API Key 的 `allowed_ips` 与登录限流失效。
    - 名单非空但一条都解析不出：运行期是 fail closed（不采信 XFF），可运维
      容易误以为名单已生效，写出「安全但其实全不走反代」的静默错配。

    解析口径**复用** `src/auth/access.py` 的 `split_entries` / `_parse_networks`：
    另写一份正则必然与运行期的容错规则漂移（比如 `10.0.0.1/24` 这种
    `strict=False` 能收的写法），doctor 说「没问题」而实际不生效比不检查更糟。
    """
    if not require_trusted_proxies:
        return None
    if not trust_proxy:
        # 不采信 XFF 就没有这条风险面，不该因为「名单没配」被拦。
        return None
    if not split_entries(trusted_proxies):
        return ("TRUST_PROXY=true 但 TRUSTED_PROXIES 为空：X-Forwarded-For 可被"
                "任意客户端伪造，API Key 的 allowed_ips 与登录限流都会失效；"
                "修法二选一：配置 TRUSTED_PROXIES（受信反代对端的 IP/CIDR，"
                "逗号分隔），或关闭 TRUST_PROXY")
    if not _parse_networks(trusted_proxies):
        return (f"TRUSTED_PROXIES 没有任何一条能解析成 IP/CIDR（当前 "
                f"{trusted_proxies!r}）：运行期会 fail closed（不采信 "
                "X-Forwarded-For），但 TRUST_PROXY 仍开着、容易误以为名单已生效；"
                "请改成受信反代对端的 IP/CIDR（如 172.31.250.0/24），或关闭 TRUST_PROXY")
    return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", frozen=True)

    # 安全
    app_secret: str
    admin_usernames: str = ""

    # 服务
    public_base_url: str = "http://127.0.0.1:8000"
    # OAuth 回调基址强制覆盖（如 http://127.0.0.1:8000）。留空 = 沿用旧行为：
    # 基址为回环而请求来自 LAN host 时，回调改写成请求 origin。场景：服务在
    # NAS/远程机上，TRAE 授权页只认回环回调，需固定回调基址；设了之后无论
    # 管理台从哪个 Host 打开，resolve_public_callback_url 都用此值。
    oauth_callback_base: str = ""
    host: str = "127.0.0.1"
    port: int = 8000
    data_dir: str = "./data"
    # 用户文件（PBKDF2 users.txt）：唯一用户源，启动时必须存在且至少一个有效用户
    users_file: str = "secrets/users.txt"
    log_level: str = "INFO"
    # Host 白名单（防 DNS rebinding）：逗号分隔；空 = 本地默认 + PUBLIC_BASE_URL 主机
    allowed_hosts: str = ""
    # 额外放行 FastAPI TestClient 的默认 Host `testserver`。**仅测试用**，默认
    # 关闭：单标签主机名可能被本地 DNS 搜索域解析到本服务，等于给 DNS rebinding
    # 留了一个免校验入口。测试由 conftest 的 autouse 夹具置 true。
    allow_test_host: bool = False
    # 是否暴露 /docs 与 /openapi.json：默认关闭（匿名可拉全量 API 结构）。
    # 本地调试需要 Swagger 时置 true
    enable_docs: bool = False
    # 是否采信 X-Forwarded-For 判定来源 IP（API Key 的 allowed_ips 白名单用）。
    # 默认 false：XFF 由客户端可写，直连部署下信它等于白名单形同虚设。
    # 仅在「本服务前面恰好一层受信反代」时开启，届时取 XFF 最后一个条目。
    trust_proxy: bool = False
    # 受信反代的对端地址（逗号分隔 IP/CIDR）。为空 = 采信任意对端（旧行为，
    # 仅在服务端口只对反代开放时成立）；非空时只有对端命中白名单才解析 XFF。
    # 有直连入口（如 docker 把 PORT 发布到 0.0.0.0）时必须显式配这一项，
    # 否则攻击者可自带 `X-Forwarded-For: <白名单IP>` 绕过 Key 的 allowed_ips。
    trusted_proxies: str = ""

    # 全站 IP 黑名单（逗号分隔 IP/CIDR，可热更）：命中即 403，拦在鉴权之前。
    # 与 API Key 的 `allowed_ips`（白名单）是两层独立策略：那个按 Key 配、
    # 空 = 放行；这个是全站一层、空 = 不拦。用于撞库 / 扫描来源在应用层先挡，
    # 不替代反代 / 防火墙——它 **fail open**（读路径解析不出来就当没配），
    # 宁可放过也不能因为一条脏数据把全站挡在门外。
    blocked_ips: str = ""

    # 跨源（CORS）允许来源白名单（逗号分隔的完整 Origin，如
    # `https://chat.example.com`）。**默认空 = 完全不放开**，行为与引入 CORS 前
    # 一致（不带任何 `Access-Control-Allow-Origin`）。非空时只对**精确命中**的
    # 来源回显该 Origin（不使用 `*`：通配与带凭证的请求冲突，也会把管理台
    # 暴露给任意网页）。不支持子域通配，需要子域就逐条列出。
    # 由 `webapp.security.cors_middleware` 消费：**仅覆盖 `/v1/*`**，认证方式限
    # `Authorization: Bearer` 与 `X-Api-Key`。管理台 API（`/api/*`）只支持同源
    # 访问——不发 `Access-Control-Allow-Credentials`，跨源带 Cookie 的 fetch 会被
    # 浏览器拦下。
    cors_allow_origins: str = ""

    # 是否把「TRUST_PROXY=true 但 TRUSTED_PROXIES 为空」当成启动失败。
    # 环境变量 `REQUIRE_TRUSTED_PROXIES`。
    # **默认 false = 保持旧行为**：存量部署大量是「前恰好一层受信反代 + 名单
    # 留空」的形态（`_peer_trusted` 对空名单返回 True 正是为兼容它），默认硬拒
    # 等于升级即起不来，只保留 doctor 的 WARN 主动提示。知道本部署不该留空时
    # 置 true，可在启动期挡下「反代旁还有直连入口」这类配置失误。
    require_trusted_proxies: bool = False

    # 上游（白名单内的地址才可接收真实 Token）
    codebuddy_api_endpoint: str = _CODEBUDDY_CN
    codebuddy_allowed_endpoints: str = f"{_CODEBUDDY_CN},{_CODEBUDDY_INTL}"
    # 出站自称的 CodeBuddy CLI 版本（国内站 / 国际站各一项）。国内站 2.191.3
    # 对齐官方 `@tencent-ai/codebuddy-code@2.191.3` Linux CLI 形态（2026-12-25
    # 起 CN 风控按头集合/设备校验，旧值会首条 chat 后被吊销会话）；旧值 2.107.0
    # 仍可作回退。影响身份头（X-IDE-Version / X-Client-Version / UA 等），
    # 不改端点与鉴权。
    codebuddy_cli_version: str = "2.191.3"
    codebuddy_intl_cli_version: str = "2.190.0"
    # CodeBuddy 国际版（www.codebuddy.ai）：与国内站**同协议同账号体系**的独立
    # 渠道。为什么要独立渠道而不是改 CODEBUDDY_API_ENDPOINT 切站点：端点是
    # 进程级单值，切过去会让所有存量国内站凭证立刻打到国际站（403/额度错配）。
    # 两个站点可同时持有凭证，各走各的 endpoint、节流器、OAuth 设备码流程。
    codebuddy_intl_api_endpoint: str = _CODEBUDDY_INTL
    # 国际站自己的白名单：刻意**不含**国内站主机。两站 Token 由不同网关签发，
    # 混发等于把国内站 token 递到国际站（反之亦然），这是凭证泄露面。
    codebuddy_intl_allowed_endpoints: str = _CODEBUDDY_INTL
    # OpenCode Zen 免费层：端点固定，UA 版本是门禁的一部分（<阈值 → 426）。
    # Zen 无凭证、不携带任何用户 Token，端点的白名单校验只为防误配。
    zen_api_endpoint: str = "https://opencode.ai"
    zen_allowed_endpoints: str = "https://opencode.ai"
    zen_opencode_version: str = "1.18.0"
    # 门禁的移动靶部分做成配置（改完重启即生效，无需改代码）：
    # - 根路径：`/zen/v1`（默认，本仓 2026-10-28 实测 200）或 `/inference/v1`
    #   （第三方实测称已迁移；两条路径当前都 200，保留可切）；
    # - 门禁工具名：上游 10-14 收紧后第三方实测要求 `bash,glob,grep,read`
    #   四件套，本仓仍以两件套通过 —— 冲突未复验，默认不变；
    # - UA 模板：`{version}` 占位符代入版本号；空 = `opencode/<version>`。
    zen_api_root: str = "/zen/v1"
    # 模型清单根（空 = 跟随 zen_api_root）。官方 2.x 端点拆分后对话在
    # `/inference/openai/v1`、清单在 `/inference/v1`，需要分别配置。
    zen_models_root: str = ""
    # 客户端指纹档位：`legacy`（默认，1.x 形态）或 `v2`（2.x 形态：
    # 4 个 session 副本、client/project 头、b3/traceparent、`<env>` 块）。
    zen_client_profile: str = "legacy"
    zen_gate_tools: str = "bash,read"
    zen_user_agent: str = ""
    # 免费档模型**探活**开关（默认关）。探活会对每个免费模型真发一次推理
    # 请求（`_probe_one` 开 stream），而上游免费额度按请求计——每次刷新清单
    # 就把额度打光，真实对话因此恒 429。清单已带 `type`/`cost`，免费候选
    # 无需探活即可判定；官方客户端也不探活。需要验证上游是否真能用时再开。
    zen_probe_enabled: bool = False
    # 免费档出站桥（Bun 侧车）基址。上游按**出站 TLS/HTTP 栈指纹**分桶
    # 免费层：同 body/header/IP 下 Bun fetch 200，Python(OpenSSL) 与
    # Node(undici) 恒 `429 FreeUsageLimitError`。故免费档必须转发给本地 Bun
    # 侧车（`bridge/zen/bridge.ts`），由它出站；空 = 直连上游（仅付费档可用）。
    zen_bridge_url: str = ""
    # OpenCode Go（$10 订阅档）：与 zen 同厂**不同套餐**，基址是
    # `/inference/go`（三族各自一个根），认证是 Bearer Go key +
    # `x-opencode-session` 硬门禁，模型目录是 Go 自己的一份。端点与 zen 各自
    # 独立配置：两档可同时持有凭证，切档不改另一档。
    opencode_go_api_endpoint: str = "https://opencode.ai"
    opencode_go_allowed_endpoints: str = "https://opencode.ai"
    # 三族根（`openai` / `anthropic` / `gemini`）：Go 同一套 key 三协议都能走，
    # 这里选**出站**用哪族。默认 OpenAI（形状最简单、chat 载荷可直接发）。
    opencode_go_protocol: str = "openai"
    opencode_go_user_agent: str = "opencode/latest/cli"
    # Kilo Gateway 免费层：标准 OpenAI 协议、无门禁、无凭证，端点白名单同样
    # 只为防误配。免费模型由上游 `isFree` 标记识别（见 provider/kilo/client.py）。
    kilo_api_endpoint: str = "https://api.kilo.ai/api/gateway"
    kilo_allowed_endpoints: str = "https://api.kilo.ai/api/gateway"
    # 小浣熊（商汤）：标准 OpenAI 兼容网关，鉴权是网页会话 JWT（cookie
    # `xhx_token`）。白名单只为防误配，避免把用户的会话 JWT 发往未授权主机。
    raccoon_api_endpoint: str = "https://xiaohuanxiong.com"
    raccoon_allowed_endpoints: str = "https://xiaohuanxiong.com"
    # 小浣熊每日积分领取的**可选**领取侧车（`bridge/raccoon_captcha`）。
    # 空 = 不启用：签到发现可领取时直接提示「需网页端手动领取」，不再发必败的
    # `daily-claim`。指向侧车后，由它登录官方网页真实领取（含阿里云滑块）。
    raccoon_captcha_url: str = ""
    # WPS 灵犀：桌面端 agent-runtime 通路（三条请求一次对话），鉴权是 WPS 账号
    # cookie `wps_sid`。白名单同时收主域与 kdocs 回落域——对话面按这两个域
    # 顺序回落（kdocs 账号的集群在 lingxi.kdocs.cn），漏收会让回落直接 404。
    lingxi_api_endpoint: str = "https://lingxi.wps.cn"
    lingxi_allowed_endpoints: str = (
        "https://lingxi.wps.cn,https://lingxi.kdocs.cn"
    )
    # GitHub Copilot：聊天走 api.githubcopilot.com，换短期 token / 读额度走
    # api.github.com。两个主机都进白名单（防把 GitHub token 发往未授权主机）。
    copilot_api_endpoint: str = "https://api.githubcopilot.com"
    copilot_github_endpoint: str = "https://api.github.com"
    copilot_allowed_endpoints: str = (
        "https://api.githubcopilot.com,https://api.github.com"
    )
    # 设备码登录用的 GitHub OAuth App client id（默认官方 VS Code 扩展的公开
    # 值；部署者可用自己注册的 App 覆盖，设备码流程里它不是机密）。
    copilot_github_client_id: str = "Iv1.b507a08c87ecfe98"
    # Qwen Code（阿里，Qwen Subscription 档）：聊天走 api.qwen.ai 的 OpenAI
    # 兼容端点，登录 / token 刷新走 auth.qwen.ai（`OAUTH_HOST`），该档没有额度
    # 查询接口。白名单只为防误配（上游登录会下发 resource_url，默认同域）。
    qwen_code_api_endpoint: str = "https://api.qwen.ai/compatible-mode/v1"
    qwen_code_allowed_endpoints: str = "https://api.qwen.ai/compatible-mode/v1"
    # MiniMax Code（桌面端 OAuth 档）：聊天走 mavis 私有通路
    # （`{host}/mavis/api/v1/llm/v1/messages`，标准 Anthropic Messages），
    # 登录 / 刷新走账号中心（`{oauth_host}/oauth2/*`，设备码 + PKCE）。
    # **注意与 M Plan 订阅 Key 是两条通道**：付费订阅 Key 走官方公开端点
    # （`api.minimax.cn/v1` 或 `/anthropic`），配 `GENERIC_CHANNELS` 即可，
    # 不需要本渠道。白名单防误配：这里发的是 OAuth token，不是 API key。
    minimax_code_api_endpoint: str = "https://agent.minimax.cn"
    minimax_code_oauth_endpoint: str = "https://account.minimax.cn"
    minimax_code_allowed_endpoints: str = (
        "https://agent.minimax.cn,https://account.minimax.cn,"
        "https://agent.minimaxi.com,https://www.minimaxi.com"
    )
    # 站点区域：`cn`（国内站）或 `en`（国际站）。两套账号体系互不相通，
    # 写错会把 token 发往另一站（404/401），故取值在装配期校验。
    minimax_code_region: str = "cn"
    # 模型表覆盖（`id:名称:上下文:输出`，逗号分隔）。留空 = 先读上游公开
    # `/mavis/api/v1/models`，失败回落内置静态表（见 MINIMAX_CODE_MODELS）。
    minimax_code_models: str = ""
    # Qoder（阿里，COSY 私有协议）：真实账号渠道，端点白名单防止误把带 COSY
    # 签名的请求发往未授权主机。默认取国内版；国际版改这两个值并把国际版域名
    # 一并加入白名单。推理走 gateway.*，额度/登录走 openapi.*。
    qoder_api_endpoint: str = "https://openapi.qoder.com.cn"
    qoder_gateway_endpoint: str = "https://gateway.qoder.com.cn"
    qoder_allowed_endpoints: str = (
        "https://openapi.qoder.com.cn,https://gateway.qoder.com.cn,"
        "https://openapi.qoder.sh,https://api1.qoder.sh"
    )
    # CodeArts（华为云码道 / snap-access 盘古引擎）：AK/SK 签名渠道。白名单
    # 必须含 snap 引擎（推理/令牌/额度/签到）、STS（refresh）与门户（PKCE
    # 授权页）三个主机。
    codearts_api_endpoint: str = "https://snap-access.cn-north-4.myhuaweicloud.com"
    codearts_allowed_endpoints: str = (
        "https://snap-access.cn-north-4.myhuaweicloud.com,"
        "https://sts.cn-north-4.myhuaweicloud.com,"
        "https://codearts.huaweicloud.com"
    )
    # officeAce（华为云果办 / AgentArts）：OAuth + 开通校验走**控制面**
    # `agentarts.{region}.myhuaweicloud.com`；聊天走每账号各自的模型网关
    # `modelgw-XXXX.officeace.{region}.huaweicloud-agentarts.com`，该地址由
    # `client-permission-validate` 下发并存在凭证里（每个账号不同），故不在此配置，
    # 也不进白名单——它不是本服务能写错的值，而是上游签发的。这里只白名单控制面：
    # 带临时 AK/SK 签名的请求只会发往它。
    officeace_api_endpoint: str = "https://agentarts.cn-southwest-2.myhuaweicloud.com"
    officeace_allowed_endpoints: str = (
        "https://agentarts.cn-southwest-2.myhuaweicloud.com"
    )
    # 通用 OpenAI 兼容上游（标准端点，无逆向）：留空 = 不启用该渠道。
    # 接 Command Code / Kimi Code / MiniMax / 智谱免费档 / 自建 vLLM 等。
    # base_url 只接受 http(s)；白名单只防误配（凭证是真实 key，发错主机等于泄密）。
    generic_api_endpoint: str = ""
    generic_allowed_endpoints: str = ""
    generic_user_agent: str = ""
    # 上游没有 `/models` 时的静态模型表（逗号分隔）；留空则只用 `/models`。
    generic_models: str = ""
    # 额外通用上游实例（多渠道）：`名字=端点;名字2=端点2`。名字即渠道 id
    # （出现在 `@名字` 后缀、管理台下拉与统计里），须匹配 `[a-z][a-z0-9_-]*`
    # 且不得与内置渠道重名。留空 = 只有上面那条 `generic`。
    # 端点校验与 `GENERIC_API_ENDPOINT` 同一口径（`GENERIC_ALLOWED_ENDPOINTS`
    # 对全部实例生效）；`GENERIC_MODELS` 静态表对全部实例共用。
    generic_channels: str = ""
    # 按渠道出站代理（启动期项，见 provider/proxy.py）：格式
    # `渠道=代理URL;渠道2=代理URL2`，协议 http/https/socks5/socks5h；留空 = 直连。
    # 代理作用于连接池，运行中改值需重启，故不做热更。
    provider_proxies: str = ""
    # 出口 IP 粘性（「一号一出口」）：全局代理池，分号分隔；按凭证 id 稳定哈希
    # 分配，同一凭证重启后仍走同一出口。未配 = 沿用 `PROVIDER_PROXIES`/直连。
    # 注意：池成员增删会让部分凭证换桶（改池子本身就是要换出口）。
    credential_proxy_pool: str = ""

    # 路由与调度
    # 默认模型：六条渠道都已上架 `deepseek-v4.1-flash`（CB / TRAE / CodeArts /
    # codebuddy_intl 同名，Qoder 走别名 `dfmodel`），故默认值取它而不是老模型
    default_model: str = "deepseek-v4.1-flash"
    # TRAE 本账号拥有的访问身份（逗号分隔；`0` = 免费档，`1/2/3/5/100` 是各档
    # 付费会员 / 团队 / 内部身份）。上游 `get_detail_param` 的每个模型带
    # `display_contact_config.access.data.identity_list`：白名单不含 `0` 的模型
    # 对免费账号一律回 1005（权益不足）——出现在列表里比看不到更糟，用户选中必失败。
    # 因此按本值过滤：留空 = **不做身份过滤**（上游给什么就展示什么，老行为）；
    # 默认 `0` = 免费档口径。开通会员后改成 `0,1,2,3,5` 即可把会员模型放出来。
    # 只在 TRAE 渠道内生效——身份是渠道内属性，不能写进全局 MODEL_BLOCKLIST
    # （同名模型在别的渠道可能正常可用，issue #56）。
    trae_account_identities: str = "0"
    # TRAE 假定缓存命中率（0..1）：上游自 2026-10 起不再上报缓存命中
    # （`cache_read_input_tokens` 恒 0 / `prompt_cache_pool_record` 恒 null），
    # 但计费仍按缓存折扣。未上报时用该比例推算有效命中，供积分 / 成本估算；
    # 报表仍记 NULL（不撒谎）。默认 0.95 是上线时的保守起点；后台「缓存命中率
    # 校准」任务会用近 7 天余额差整窗反解并自动回写（生产实测 0.98）。
    trae_assumed_cache_ratio: float = 0.95
    # TRAE 对话通道选择：`create_agent_task`（默认，官方桌面客户端加密通道）或
    # `llm_utils_chat`（旧明文通道，上游 2026-12-26 起对所有请求回 403
    # access_rejected [U002]）。新通道遇 403 access_rejected 会自动回退旧通道。
    # 非热更，需重启。
    trae_chat_transport: str = "create_agent_task"
    # token 预刷新的提前量（小时）：距 access token 到期 ≤ 该值就提前换新。
    # 注意它对**短寿命渠道**会被自行封顶（CodeArts STS 只有 2h，见
    # `CodeArtsCredential.refresh_skew_cap_seconds`），所以调大它不会让短寿命
    # 渠道「提前更多」；反之把它调到远小于该渠道寿命的量级也没意义——真正的
    # 下界是预刷新任务的轮询周期，窗口窄于周期会整轮漏过导致凭证静默过期。
    refresh_skew_hours: int = 24
    # 到期排序窗口：把「距到期 ≤ 该秒数」的积分加总，作为选号第一排序指标（多者先用）；
    # CodeBuddy 是每日 100 积分 × N 的小包；≤0 关闭整套到期排序（次窗口一并失效）
    quota_expiry_window_seconds: int = 36 * 3600
    # 次要到期排序窗口：主窗口打平（含都为 0）时才比较，7 天覆盖一个完整的小包
    # 到期周期，避免只看 36h 而漏掉一周内仍会过期的积分；≤0 关闭该级
    quota_expiry_secondary_window_seconds: int = 7 * 86400
    # 成本档（默认关闭）：开启后在同一健康档同分凭证之间按最近窗口内
    # usage_events 实测单位价升序选号（便宜者优先，数据源是已有的 cost_usd）。
    # 关闭时排序键逐字节不变。
    cost_routing_enabled: bool = False
    # 延迟档（默认关闭）：开启后在同一健康档同分凭证之间按最近窗口内的 p50
    # 延迟升序选号（数据源是 usage_events 已有的 latency_ms）。关闭时排序键
    # 逐字节不变——样本不足的凭证排在有样本的之后，credential_id 仍为兜底。
    latency_routing_enabled: bool = False
    # 延迟聚合窗口（秒）：只统计该时间窗内的成功请求；≤0 视为空窗口（无数据）
    latency_window_seconds: int = 30 * 60
    # 样本阈值：窗口内成功样本少于该值的凭证视为无数据（不参与延迟比较）
    latency_min_samples: int = 5
    # 会话粘性 TTL（秒）：同一对话（消息前缀延续）的多轮请求固定用同一凭证，
    # 对话进行中不换号（避免上游风控与丢失上游提示词缓存）；凭证出错仍会
    # 正常轮换，成功后重新粘定。≤0 关闭粘性
    conversation_sticky_seconds: int = 3600
    # token 到期预警阈值（秒）：access token 剩余时间低于该值时管理台标红。
    # 展示阈值，不参与调度；与 REFRESH_SKEW_HOURS 分开——预刷新窗口是「何时
    # 续期」，这里是「何时该看」。
    token_expiry_warning_seconds: int = 3600

    # 后台任务
    # token 预刷新轮询周期（分钟）。真正的「何时续期」由 REFRESH_SKEW_HOURS
    # 决定，但短寿命渠道会把它封顶（CodeArts STS 只有 2h，见
    # `CodeArtsCredential.refresh_skew_cap_seconds`）——此时轮询周期成了唯一
    # 保证：周期必须**窄于**封顶窗口，否则刷新窗口整轮落在两次轮询之间，凭证
    # 会一直拖到到期才刷（实测：封顶 30min、周期 60min 时在到期瞬间才刷，
    # 上游 401 + 管理台恒标红）。默认 30min 与封顶窗口同宽。
    refresh_interval_minutes: int = 30
    quota_probe_minutes: int = 60
    # 模型目录兜底刷新周期（分钟）：没有它，模型列表只在有人调 /v1/models /
    # Playground 时才按 TTL 刷新——纯 API 用法的部署（客户端自己缓存了模型
    # 列表）会让别名表与落盘快照一起变陈旧。取 30 分钟是跟着 zen 免费模型判活
    # 缓存（30 分钟）对齐：再密也不会让 zen 多探活一次，只是白打其余渠道的
    # /models。
    model_catalog_minutes: int = 30
    # 模型可用性探活周期（分钟）：探仍被负缓存（「上游无此模型」）与已判死的
    # (渠道, 模型)，一次最小对话。0 = 关闭（默认关闭）：探活会真发上游请求、
    # 消耗额度，是否开启应由部署者按额度余量决定。开启后建议 ≥60 分钟——
    # 负缓存本身 6h 起步，比它更密只是白耗额度。判死行也靠这条周期复探恢复
    # （判死即从列表摘掉，没有到期时间）。
    model_probe_minutes: int = 0
    # 缓存命中率校准周期（分钟）：用 `credit_events` 余额差对 `usage_events`
    # token 反推上游实际缓存命中率，回写 `TRAE_ASSUMED_CACHE_RATIO`。样本以
    # (凭证, 天) 为单位，默认 6 小时一轮足够（余额探测本身约每小时一次）。
    cache_ratio_interval_minutes: int = 360
    # 成长中心（仅 CodeBuddy 有）：一轮领取的周期，以及是否允许不可逆动作
    # （抽奖/连登兑换/开 Buddy 盲盒/消耗补登卡）。这些动作无法撤销，
    # 需要保守部署时可关闭：关闭后仍会领取旅行礼物与任务奖励。
    growth_interval_minutes: int = 60
    growth_irreversible_actions: bool = True
    # 活跃上报（CodeBuddy 与 CodeBuddy 国际版）：默认关闭。给账号补发一条
    # 对话事件，续上成长中心连登天数/活跃地图，与积分、调度无关。官方条款禁止脚本
    # 篡改活动数据（处罚为取消资格并追回礼品），开启前请评估账号风险；上游改版即失效。
    activity_report_enabled: bool = False
    activity_report_hour: int = 10          # 本地（北京）时间整点窗口内执行一次
    # 每日签到的执行时点（本地时间，HH:MM，逗号分隔；留空 = 全天每 10 分钟
    # 检查一次的旧行为）。命中时点才跑一轮：上游签到本身幂等（回 ALREADY），
    # 但每次都要打 status+claim+回查三次，全天轮询纯属白打。抖动见下一项。
    checkin_times: str = ""
    # 签到抖动（分钟，0 = 不抖）：在时点**之前**提前一个随机偏移执行，避免
    # 一堆部署在同一分钟齐刷刷打上游。按「日期 + 时点」记去重键，抖动只改
    # 执行时刻、不改归属，不会让同一时点跑两次。
    checkin_jitter_minutes: int = 0
    # 跳过签到的渠道（逗号分隔，如 `raccoon,lingxi`）。上游长期停发时用它止损：
    # 签到任务照常跑、其它渠道不受影响，只把点名的渠道从签到里摘出去。
    # 与「暂停凭证」不同——`enabled=0` 会连聊天一起停掉，而这里只停签到。
    checkin_skip_providers: str = ""
    # 按需登录（小浣熊）：当日没拿到每日积分、且凭证里带了 `phone`/`password`
    # 时，签到会自己登录一次换新会话（上游只在登录时补发当天 300）。默认关：
    # 开启等于把账号密码纳入信任面，且脚本化登录的 ToS 灰度更重。每天每凭证
    # 最多一次，密码被拒即把凭证标成「需重新登录」并停手。
    raccoon_auto_login: bool = False
    # 服务端日志页（「任务与配置」→ 日志）：进程内环形缓冲的保留行数，
    # 0 = 关闭该页（端点返回 404）。只收本进程 logging 记录，不读文件。
    log_buffer_lines: int = 500
    # 日志**持久化**行数（`log_events` 环形表）：进程重启后仍能回看最近的日志，
    # 也支持按 `request_id` 回溯一次请求。0 = 不落库（只保留上面的内存环）。
    # 默认 2000 行：SQLite 单表几千行对写延迟无感，够覆盖「昨天出的问题今天查」。
    log_persist_lines: int = 2000
    # 运维告警：周期评估十类规则，命中即落 alert_events 并可选推送
    # webhook。webhook 留空 = 只留站内记录、不外推。
    alert_enabled: bool = True
    alert_webhook_url: str = ""
    # 额外出口：飞书 / Slack 的入站 Webhook 地址（留空 = 不启用）。消息体
    # 按各自格式单独构造，通用 webhook 仍发完整 JSON + 签名。
    alert_feishu_webhook_url: str = ""
    alert_slack_webhook_url: str = ""
    alert_interval_minutes: int = 5         # 评估周期（分钟），下限 1
    alert_silence_minutes: int = 30         # 同一 (规则, 对象) 的静默窗（分钟）
    # 告警迟滞：连续命中 N 轮才告警、连续 M 轮未命中才确认恢复。
    # for_ticks=1 等价于不做进入迟滞（保持向后兼容的默认）；clear_ticks=2
    # 避免单轮抖动就把告警撤掉。恢复通知会写 alert_events.resolved_at 并外推。
    alert_for_ticks: int = 1
    alert_clear_ticks: int = 2
    # 池耗尽：ready 少于该值即告警（0 关闭该规则）
    alert_pool_ready_min: int = 1
    # 任务连续失败：连续失败达到该次数即告警（0 关闭该规则）
    alert_task_failures: int = 3
    # token 临近到期：剩余时间少于该小时数即告警（0 关闭该规则）
    alert_token_expiry_hours: int = 24
    # 上游错误率骤升：统计窗内失败占比超过该值、且样本数足够时告警（0 关闭）
    alert_error_rate_threshold: float = 0.5
    alert_error_rate_min_requests: int = 20
    alert_error_rate_window_minutes: int = 15
    # 单 Key 用量暴涨：窗口内某把 Key 的 token 总量越过阈值即告警（0 关闭）。
    # 这是滥用/泄露信号（Key 被贴到仓库、多人共用），不是上游错误。
    alert_key_burst_tokens: int = 0
    alert_key_burst_window_minutes: int = 15
    # 非工作时段仍有请求：`[start, end)` 为工作时间（本地时区，跨零点合法），
    # start == end 关闭该规则；非工作时段请求数达到最小样本才告警（0 关闭）。
    # 刻意不做「多 IP 同 Key」：usage_events 不存 IP（零知识口径），审计里有
    # IP 但只覆盖登录/写操作，拿它做用量归因不可靠。
    alert_off_hours_start: int = 0
    alert_off_hours_end: int = 0
    alert_off_hours_min_requests: int = 0
    # 预算分层告警：当月（本地自然月）成本预算，达到 50/80/95/100% 分档告警。
    # 0 关闭该规则；成本只覆盖可定价明细（未匹配价表的不计入），detail 里给覆盖度。
    alert_budget_cny: float = 0.0
    alert_budget_levels: str = "50,80,95,100"
    # 渠道死亡告警：统计窗内该渠道有流量但**一次都没成功**。0 关闭该规则。
    # 与错误率互补：officeace 积分耗尽整批回 401，会被 fallback 稀释掉。
    # 默认开启：20 次请求全失败已足够说明渠道挂了，再少容易误报。
    alert_channel_dead_min_requests: int = 20
    alert_channel_dead_window_minutes: int = 60
    # 签到连续失败告警：同一凭证最近连续 N 轮签到都失败（成功一次即清零）。
    # 0 关闭。补 task_failed 看不见的「任务跑成功、上游业务返回失败」。
    alert_checkin_fail_min_streak: int = 3
    alert_checkin_fail_window_hours: int = 24
    # SQLite 备份后台任务：周期性把主库一致性快照（VACUUM INTO）写进
    # DATA_DIR/backups/，保留最近 BACKUP_KEEP 份。默认每日一次、留 7 份。
    # 备份周期取整日是因为库本身不大（几十 MB 量级），更密只是白占磁盘。
    backup_interval_minutes: int = 1440
    backup_keep: int = 7
    # 明细与运维流水保留期（天）。同时作用于 `usage_events` 与审计 / 签到 /
    # 积分流水 / 告警 / 成长记录 / 日志 / 内容冻结等 8 类数据。
    # 默认 45：小时汇总永久保留，45 天明细足以覆盖「最近一个半月排障」，
    # 而 `usage_events` 是库里最大的表（索引字节比表本身还大）。
    retention_days: int = 45
    # 上游状态页聚合后台任务：并发抓各模型 / 网关提供方的公开状态接口，归一化
    # 后存内存快照，管理台「上游状态」页只读展示。**只做解释不做决策**（状态页
    # 滞后于我们自己的模型级冷却）。不落盘：状态分钟级易变，重启后拿旧快照
    # 比显示「尚未抓取」更危险。
    upstream_status_enabled: bool = True
    upstream_status_minutes: int = 5            # 抓取周期（分钟），下限 1
    # 单源 HTTP 超时（秒）：8 个源并发抓，慢的那个不该拖住整轮。
    upstream_status_timeout_seconds: float = 10.0
    pacer_min_seconds: float = 5
    pacer_max_seconds: float = 20
    # CodeBuddy 聊天最小间隔：同渠道同凭证的「顺序连发」之间的最小请求间隔，
    # 避开频率风控；0 关闭节流。按凭证分桶、桶内允许并发：同渠道同模型的
    # 并发请求不再被逐级串行化（旧实现把它们推到 +5s、+10s）；只有上一请求
    # 已结束、紧接着又来一个时才补足间隔。（注意 11128 主因是内容指纹风控，
    # 见 codebuddy_sanitize_channel_markers 与 TECHNICAL.md §3.2，调间隔救不了）
    codebuddy_chat_min_interval: float = 5
    # CodeBuddy 国际版聊天最小间隔：与国内站**各自独立**的节流器与阈值。
    # 不共享的原因与 zen/kilo 同：共用一个 Pacer 会让两站请求排进同一条队列，
    # 国际站请求白等国内站的间隔（反之亦然）。默认 5s 对齐国内站。
    codebuddy_intl_chat_min_interval: float = 5
    # Zen 聊天最小间隔：zen 是匿名免费层，没有 CB/TRAE 那种账号级频率风控，
    # 默认 0（不节流）。刻意**不**与 codebuddy_chat_min_interval 共享 pacer：
    # zen 排在 CB/TRAE 后面会白白等满最小间隔（并发/连发时每个请求 +5s）。
    # 若上游对匿名免费层限流，可在此调大。
    zen_chat_min_interval: float = 0
    # Kilo 聊天最小间隔：同为匿名免费层（网关级 200 req/h/IP），默认 0。
    # 与 zen 各自独立：两条免费渠道互不排队。
    kilo_chat_min_interval: float = 0
    # OpenCode Go 聊天最小间隔：真实订阅渠道（有账号级风控），默认 0 不节流。
    # 与 zen 各自独立：两条同厂渠道互不排队。
    opencode_go_chat_min_interval: float = 0
    # 小浣熊聊天最小间隔：真实账号渠道，上游按**请求频率**限流（实测 6 并发
    # 即 429 `user_model_rate_limited`），并发上限由 pacer 的 max_concurrency
    # 兜住（默认 2），不需要额外的最小间隔。
    raccoon_chat_min_interval: float = 0
    # WPS 灵犀聊天最小间隔：真实账号渠道，上游按 run 计费且并发未取证，默认 0；
    # 需要给同一账号限速时调大（run 缓存与单飞已把重复计费压在客户端）。
    lingxi_chat_min_interval: float = 0
    # 小浣熊每账号并发上限：实测 5 并发放行、第 6 个 429。取 2 留余量，避免
    # 与用户其它客户端抢同一账号的并发额度。0 关闭上限。
    raccoon_max_concurrency: int = 2
    # Copilot / Qwen Code 聊天最小间隔：真实订阅渠道，默认 0（不节流）。
    # 前者按订阅席位、后者按账号 + IP 风控；各自独立节流器，与其余渠道互不排队。
    copilot_chat_min_interval: float = 0
    qwen_code_chat_min_interval: float = 0
    # MiniMax Code 聊天最小间隔：真实订阅渠道（签到积分按日发），默认 0。
    minimax_code_chat_min_interval: float = 0
    # Qoder 聊天最小间隔：真实账号渠道，上游有账号级频率风控，默认 5s
    # （对齐 CodeBuddy）。与 CB/TRAE/zen/kilo 各自独立，互不排队。
    qoder_chat_min_interval: float = 5
    # CodeArts 聊天最小间隔：真实账号渠道，默认 5s；独立节流器。
    codearts_chat_min_interval: float = 5
    # officeAce 聊天最小间隔：真实账号渠道（单账号单用户条款），默认 0——
    # 上游没有像 CodeArts 那样「每 60s 最多 3 会话」的硬限，实测并发下
    # 直接放行即可；被限流时走伪 200 的 81111/81114（模型级短冷却），
    # 不需要靠本地节流兜。另有独立节流器，与其余渠道互不排队。
    officeace_chat_min_interval: float = 0
    # 通用上游聊天最小间隔：默认 0（不节流）。配置它只用于压低自建网关/官方
    # API 的 RPM；限流本身由上游 429（SOFT 冷却凭证）表达。可热更。
    generic_chat_min_interval: float = 0
    # CodeArts 每账号在途并发上限：上游硬限「并发会话数 3」，超限的请求直接
    # 400 TM.00001041 并发超限（实测 77% 失败率的主因）。默认 3 对齐上游；
    # 0 关闭上限（回到「有在途就放行」，会再次击穿）。可热更。
    codearts_max_concurrency: int = 3
    # CodeArts 账号滑动窗口（秒，默认 60）：与上面的上限组合成「窗口内最多
    # 启动 N 次」。实测上游限制的不是「同时在途」而是「每账号每约 60s 最多
    # 3 个会话」——会话在 HTTP 流结束后仍滞留数十秒（打满 3 并发后，单请求
    # 直到约 68s 才恢复）。0 关闭窗口口径，退回纯在途上限。可热更。
    codearts_request_window_seconds: float = 60
    # 成本估算与模型目录（OpenRouter 公开接口，USD/百万 token）：人民币汇率
    # （1 USD = 该值 CNY）、目录刷新周期（分钟）与数据源 URL。汇率是运行时热更
    # 项（见 HOT_SETTINGS），来源是公开只读端点，无需密钥。一次抓取同时供成本
    # 估算、「模型列表」页与能力分（Artificial Analysis 指数）三处使用。
    usd_cny_rate: float = 6.70
    openrouter_catalog_minutes: int = 1440     # 模型目录刷新周期（分钟）：默认每日一次
    openrouter_models_url: str = "https://openrouter.ai/api/v1/models"
    # 内容风控自愈（11128）：出站 system/assistant 正文命中「伪装其他厂商
    # 官方客户端」指纹串时替换为占位符（客户端会话历史不受影响）。该拦截
    # 与凭证无关、换号无效，会话一旦带入指纹将持续 11128；false 关闭
    codebuddy_sanitize_channel_markers: bool = True
    # 指纹清洗规则表（issue #327）：JSON 文本，`{"enabled": …, "rules": [...]}`。
    # 这里是 env 种子默认值（空 = 只用内置规则表）；管理台「渠道配置」页的
    # 渠道覆盖优先于此。两站各一份——上游风控扩库节奏不同，需要分别灰度。
    codebuddy_sanitize_policy: str = ""
    codebuddy_intl_sanitize_policy: str = ""
    # 模型列表黑名单（fnmatch glob，逗号分隔）：滤掉非用户模型与老模型，
    # 只影响 /v1/models 与 playground 列表，直连指定不受影响。
    # 模式按**归一后的对外写法**匹配（见 api/model_merge.py::_block_names）：原代号、
    # 原代号的归一键、展示名、展示名的归一键四种写法任一命中即滤——用户照列表
    # 里看到的 `kimi-k3` / `Kimi K3` 写就能生效，老规则按原代号写也仍生效。
    # 覆盖此值时为完全替换（含默认噪音规则），增删请重写全量。
    # 默认口径（2026-10-31 与线上生效值等值，62 条；顺序按来源分组，fnmatch
    # 无语义差别）：**只展示当前在售的新模型**，四类一律滤掉——
    #   1. 上游内部/代理模型与自动路由占位：custom_model_* / *sub*agent* /
    #      summary / browser_use_* / file_search_agent（chat 报 3003 / 非用户模型）；
    #      default 与 codebuddy_intl 的 default-model/fast-model/balanced-model/
    #      primary-model/deep-model、Qoder 的 auto 是各上游的「自动路由」占位。
    #   2. 已被新一代取代的老模型：glm-4.* / glm-5 / glm-5.0* / glm-5.1 /
    #      glm-5.2* / glm-5v-* / glm-5-turbo（→ glm-5.3）、kimi-k2.* /
    #      kimi-k3（→ kimi-k3.1-pro）、minimax-m2.5/m2.7/m3（→ m3.1-flash）、
    #      deepseek-v3-* / deepseek-v4-*（→ v4.1-flash）、qwen3.7-* / qwen3-* /
    #      qwen3.6*（→ qwen3.8-max）、gpt-5.4/5.5/5.6*（→ gpt-6-sol / 6.1-sol）、
    #      hy3* / hy4-preview / hunyuan-*、seed-code-pro-*（TRAE 内部代号）、
    #      qwen3-vl-235b。
    #   3. 已下架的免费池与开源小模型：space-bunny（Kilo 已退役）、
    #      nemotron-3* / lfm2* / laguna* / north-mini-code / inkling-small /
    #      xing4.0-29b-a4 / glyph-cluster（Kilo 两次 121s 后 408）/
    #      openrouter-models-router。
    #   4. 渠道侧测试号与区域/日期快照代号（同一模型已有主名，留着只会让用户
    #      选中另一个价位）：deepseek-v4.1-flash-0930 / -bnt、glm-5.3-test /
    #      -zx、kimi-k3-test-1009 / -1019。**逐条登记，不用通用剥日期 / 剥区域
    #      尾缀**；`-1017` 快照则经 `MODEL_SYNONYMS` 显式登记归一到 `deepseek-v4.1-flash`
#      （不再作为独立对外条目，也不在此黑名单里）。
    # 刻意不加的：deepseek-v4.1-flash（含 -sg）/ kimi-k3.1-pro /
    #   glm-5.3*（含 flashx）/ mimo-v2.6* / qwen3.8-max / qwen3.8-flash /
    #   openpangu-2.0-* / gpt-6-* / grok-4.7 / gemini-3.8-flash（在售）。
    #   `qwen3.8-flash`（Qoder qfmodel）2026-10-27 实测 chat 成功（63→117 token），
    #   原先按「400 Execution failed」滤掉的判断已失效，故移出黑名单。
    #   豆包 Seed 2.1 族（`Seed-2.1-Pro-0915` / `Seed-2.1-Turbo` /
    #   `Seed-Evolving`）2026-11-24 实测仍是客户端主推的在售模型，原先的
    #   「整族已停售」判断已失效，故移出黑名单（issue #56）。内部代号
    #   `seed-code-pro-*` / `Doubao-Seed-2.0-Code` 改由上游
    #   `is_invisible_to_user` 过滤，不再靠这里兜。
    model_blocklist: str = (
        # ① 内部 / 代理模型与自动路由占位
        "custom_model_*,*sub*agent*,summary,browser_use_*,file_search_agent,"
        "default,fast,balanced,deep,primary,auto,sagitta,aquila,"
        # ② 已被新一代取代的老模型
        "glm-4.*,glm-5,glm-5-turbo,glm-5.0*,glm-5.1,glm-5v-*,glm-5.2*,glm.5.2*,"
        "kimi-k2.*,kimi-k2.5,kimi-k2.6,kimi-k2-thinking,kimi-k3,"
        "minimax-m2.5,minimax-m2.7,minimax-m3,deepseek-v3-*,deepseek-v4-*,"
        "qwen3.7-*,qwen3-*,qwen3.6*,qwen3-vl-235b,"
        "gpt-5.4,gpt-5.5,gpt-5.6*,hy3*,hy4-preview,hunyuan-*,"
        "seed-code-pro-*,"
        # ③ 已下架的免费池 / 开源小模型
        "space-bunny,nemotron-3-*,nemotron-3*,lfm2*,laguna*,north-mini-code,"
        "inkling-small,xing4.0-29b-a4,glyph-cluster,openrouter-models-router,"
        # ④ 渠道测试号与区域 / 日期快照代号
        "deepseek-v4.1-flash-0930,deepseek-v4.1-flash-bnt,"
        "glm-5.3-test,glm-5.3-zx,kimi-k3-test-1009,kimi-k3-1019"
    )
    # 诊断：把 /v1 入口的原始请求体落到 data/dumps/（排查客户端差异用）。
    # 热更项（管理台可开关，改动进审计）；落盘目录 0700、文件 0600、
    # 保留 200 个且不超过 24h——这是全服务唯一把用户对话写进磁盘的开关。
    dump_request_bodies: bool = False
    # 全站暂停（kill switch）：所有 API Key 鉴权的 /v1 端点立即返 503，
    # 管理台与登录保留可用——异常消耗/上游事故时一键止血。热更项。
    gateway_paused: bool = False
    # 暂停原因（只进日志与审计，不回显给调用方；留空按「未填原因」记）
    gateway_pause_reason: str = ""
    # 截断续写：上游以 finish_reason=length 截断时，同凭证自动续写，
    # 最多该次数后收尾；0 关闭。仅 length 触发（其余"空正文/代码块未闭合"
    # 判据经实测无支撑，未实现，见 TECHNICAL.md §3.4）
    auto_continue_max: int = 10
    # 非流式聚合整体超时（秒）：上游只支持流式，非流式由引擎聚合；上游连接
    # 半开停滞会让请求无限悬挂并占住凭证。超时按瞬态错误换号重试；≤0 关闭
    upstream_complete_timeout_seconds: int = 600
    # 流式首事件超时（秒）：上游接了连接却长时间不吐第一个**数据帧**时，
    # 在出帧前换号重试（此时切换安全，客户端还没收到任何内容）。注释帧/心跳
    # 不重置该计时。默认 0 = 关闭：实测慢上下文首字可达 40–71s，默认值会误杀
    # 正常请求，需在管理台显式打开（推荐 60）。可热更。
    stream_first_event_timeout_seconds: float = 0
    # 流式空闲超时（秒）：**已出帧**后上游长时间不再吐数据，只能以错误帧收尾
    # （半截输出不可回滚，换号会把两个账号的内容拼给客户端）。默认 0 = 关闭，
    # 推荐 300。可热更。
    stream_idle_timeout_seconds: float = 0
    # 按 model / model|effort 覆盖流式空闲超时（JSON 对象文本，默认 {} 不启用）。
    # 键为路由后的规范模型名（可带 |effort），值为 0–3600 之间的正数秒；
    # 命中优先 model|effort，其次 model，都未命中回落 stream_idle_timeout_seconds。
    # 可热更。
    model_idle_timeout_seconds: str = ""
    # 流式 usage 注入：对 OpenAI 兼容渠道在出站前补
    # `stream_options.include_usage=true`。上游只在该字段存在时才在末帧回
    # usage（raccoon 实测：没有就完全没有），缺失会让成本/配额统计整列 NULL。
    # 客户端显式传了 `include_usage` 就尊重它（setdefault 语义）；非 OpenAI
    # 形状的出口不注入。个别上游对未知字段报错时可在管理台关掉。可热更。
    stream_usage_include: bool = True
    # 短冷却「等待续上」（秒）：全池都在短冷却、没有立即可用候选时，若最短的
    # 剩余冷却不超过该值，则等待后重取一次（而不是直接 503）。等待期间不占
    # 在途租约，避免把并发请求堆成连接洪峰。默认 60：coding agent 收到 503
    # 只会立刻更密集地重试，原地等一轮比把失败甩给客户端更划算；上限 60 也
    # 保证慢失败不会超过多数客户端的读超时。0 = 关闭（快速失败）。可热更。
    short_cooldown_wait_seconds: float = 60
    # 非流式出口保活（秒）：`stream=false` 的请求在聚合完成前一个字节都不发，
    # 中间盒（CDN / 反代）的空闲超时会直接切连接。设为 N > 0 时，N 秒内没
    # 完成就改走 chunked，先吐空白字节再补 JSON 正文——空白是合法 JSON 前导
    # （RFC 8259 §2 `JSON-text = ws value ws`），解析器照常工作。
    # 默认 0 = 关闭：本部署 nginx `proxy_read_timeout 3600s` + frp TCP，
    # 链路上没有短空闲超时，实测 30 天 >60s 的成功请求 1741 个全部成功。
    # 只有在 CDN 后面（Cloudflare 100s 等）才需要打开，推荐 15。可热更。
    nonstream_keepalive_seconds: float = 0
    # Responses 多轮会话拼接（`previous_response_id`）：开启后服务端按
    # 「响应 id + api key + 模型」把上一轮的最小前缀拼回 input，客户端每轮
    # 只发增量（Codex/ChatGPT 系客户端默认做法）。关闭 = 恢复旧行为：一律
    # 400 要求全量重发（排查上游差异时用）。
    responses_session_cache: bool = True
    # 缓存条目存活时间（秒）：过期即未命中 → 400 要求全量重发。
    responses_session_ttl_seconds: int = 86400
    # 单 Key 保留的会话条数上限：超出按最旧淘汰（0 = 不保留，等同关闭）。
    responses_session_max_per_key: int = 200
    # 单账号在途请求上限（全局，跨渠道）：同一凭证并发达到该值后不再参与选号，
    # 避免把单账号打进上游限流/封号；0 = 不限。租约在请求结束后释放，另有
    # 600s TTL 兜底（见 src/engine/inflight.py）。
    max_inflight_per_credential: int = 0
    # 上下文压缩：按模型目录里的输入上限裁剪过长对话，避免撞上游硬
    # 限制（CodeBuddy 11115 prompt is too long）。enabled=false 完全关闭；
    # 目录里查不到上限的模型不受影响（宁可不裁剪也不猜一个数字去砍上下文）。
    # reserve=为模型回复预留的输出 token；safety_ratio=按上限的百分比留估算
    # 余量；min_keep=无论多长都保留的最近消息条数。
    context_compress_enabled: bool = True
    context_compress_reserve_tokens: int = 4096
    context_compress_min_keep_messages: int = 4
    context_compress_safety_ratio: float = 0.95
    # 粘性裁剪：一次裁到预算的 60% 并记住窗口起点，跨轮保持前缀不变，上游
    # 前缀缓存才能命中（见 engine/sticky_trim.py）。关闭 = 旧行为（每轮按当轮
    # 预算重算，客户端每轮重发完整历史时只有 system 段可复用）。
    context_compress_sticky_enabled: bool = True
    # tool 输出压缩（默认关）：只压 `role=tool` 且超过 max_chars 的纯文本，
    # 去 ANSI + 折叠连续重复行 + 保留命中错误关键字的行。确定性：同输入同
    # 输出，不破坏上游前缀缓存。max_chars ≤ 0 视为关闭（防御）。
    tool_output_compress_enabled: bool = False
    tool_output_compress_max_chars: int = 8000
    # 前缀缓存诊断：每个请求往日志写一行载荷指纹（消息数、system/tools 摘要、
    # 与同凭证同模型上一条请求的最长公共前缀序号、分叉处消息摘要）。只记摘要
    # 不记正文，用来定位命中率异常时前缀在哪条消息分叉。默认关（INFO 级噪音）。
    prefix_debug_enabled: bool = False
    # 跨渠道 fallback 链：请求模型在主渠道全部不可用时，按「兼容组」
    # 依次回退到组内其他模型（组内成员自行带上 @渠道 或依赖目录收窄）。
    # 格式 `组名=成员1,成员2;组名2=成员3`；留空 = 不启用（保持原行为）。
    model_fallback_groups: str = ""
    # 用户自定义模型别名（对外名 → 目标模型/渠道）：给客户端一个稳定对外名，
    # 上游改 id 时只改这里。格式 `对外名=模型@渠道;...`；留空 = 不启用。
    # 与真实对外 id 或自动别名撞车视为配置错误（不静默覆盖）。可热更。
    model_aliases: str = ""
    # 按请求特征分档选模型：`档位[:参数]=模型;…`（档位 = background / think /
    # long_context）。命中就把该请求解析到档位指定的廉价模型（标题 / 摘要这类
    # 小请求不再与主推理吃同一档额度），随后照常走原选号流程。未配置或未命中
    # = 与不分档完全一致。可热更（见 engine/model_tier.py）。
    model_tier_rules: str = ""
    # 按 (渠道, 模型) 的事前最小间隔（秒）：`渠道:模型=秒`，渠道可省 = 所有渠道，
    # 模型支持 glob；`;` 或 `,` 分隔。与渠道/凭证粒度的聊天节流正交——上游按
    # 模型限速时只拖慢命中的模型，不连累同号其它模型。留空 = 关闭（零开销）。
    # 可热更（见 engine/model_rate.py）。
    model_chat_min_intervals: str = ""
    # Prometheus 指标出口（GET /metrics）：默认开启。默认与 /healthz 同口径
    # **不鉴权**，指标已禁用高基数标签（不含凭证 ID / 用户名）。关闭后端点返回 404。
    # 对外部署建议同时设置 METRICS_TOKEN（见下），否则任何人都能读到渠道/模型
    # 清单与凭证池规模。可热更。
    metrics_enabled: bool = True
    # /metrics 的可选 Bearer 令牌：留空 = 保持公开；配置后抓取方必须带
    # `Authorization: Bearer <token>`（Prometheus `authorization.credentials`）。
    # **启动期项**，不进热更表：热更值会落 DB 并被 /api/settings 回显，
    # 令牌不该出现在管理台页面上。
    metrics_token: str = ""
    # OTLP/HTTP JSON 指标出口（默认空 = 关闭，零出站）：指向 OTel Collector
    # 的 base URL（导出 POST 到 `{endpoint}/v1/metrics`）。只接受 http/https，
    # 非回环主机强制 https（见 observability/otlp.py 的 SSRF 校验）。
    # **启动期项**：与 METRICS_TOKEN 同理，采集端令牌不进热更表。
    otlp_endpoint: str = ""
    # 导出周期（秒），默认 60；下限 15——比 15 秒更密只会让采集端收到重复的
    # 累计快照，不会让数据更准。
    otlp_export_seconds: int = 60
    # 可选请求头（`k:v;k2:v2`）：采集端的 Authorization / X-Api-Key 等。
    # 启动期项，不落库、不回显到管理台。
    otlp_headers: str = ""
    # 请求级结构化日志（logfmt，见 src/webapp/access_log.py）：默认开启。
    # 只记 /api、/v1、/authorize 这些业务请求，每行含 request_id / 路由模板 /
    # 状态码 / 耗时；**不写 query string、请求体、用户名**（脱敏口径见
    # PROPOSAL §6）。关闭后回到只有 uvicorn 的裸 access log。可热更。
    request_log_enabled: bool = True
    # 上游尝试响应头（X-Upstream-Attempts / X-Upstream-Degraded）：默认**关闭**。
    # 这两个头会泄露账号池规模（一次请求换过几个号）、成本与路由指纹——对
    # 任何拿到 API Key 的调用方都可见，而它本来只是本仓排障用的信息。关闭时
    # 中间件不仅不写，还会主动剥离同名响应头（防上游/中间盒回传伪造值）。
    # 只有自建、可信客户端的部署才建议打开。可热更。
    expose_upstream_headers: bool = False
    # 内容拒绝的发起者冻结阈值：同一 (发起者, 渠道) 的累计拒绝次数达到该值后，
    # 该发起者请求这个渠道在 preflight 就被 403 `provider_access_frozen`。
    # **默认 0 = 只记录不冻结**：一次内容拒绝可能是误判/客户端偶发，第一次就
    # 冻结会很吵，且冻结是人工才能解除。可热更。
    access_freeze_threshold: int = 0
    # 全局剥离响应里的思考内容（`EventKind.REASONING`）：默认关闭。开启后
    # **只过滤出站响应**、不改写请求体——上游仍照常思考（`reasoning_effort`
    # 原样透传），只是不再把思考交给客户端。刻意不做请求侧改写：实测 CB
    # `enable_thinking:false` 被上游忽略（仍产 reasoning 且计入 max_tokens），
    # 而缺 `reasoning_effort` 反而退化成「可见推演」（思考混进 delta.content）；
    # 其余渠道的请求侧接受性未核实，写请求体就是凭猜测改客户端意图。可热更。
    force_disable_thinking: bool = False
    # 出站 `reasoning_effort` 档位映射（默认空 = 原样透传）。格式
    # `渠道=from:to,from:to;*=from:to`，渠道取 KNOWN_PROVIDERS，`*` 为兜底。
    # 只改写客户端**显式**给的档位（渠道各自的 setdefault 补值不动）；
    # 目标 `none` = 删除该键（走渠道默认）。只给机制不给策略：内置默认矩阵
    # 未经上游核实，写了就是编造。可热更。
    reasoning_effort_map: str = ""
    # 出站隐私脱敏规则（默认空 = 关闭，逐字节不变）：逗号/空格分隔的
    # `url_credentials` / `email` / `cn_mobile` / `private_ip`。只改**出站副本**
    # 的 messages 正文与 tools 描述，`request.raw` 与 `tool_calls` 参数不动；
    # 占位符单向、不做还原。实现见 `engine/privacy.py`。可热更。
    privacy_rules: str = ""
    # 出站脱敏占位符往返（默认 False，需同时配置 privacy_rules）：开启后命中
    # 替换为 `{{KIND_xxxx}}`，响应的 content / reasoning / tool_calls.arguments
    # （含流式跨 chunk）按请求级映射表还原原值；映射表上限 8192 条，超限回落
    # 单向脱敏文案。实现见 `engine/privacy.py`。
    privacy_placeholder_roundtrip: bool = False
    # 精确响应缓存（`engine/response_cache.py`）：**默认关闭**。开启后同一
    # API Key + 同模型 + 同请求体（忽略 stream 开关）在首帧前直接返回上次的
    # 事件序列，不触达上游；命中记 `cache_hit` 且不落 token/成本（上游没被
    # 调用）。TTL 与容量都是运行态可热更项。关闭时行为与加缓存前逐字节一致。
    response_cache_enabled: bool = False
    response_cache_ttl_seconds: int = 3600
    response_cache_max_entries: int = 600
    # Anthropic 入站 `thinking.budget_tokens` → `reasoning_effort` 的映射
    # （默认空 = 完全不映射，`thinking` 照旧被忽略）。格式
    # `预算:档位,预算:档位,disabled:档位`：`disabled` 匹配 `thinking.type==
    # "disabled"`，其余按「阈值 ≤ budget_tokens 中最大的一档」取值，低于最小
    # 阈值则不映射。Anthropic 只规定 budget ≥1024、未给档位对应表，故阈值表
    # 必须由使用者显式给出，不内置默认。可热更。
    anthropic_thinking_efforts: str = ""

    @field_validator("public_base_url")
    @classmethod
    def _validate_public_base_url(cls, value: str) -> str:
        problem = public_base_url_problem(value)
        if problem is not None:
            raise ValueError(problem)
        return value

    @field_validator("oauth_callback_base")
    @classmethod
    def _validate_oauth_callback_base(cls, value: str) -> str:
        # 空串 = 不覆盖，合法。非空时形态要求与 PUBLIC_BASE_URL 同口径（必须
        # `http(s)://主机`）：同样会拼成回调地址，漏写 `://` 一样会静默失效，
        # 故复用 public_base_url_problem，只把报错里的变量名换成这一项。
        if not value.strip():
            return value
        problem = public_base_url_problem(value)
        if problem is not None:
            raise ValueError(
                problem.replace("PUBLIC_BASE_URL", "OAUTH_CALLBACK_BASE"))
        return value

    @field_validator("trae_assumed_cache_ratio")
    @classmethod
    def _validate_trae_assumed_cache_ratio(cls, value: float) -> float:
        # 比例是「输入 token 中命中缓存的部分」，只能在 [0,1]。越界多半是手滑
        # （把百分比 95 当成 0.95 写），启动期直接拒绝，避免离谱的成本估算。
        if not (0.0 <= value <= 1.0):
            raise ValueError(
                "TRAE_ASSUMED_CACHE_RATIO 必须在 [0,1] 之间"
                f"（当前 {value}）；0.95 表示 95% 的输入 token 命中缓存")
        return value

    @field_validator("otlp_export_seconds")
    @classmethod
    def _validate_otlp_export_seconds(cls, value: int) -> int:
        # 下限 15 秒：更密只是让采集端收到更多重复的累计快照。写错成 0/负数
        # 会让 TaskRunner 的循环变成忙等（每轮 sleep 0），必须在启动期挡下。
        if value < 15:
            raise ValueError("OTLP_EXPORT_SECONDS 不能小于 15（当前 "
                             f"{value}）；到期导出的是累计快照，更密不会更准")
        return value

    @field_validator("otlp_endpoint")
    @classmethod
    def _validate_otlp_endpoint(cls, value: str) -> str:
        # 启动期就拒掉非 http(s) / 明文 http 打公网：导出请求带 OTLP_HEADERS
        # 里的采集端令牌，配错等于把令牌明文发出去。校验实现在 otlp 模块，
        # 幂等且纯函数（不建连接），启动期调用不增加装配负担。
        problem = otlp_endpoint_problem(value)
        if problem is not None:
            raise ValueError(problem)
        return value

    @cached_property
    def admin_set(self) -> frozenset[str]:
        return frozenset(u.strip() for u in self.admin_usernames.split(",") if u.strip())

    @cached_property
    def allowed_endpoints(self) -> tuple[str, ...]:
        return tuple(e.strip() for e in self.codebuddy_allowed_endpoints.split(",") if e.strip())

    @cached_property
    def codebuddy_intl_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/")
                     for e in self.codebuddy_intl_allowed_endpoints.split(",")
                     if e.strip())

    @cached_property
    def zen_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/") for e in self.zen_allowed_endpoints.split(",")
                     if e.strip())

    @cached_property
    def opencode_go_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/")
                     for e in self.opencode_go_allowed_endpoints.split(",")
                     if e.strip())

    @cached_property
    def generic_enabled(self) -> bool:
        """是否启用通用上游渠道（端点为空的部署不注册这条渠道）。"""
        return bool(self.generic_api_endpoint.strip())

    @cached_property
    def kilo_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/") for e in self.kilo_allowed_endpoints.split(",")
                     if e.strip())

    @cached_property
    def generic_allowed(self) -> tuple[str, ...]:
        """通用上游白名单；空元组 = 放行任意 http(s)（见校验函数注释）。"""
        return tuple(e.strip().rstrip("/")
                     for e in self.generic_allowed_endpoints.split(",") if e.strip())

    @cached_property
    def generic_channel_endpoints(self) -> tuple[tuple[str, str, str], ...]:
        """额外通用上游实例 → `((名字, 端点, 协议), …)`；留空 = 只有内置 `generic`。

        **严格解析**（启动期配置，与 `PROVIDER_PROXIES` 同方针）：名字非法、
        端点缺失、重名一律 `ValueError`——静默丢掉一条实例会让该渠道的凭证
        全部落到「未知渠道」，管理台里只是显示成原始 id，排查成本远高于启动
        失败。名字须匹配 `[a-z][a-z0-9_-]*`：它会进 `@名字` 后缀与统计键，
        带空格或大写会让 `resolve()` 与报表口径对不上。

        条目可带可选协议后缀 `名字=端点#anthropic`（缺省 `openai`）：只给
        Anthropic 原生 `/v1/messages` 的官方套餐（MiniMax M Plan 等）靠它接进来。
        后缀非法直接 `ValueError`——静默当 OpenAI 发过去只会每次 404。
        """
        raw = self.generic_channels.strip()
        if not raw:
            return ()
        seen: dict[str, tuple[str, str]] = {}
        for segment in raw.split(";"):
            segment = segment.strip()
            if not segment:
                continue
            name, sep, target = segment.partition("=")
            name = name.strip().lower()
            if not sep or not name or not target.strip():
                raise ValueError(
                    f"GENERIC_CHANNELS 段格式非法（应为 名字=端点[#协议]）: {segment!r}")
            endpoint, protocol = split_protocol(target.strip())
            if not endpoint:
                raise ValueError(
                    f"GENERIC_CHANNELS 段格式非法（应为 名字=端点[#协议]）: {segment!r}")
            if not _GENERIC_CHANNEL_NAME.match(name):
                raise ValueError(
                    f"GENERIC_CHANNELS 渠道名 {name!r} 非法：须匹配 [a-z][a-z0-9_-]*"
                    f"（它会出现在 @名字 与统计里）")
            if name == "generic":
                raise ValueError(
                    "GENERIC_CHANNELS 不得重新定义内置渠道名 'generic'："
                    "内置那条请用 GENERIC_API_ENDPOINT")
            if name in seen:
                raise ValueError(f"GENERIC_CHANNELS 渠道名重复: {name!r}")
            seen[name] = (endpoint, protocol)
        return tuple((name, endpoint, protocol)
                     for name, (endpoint, protocol) in seen.items())

    @cached_property
    def raccoon_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/")
                     for e in self.raccoon_allowed_endpoints.split(",") if e.strip())

    @cached_property
    def lingxi_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/")
                     for e in self.lingxi_allowed_endpoints.split(",") if e.strip())

    @cached_property
    def copilot_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/")
                     for e in self.copilot_allowed_endpoints.split(",") if e.strip())

    @cached_property
    def qwen_code_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/")
                     for e in self.qwen_code_allowed_endpoints.split(",") if e.strip())

    @cached_property
    def minimax_code_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/")
                     for e in self.minimax_code_allowed_endpoints.split(",") if e.strip())

    @cached_property
    def minimax_code_model_table(self) -> tuple[tuple[str, str, int, int], ...]:
        """`MINIMAX_CODE_MODELS` → 覆盖模型表；空/非法段跳过（回落上游目录）。

        段格式 `id:名称:上下文:输出`。名称可省略（回落到 id），两个数字可省略
        （回落 0 = 未知上限）。解析宽松是刻意的：这张表只是展示与上限提示，
        解析失败不该让服务起不来；真正决定能不能用的是上游。
        """
        table: list[tuple[str, str, int, int]] = []
        for segment in self.minimax_code_models.split(","):
            segment = segment.strip()
            if not segment:
                continue
            parts = [part.strip() for part in segment.split(":")]
            model_id = parts[0] if parts else ""
            if not model_id:
                continue
            name = parts[1] if len(parts) > 1 and parts[1] else model_id
            context = _int_or_zero(parts[2]) if len(parts) > 2 else 0
            output = _int_or_zero(parts[3]) if len(parts) > 3 else 0
            table.append((model_id, name, context, output))
        return tuple(table)

    @cached_property
    def qoder_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/") for e in self.qoder_allowed_endpoints.split(",")
                     if e.strip())

    @cached_property
    def codearts_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/") for e in self.codearts_allowed_endpoints.split(",")
                     if e.strip())

    @cached_property
    def officeace_allowed(self) -> tuple[str, ...]:
        return tuple(e.strip().rstrip("/") for e in self.officeace_allowed_endpoints.split(",")
                     if e.strip())

    @cached_property
    def blocklist_patterns(self) -> tuple[str, ...]:
        return tuple(p.strip() for p in self.model_blocklist.split(",") if p.strip())

    @cached_property
    def cors_origins(self) -> tuple[str, ...]:
        """CORS 允许来源（去空白、去尾斜杠，保留 scheme/主机/端口的原样）。

        空串 / 全是空白项 = 空元组 = 不放开 CORS。
        """
        return tuple(
            dict.fromkeys(
                o.strip().rstrip("/")
                for o in self.cors_allow_origins.split(",")
                if o.strip()
            )
        )

    @cached_property
    def trae_identities(self) -> frozenset[int] | None:
        """TRAE 本账号身份集合；留空 = None（不做身份过滤，老行为）。"""
        return parse_identity_set(self.trae_account_identities)

    def is_admin(self, username: str) -> bool:
        return username in self.admin_set

    @property
    def db_path(self) -> str:
        import os

        return os.path.join(self.data_dir, "coding2api.sqlite3")


def load_settings(env: dict[str, str] | None = None) -> Settings:
    """构造 Settings；env 非空时优先取传入值（测试用）。"""
    if env is None:
        return Settings()  # type: ignore[call-arg]
    return Settings(_env_file=None, **env)  # type: ignore[call-arg]


def parse_identity_set(text: str) -> frozenset[int] | None:
    """身份白名单配置 → 集合；空串 / 全是非法项 = None（不做身份过滤）。

    非整数项静默丢弃而不是报错：这是运维手写的逗号串，一个笔误（`0, 1,2`、
    `0、1`）不该让整条渠道的模型列表拉取失败。全非法（等价于没配）按「不过滤」
    处理，与留空同口径——宁可多展示几个模型，也不要静默清空清单。
    """
    parsed = {int(chunk) for chunk in (part.strip() for part in text.split(","))
              if chunk.lstrip("+-").isdigit()}
    return frozenset(parsed) if parsed else None


def validate_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """上游地址必须落在白名单内，否则拒绝发出真实 Token（PROPOSAL §6）。"""
    return endpoint.strip() in settings.allowed_endpoints


def validate_codebuddy_intl_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """国际站端点白名单校验（防把国内站 Token 发往国际站或反之）。

    **白名单本身也校验**：PROPOSAL §2.7「`CODEBUDDY_INTL_ALLOWED_ENDPOINTS`
    默认只有国际站主机，填国内站启动时报错（跨站发送即凭证泄露）」。
    只校验「端点在白名单里」不够——把国内站主机**加进**国际站白名单后，
    端点校验会通过，Token 照样发往国内站（国际站账号的 Token 发到国内站
    网关 = 跨站泄露）。故白名单里出现国内站主机时一律拒绝。
    """
    allowed = settings.codebuddy_intl_allowed
    if any(_is_codebuddy_cn_host(entry) for entry in allowed):
        return False
    return endpoint.strip().rstrip("/") in allowed


def _int_or_zero(value: str) -> int:
    """`"512000"` → 512000；非数字/负数 → 0（= 未知上限）。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


def _is_codebuddy_cn_host(endpoint: str) -> bool:
    """该地址是不是国内站主机（`copilot.tencent.com`）。

    比主机名而非整串：配置里可能带路径或端口（`https://copilot.tencent.com:443/`），
    整串比较会漏判。国际站白名单里出现国内站主机 = 跨站发送，必须拒绝。
    """
    text = endpoint.strip()
    if text.startswith(("http://", "https://")):
        text = text.split("://", 1)[1]
    host = text.split("/", 1)[0].split(":", 1)[0].strip().lower()
    return host == _CODEBUDDY_CN.split("://", 1)[1].lower()


def validate_zen_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """Zen 端点白名单校验（防误配；Zen 不携带真实 Token，风险面小于 CB）。"""
    return endpoint.strip().rstrip("/") in settings.zen_allowed


def validate_kilo_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """Kilo 端点白名单校验（防误配；Kilo 不携带真实 Token，风险面小于 CB）。"""
    return endpoint.strip().rstrip("/") in settings.kilo_allowed


def validate_opencode_go_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """OpenCode Go 端点白名单校验（Go key 是真实订阅凭证，发错主机即泄露）。"""
    return endpoint.strip().rstrip("/") in settings.opencode_go_allowed


def validate_generic_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """通用上游端点校验：白名单为空时放行任意 **https**（或回环 http）。

    之所以允许「白名单为空 = 放行」：这个渠道的用途就是接任意 OpenAI 兼容
    端点（含内网自建），写死主机等于不让他用。但凭证是真实 API key：明文
    http 会让 key 在链路上裸奔，所以**非回环主机强制 https**；`http://` 只允许
    回环（`localhost` / `127.0.0.1` / `::1`），且命中白名单时仍受白名单约束。
    内网自建服务请配 https（自签证书可走反代）或只监听回环 + 隧道，不要用
    明文 http 打内网——同网段的任何人都能抓到 key。

    任何情况下都拒绝非 http(s)（`file://` / `gopher://` 之类会让 httpx 出网
    到非 HTTP 目标）。
    """
    text = endpoint.strip().rstrip("/")
    if not text.startswith(("http://", "https://")):
        return False
    allowed = settings.generic_allowed
    if allowed and text not in allowed:
        return False
    scheme, _, rest = text.partition("://")
    # 明文 http 仅限回环：非回环主机上的 key 会在链路上裸奔。
    return scheme != "http" or _is_loopback_endpoint_host(rest)


def _is_loopback_endpoint_host(rest: str) -> bool:
    """端点 URL 的主机部分是不是回环（`localhost` / `127.0.0.0/8` / `::1`）。

    `rest` 是去掉 scheme 后的整段（可能带端口、userinfo、路径）。
    用 `urlsplit` 而不是字符串切分：IPv6 字面量带方括号，切分会截错。
    解析失败或主机为空一律按非回环处理：非法输入不能被误判成内网。
    """
    try:
        hostname = urlsplit(f"//{rest}").hostname or ""
    except ValueError:
        return False
    return is_loopback_host(hostname)


def validate_raccoon_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """小浣熊端点白名单校验（防把用户的会话 JWT 发往未授权主机）。"""
    return endpoint.strip().rstrip("/") in settings.raccoon_allowed


def validate_lingxi_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """灵犀端点白名单校验（防把 WPS 登录态 cookie 发往未授权主机）。"""
    return endpoint.strip().rstrip("/") in settings.lingxi_allowed


def validate_copilot_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """Copilot 端点白名单校验（防把 GitHub token 发往未授权主机）。"""
    return endpoint.strip().rstrip("/") in settings.copilot_allowed


def validate_qwen_code_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """Qwen Code 端点白名单校验（防把 token 发往未授权主机）。"""
    return endpoint.strip().rstrip("/") in settings.qwen_code_allowed


def validate_minimax_code_endpoint_allowed(endpoint: str,
                                           settings: Settings) -> bool:
    """MiniMax Code 端点白名单校验（OAuth token 不能发往未授权主机）。"""
    return endpoint.strip().rstrip("/") in settings.minimax_code_allowed


def validate_qoder_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """Qoder 端点白名单校验（防把带 COSY 签名的请求发往未授权主机）。"""
    return endpoint.strip().rstrip("/") in settings.qoder_allowed


def validate_codearts_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """CodeArts 端点白名单校验（防把 AK/SK 签名请求发往未授权主机）。"""
    return endpoint.strip().rstrip("/") in settings.codearts_allowed


def validate_officeace_endpoint_allowed(endpoint: str, settings: Settings) -> bool:
    """officeAce 控制面端点白名单校验（防把 AK/SK 签名请求发往未授权主机）。"""
    return endpoint.strip().rstrip("/") in settings.officeace_allowed


def live(value: Any) -> Callable[[], Any]:
    """把「标量或零参 callable」统一成取当前值的零参 callable。

    热更消费方（调度器 / 节流器 / 后台任务 / 执行器）持有的都是这个封装：
    生产装配传零参 lambda 实时读运行时覆盖层，测试仍可传标量。两条路径
    共用同一套逻辑，不必为「可热更」把每个构造点都改成传 callable。
    """
    if callable(value):
        return value
    return lambda: value
