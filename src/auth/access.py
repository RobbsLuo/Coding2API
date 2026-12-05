"""API Key 出口访问控制：来源 IP 白名单与模型白名单。

放在 auth/ 而不是 api/：这里全是与框架无关的纯函数（输入输出都是字符串），
deps 只负责取「对端地址」和「转发头」两个原始值，策略本身不碰 Request。

两条刻意的保守设计：

- **默认不信 X-Forwarded-For**。该头由客户端可写，仅在显式开启 TRUST_PROXY
  时采信，且只取最后一个条目——它是紧邻本服务的那个代理实际看到的地址。
  多于一层反代时最后一个条目仍是「最近一跳」而非真实客户端，因此 TRUST_PROXY
  只适用于「本服务前面恰好一层受信反代」的部署。
- **写入口校验、读路径容错**。IP 白名单在写入时就解析成合法网络段；读取时
  再遇到解析不了的条目就丢弃，若整份白名单没有一条可解析，判定为**拒绝**
  （安全策略宁可拒绝，也不能因为一条脏数据变成敞开）。
"""

from __future__ import annotations

import ipaddress

from ..provider.naming import model_key_variants, name_matches

#: Anthropic 出口合成模型 id 的命名空间前缀（`anthropic/<渠道>/<模型>`）。
#: 与 `engine.model_resolver.ANTHROPIC_MODEL_PREFIX` 同一个串，但这里**不校验
#: 渠道是否存在**：部署自己的通用实例（`GENERIC_CHANNELS`）不在内置常量里，
#: 白名单判定只做纯字符串剥前缀（路由合法性由执行层负责）。
_ANTHROPIC_PREFIX = "anthropic/"

# glob 元字符：带这些字符的模式只按原样匹配（与 `provider.naming.name_matches`
# 同一口径）。这里显式列出，避免 import 私有常量。
_GLOB_CHARS = frozenset("*?[")

# 单条 Key 的白名单条目数上限：读取路径每次请求都要遍历，且这是给
# 「自己用的几个出口 IP」设计的，不是给网段清单用的。（单条长度由
# ipaddress 解析天然有界，无需再设字符总量上限。）
MAX_IP_ENTRIES = 32

# 单条 Key 的模型白名单条目数上限（同上：读路径每次请求都要遍历）。
MAX_MODEL_ENTRIES = 128
# 单条模型名长度上限（模型名很短，这里纯防脏数据）。
MAX_MODEL_NAME_LENGTH = 128


def split_entries(raw: str | None) -> list[str]:
    """逗号分隔文本 → 去空白后的非空条目列表。"""
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def normalize_allowed_ips(raw: str | None) -> str:
    """校验并规范化 IP/CIDR 白名单；非法条目抛 ValueError（消息可直接回给用户）。

    规范化后以逗号拼接存储：写成 `10.0.0.1` 会存成 `10.0.0.1/32`，
    这样读取路径不必再区分「单个地址」与「网段」两种写法。
    """
    entries = split_entries(raw)
    if len(entries) > MAX_IP_ENTRIES:
        raise ValueError(f"allowed_ips 最多 {MAX_IP_ENTRIES} 条")
    normalized: list[str] = []
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError as error:
            raise ValueError(f"allowed_ips 含非法 IP/CIDR: {entry!r}") from error
        text = str(network)
        if text not in normalized:
            normalized.append(text)
    return ",".join(normalized)


def _parse_networks(raw: str | None) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """读取路径的宽松解析：解析不了的条目直接丢弃（判定为不匹配）。"""
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for entry in split_entries(raw):
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    return networks


def ip_allowed(client_ip: str, allowed_ips: str | None) -> bool:
    """来源 IP 是否在白名单内；白名单为空 = 不限制（放行）。

    白名单**非空但一条都解析不出来**时判为拒绝（fail closed）：写入口已做
    校验，走到这里只可能是手工改库写坏了数据——安全策略宁可拒绝，也不能
    因为一条脏数据变成敞开。IPv4 与 IPv6 不能互相比对（`ip_address('::1') in
    network('10.0.0.0/8')` 返回 False 而非抛错），因此混合配置下要么命中同族
    网段，要么被拒。
    """
    raw_entries = split_entries(allowed_ips)
    if not raw_entries:
        return True
    networks = _parse_networks(allowed_ips)
    if not networks:
        return False
    address_text = (client_ip or "").strip()
    if not address_text:
        return False                    # 拿不到对端地址：不能默认放行
    try:
        address = ipaddress.ip_address(address_text)
    except ValueError:
        return False
    return any(address in network for network in networks)


def ip_blocked(client_ip: str, blocked_ips: str | None) -> bool:
    """来源 IP 是否命中黑名单；黑名单为空 = 不拦截。

    与 `ip_allowed`（Key 级白名单）是**两层独立策略**，不是同一层的正反写法：

    - 白名单解决「这把 Key 只允许从哪来」，按 Key 配，空 = 放行；
    - 黑名单解决「这批地址根本不许进」，全站一层，空 = 不拦。

    所以这里的空列表语义是「一条都不命中」（返回 False），与 `ip_allowed`
    的空列表语义（返回 True）正好相反——两者不可互换，也不该合并成一个函数。

    **fail open 是刻意的**：黑名单是「减少噪声」的运营工具，不是安全边界
    （真边界在反代 / 防火墙）。写入口已校验格式，读路径解析不出来就当没配，
    宁可放过也不能因为一条脏数据把全站挡在门外——那正是「防护措施变成
    事故」的经典形态。
    """
    raw_entries = split_entries(blocked_ips)
    if not raw_entries:
        return False
    address_text = (client_ip or "").strip()
    if not address_text:
        return False                    # 拿不到对端地址：不拦（与白名单相反）
    try:
        address = ipaddress.ip_address(address_text)
    except ValueError:
        return False
    return any(address in network for network in _parse_networks(blocked_ips))


def normalize_blocked_ips(raw: str | None) -> str:
    """校验并规范化全站 IP 黑名单；非法条目抛 ValueError（消息可直接回给用户）。

    与 `normalize_allowed_ips` 同一套解析与拼接规则（单个地址补 `/32`、
    去重、保持输入顺序），但**不做**「一条都解析不出就拒绝」的判定：黑名单
    的读路径 fail open，写入期多拦一次没有收益，反而让「清空黑名单」这种
    常见操作因为一个笔误被整体拒绝。
    """
    entries = split_entries(raw)
    if len(entries) > MAX_IP_ENTRIES:
        raise ValueError(f"blocked_ips 最多 {MAX_IP_ENTRIES} 条")
    normalized: list[str] = []
    for entry in entries:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError as error:
            raise ValueError(f"blocked_ips 含非法 IP/CIDR: {entry!r}") from error
        text = str(network)
        if text not in normalized:
            normalized.append(text)
    return ",".join(normalized)


def normalize_allowed_models(raw: str | None) -> str:
    """校验并规范化模型白名单；非法条目抛 ValueError（消息可直接回给用户）。

    条目是 fnmatch glob（`glm-*`、`kimi-k3`），逗号分隔存储。匹配时对模型名
    大小写不敏感（见 `model_allowed`），这里保留用户原始写法便于界面回显。
    """
    entries = split_entries(raw)
    if len(entries) > MAX_MODEL_ENTRIES:
        raise ValueError(f"allowed_models 最多 {MAX_MODEL_ENTRIES} 条")
    normalized: list[str] = []
    for entry in entries:
        if len(entry) > MAX_MODEL_NAME_LENGTH:
            raise ValueError(f"allowed_models 含过长的模型名: {entry!r}")
        if entry.lower() not in (item.lower() for item in normalized):
            normalized.append(entry)
    return ",".join(normalized)


def _synthetic_alias(name: str) -> str | None:
    """`anthropic/<渠道>/<模型>` → `<模型>@<渠道>`；不是合成 id 时返回 None。

    列表里发出去的 id 客户端会原样回填，而白名单里写的是模型名（`glm-*`），
    不剥前缀就「列表看得见、回传即 400」。剥法只认一种：去掉 `anthropic/`
    后前两段分别是渠道与模型（模型自身可带斜杠）；形状不全就返回 None，
    交给原有扁平名逻辑，不造新的放行路径。
    """
    if not name.startswith(_ANTHROPIC_PREFIX):
        return None
    provider, _, model = name[len(_ANTHROPIC_PREFIX):].partition("/")
    if not provider.strip() or not model.strip():
        return None
    return f"{model.strip()}@{provider.strip()}"


def model_allowed(model: str | None, allowed_models: str | None, *,
                  default_model: str = "") -> bool:
    """请求模型是否被该 Key 的模型白名单放行；白名单为空 = 不限制（放行）。

    `model` 为 `""`/`auto` 时用 `default_model` 判定：否则用户省略模型名就能
    绕过白名单（引擎会把它解析成默认模型）。`model@provider` 形式的 `@` 后缀
    不参与匹配（渠道由 provider_binding 管），但整体写法也允许被 glob 命中。
    `anthropic/<渠道>/<模型>` 合成 id 另外剥掉命名空间前缀再判一次：用户是从
    `GET /anthropic/v1/models` 拿到的串，白名单里写的是模型名，不剥就一律 400
    ——「列表能看见、回传即拒绝」。剥法与执行侧同一份（`strip_anthropic_prefix`）。
    """
    patterns = [item.lower() for item in split_entries(allowed_models)]
    if not patterns:
        return True
    name = (model or "").strip().lower()
    if not name or name == "auto":
        name = (default_model or "").strip().lower()
    if not name or name == "auto":
        # 白名单非空但无法确定具体模型名（请求省略且 DEFAULT_MODEL 也是
        # auto/空）：fail closed。否则省略模型名就能绕过白名单触达任意模型。
        return False
    # 合成 id 的别名（`<模型>@<渠道>`）：与请求名一起参与匹配，先按渠道钉死再
    # 退回扁平名——白名单写 `glm-*` 或 `glm-5.3@trae` 都应放行同一模型。
    alias = _synthetic_alias(name)
    names = (name,) if alias is None else (name, alias)
    base = names[-1].split("@", 1)[0]
    # glob 模式只对**真实请求名**匹配：若把 `model_key_variants` 的变体也喂给
    # glob，`deepseek-v4-*` 会命中 `deepseek-v4.1-flash` 的变体
    # `deepseek-v4-1-flash`，把不同型号一起放行（白名单越权）。
    glob_patterns = [p for p in patterns if _GLOB_CHARS & set(p)]
    exact_patterns = [p for p in patterns if not _GLOB_CHARS & set(p)]
    if any(name_matches(candidate, pattern)
           for candidate in (*names, base)
           for pattern in glob_patterns):
        return True
    # 精确模式才用分隔符变体：白名单里写 `kimi-k3.1-pro` 或 `hy4flash`，
    # 请求写 `kimi-k3-1-pro` / `hy4-flash` 也应放行（聚合层已并成一条）。
    candidates = set(model_key_variants(base))
    for alias in names:
        candidates |= model_key_variants(alias)
    return any(name_matches(candidate, pattern)
               for candidate in candidates
               for pattern in exact_patterns)


def model_matched(model: str | None, patterns_text: str | None, *,
                  default_model: str = "") -> bool:
    """请求模型是否**命中**给定 glob 列表；列表为空 = 不命中。

    与 `model_allowed` 的区别只在「空列表」的语义：那个是白名单（空 = 放行
    一切），这个是黑名单（空 = 一条都不命中）。匹配逻辑（`@` 后缀剥离、
    大小写不敏感、分隔符变体）与白名单共用，否则两套白名单/黑名单对同一个
    模型名会给出矛盾结论。
    """
    patterns = [item.lower() for item in split_entries(patterns_text)]
    if not patterns:
        return False
    name = (model or "").strip().lower()
    if not name or name == "auto":
        name = (default_model or "").strip().lower()
    if not name or name == "auto":
        # 无法确定具体模型名：黑名单 fail open（摘号需要具体模型），
        # 白名单那边 fail closed——方向不同，理由不同，不要合并。
        return False
    base = name.split("@", 1)[0]
    glob_patterns = [p for p in patterns if _GLOB_CHARS & set(p)]
    exact_patterns = [p for p in patterns if not _GLOB_CHARS & set(p)]
    if any(name_matches(candidate, pattern)
           for candidate in (name, base)
           for pattern in glob_patterns):
        return True
    candidates = model_key_variants(name) | model_key_variants(base)
    return any(name_matches(candidate, pattern)
               for candidate in candidates
               for pattern in exact_patterns)


def client_ip(peer: str | None, forwarded_for: str | None, *,
              trust_proxy: bool, trusted_proxies: str = "") -> str:
    """解析请求来源 IP。

    TRUST_PROXY 关闭（默认）时只看 TCP 对端地址——X-Forwarded-For 由客户端
    任意填写，信它就等于白名单形同虚设。开启后取 XFF 的**最后一个**条目：
    `$proxy_add_x_forwarded_for` 语义下那是紧邻的受信代理实际看到的地址，
    而第一个条目是客户端自己写的、不可信。

    `trusted_proxies`（IP/CIDR，逗号分隔）非空时，只有**对端命中白名单**才
    解析 XFF。它堵的是「反代旁还有一条直连路径」：那种部署下任何人都能自带
    `X-Forwarded-For: <白名单IP>` 冒充来源，把 Key 的 allowed_ips 变成摆设。
    """
    peer_text = (peer or "").strip()
    if trust_proxy and _peer_trusted(peer_text, trusted_proxies):
        entries = [item.strip() for item in (forwarded_for or "").split(",") if item.strip()]
        if entries:
            return entries[-1]
    return peer_text


def _peer_trusted(peer: str, trusted_proxies: str) -> bool:
    """对端是否在受信反代名单内；名单为空 = 不限制（旧行为）。"""
    raw_entries = split_entries(trusted_proxies)
    if not raw_entries:
        return True
    if not peer:
        return False
    networks = _parse_networks(trusted_proxies)
    if not networks:
        return False                    # 名单写坏：fail closed，不采信 XFF
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(address in network for network in networks)
