import { useEffect, useMemo, useRef, useState } from "react";
import { Plus, X } from "lucide-react";
import { api } from "../api/client";
import { useI18n, type MessageKey, tr } from "../i18n";
import { providerLabel } from "../api/providers";
import type { BuiltinProvider, Provider, TosRisk } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import {
  GENERIC_IMPORT_TEMPLATE,
  IMPORT_PROVIDERS,
  detectProvider,
  importProviderOptions,
  parseCredentialInput,
} from "../lib/credentialImport";
import { openInviteLink } from "../lib/inviteLinks";
import { safeHttpUrl } from "../lib/safeUrl";
import { errorText } from "../lib/errors";
import { copyText } from "../lib/clipboard";
import { Button, Field, Input, Notice, Select, Tabs, Textarea } from "../ui";

/**
 * 支持「登录渠道账号」按钮的渠道（有 poll / callback / paste 轨道的渠道）。
 *
 * 只有内置渠道有 OAuth 轨道：通用上游是标准 Bearer key，没有登录流程，
 * 故这里用 `BuiltinProvider` 而不是放开后的 `Provider`。
 */
const LOGIN_PROVIDERS: BuiltinProvider[] = [
  "codebuddy",
  "codebuddy_intl",
  "trae",
  "qoder",
  "codearts",
  "officeace",
  "copilot",
  "qwen_code",
  "minimax_code",
  "kiro",
];

/** 上次成功导入的渠道：重复加号时不用每次重新选。 */
const IMPORT_PROVIDER_KEY = "coding2api.importProvider";

function storedImportProvider(): Provider {
  try {
    const saved = localStorage.getItem(IMPORT_PROVIDER_KEY);
    if (saved && IMPORT_PROVIDERS.includes(saved as BuiltinProvider)) {
      return saved as BuiltinProvider;
    }
  } catch {
    // 隐私模式 / 存储被禁用：退回默认渠道即可，不影响导入
  }
  return "codebuddy";
}

/**
 * JSON 导入的默认模板：选定渠道时填进输入框。
 *
 * 只在「用户还没写、或内容仍是上一渠道的模板」时替换——切渠道不该把已经
 * 粘贴好的真实凭据冲掉（凭据不可恢复，误清一次就得重新取）。键与各渠道
 * `import_credential` 的必填字段一致（见后端各 provider 的 credential 模块）。
 */
const IMPORT_TEMPLATES: Partial<Record<Provider, string>> = {
  codebuddy: '{\n  "token": ""\n}',
  codebuddy_intl: '{\n  "token": ""\n}',
  trae: '{\n  "accessToken": "",\n  "uid": "",\n  "refreshToken": ""\n}',
  qoder: '{\n  "access_token": ""\n}',
  codearts:
    '{\n  "access_key_id": "",\n  "secret_access_key": "",\n  "security_token": ""\n}',
  officeace:
    '{\n  "model_app_key": "",\n  "model_app_secret": "",\n  "model_base_url": "https://modelgw-xxxx.officeace.cn-southwest-2.huaweicloud-agentarts.com"\n}',
  raccoon: '{\n  "access_token": ""\n}',
  lingxi: '{\n  "cookie": "wps_sid=…; uid=…"\n}',
  copilot: '{\n  "github_token": "gho_…"\n}',
  qwen_code: '{\n  "access_token": ""\n}',
  opencode_go: '{\n  "api_key": "sk-…"\n}',
  minimax_code: '{\n  "access_token": ""\n}',
  kiro: '{\n  "access_token": ""\n}',
};

type TabValue = "login" | "import";

/** 只允许 http(s) 授权地址：上游返回的 auth_url 若为 `javascript:` / `data:`
 * 等被赋给弹窗 location 会在弹窗（继承本页 origin）执行脚本。
 *
 * 不做主机白名单：auth_url 由各渠道上游下发（如 codebuddy 的登录域名随账号
 * 区域变化），写死域名会在渠道侧变更时直接打断登录，而这里的真实威胁是
 * `javascript:` 之类的脚本执行（已由 scheme 校验挡住）——能把用户导去钓鱼站
 * 的攻击者已经掌握了上游响应，收益有限。 */
function safeAuthUrl(raw: string | undefined): string | null {
  return safeHttpUrl(raw);
}

/** 登录成功提示：合并更新与新增必须区分，否则用户不知道池子里是否多了一条。 */
function loginSuccessNotice(
  t: (key: MessageKey) => string,
  merged: boolean | undefined,
  warning?: string,
): string {
  const base = t(
    merged ? "credentialDialog.loginMerged" : "credentialDialog.loginSaved",
  );
  // 上游网关拒绝该凭据（如 officeAce APIG.1009）时，登录动作本身成功但凭据
  // 用不了、重登也拿不回新的：必须显式告知，否则用户会以为「已修好」。
  return warning
    ? `${base}${t("credentialDialog.loginWarningPrefix")}${warning}`
    : base;
}

/**
 * 添加凭证对话框：登录渠道 / JSON 导入两分区 + 免费层一键补回。
 *
 * 取代原先常驻页面底部的「登录渠道账号」「导入凭证」两个面板——添加凭证
 * 是低频动作，不该常驻占屏。登录轮询 state 与 timer 全部收在这里：
 * 组件卸载时统一清掉（原先由页面负责）。
 *
 * TRAE（callback 轨道）授权完成靠凭证列表变化检测，对话框关闭轮询就停了，
 * 所以 TRAE 登录中时禁用关闭，等流程结束（成功/超时/取消）再放行。
 */
export function AddCredentialDialog({
  open,
  onClose,
  credentialCount,
  hasZen,
  hasKilo,
  lingxiCount = 0,
  onImported,
  onNotice,
  onError,
  tosRisks = {},
  genericProviders = [],
}: {
  open: boolean;
  onClose: () => void;
  /** 当前凭证数量：TRAE callback 轨道靠数量变化检测授权完成。 */
  credentialCount: number;
  hasZen: boolean;
  hasKilo: boolean;
  /** 已有灵犀凭证数：新增前提示 WPS 单浏览器会话会被新登录顶掉。 */
  lingxiCount?: number;
  /** 登录/导入成功后回调（关对话框；列表刷新由调用方统一做）。 */
  onImported: (message: string) => void;
  /** 渠道 → ToS 风险登记（来自 `GET /api/credentials`）：导入前提示灰区。 */
  tosRisks?: Record<string, TosRisk>;
  /**
   * 支持贴 Bearer key 的通用上游渠道（后端 `generic_providers` 下发）：
   * 内置 `generic` + `GENERIC_CHANNELS` 的额外实例。为空 = 本部署没配通用
   * 上游，导入下拉里只有内置渠道。
   */
  genericProviders?: string[];
  /** 登录过程消息透出到页面横幅。 */
  onNotice: (message: string) => void;
  onError: (message: string) => void;
}) {
  const { t } = useI18n();
  const [tab, setTab] = useState<TabValue>("login");
  const [busy, setBusy] = useState(false);
  // 进行中的登录：state 用于 cancel 精确取消那一次流程，timer 用于卸载时清轮询
  const [loginProviders, setLoginProviders] = useState<Provider[]>([]);
  // 设备码轨道（GitHub Copilot / Qwen Code）的 user_code：上游授权页不一定
  // 支持 ?user_code= 预填，必须把码显式摆给用户，否则只能对着输入框猜。
  const [loginCodes, setLoginCodes] = useState<Partial<Record<Provider, string>>>({});
  const [copiedCode, setCopiedCode] = useState<Provider | null>(null);
  const loginStatesRef = useRef<Partial<Record<Provider, string>>>({});
  const loginTimersRef = useRef<Partial<Record<Provider, number>>>({});
  // CodeArts paste 轨道：授权后把浏览器地址栏里打不开的 127.0.0.1 回调链接粘回来
  const [pasteProvider, setPasteProvider] = useState<Provider | null>(null);
  const [pasteUrl, setPasteUrl] = useState("");
  // 小浣熊：没有 OAuth 轨道，凭据是网页会话 JWT，直接在「登录渠道」页粘贴
  const [raccoonToken, setRaccoonToken] = useState("");
  // WPS 灵犀：没有 OAuth 轨道，凭据是 WPS 账号 cookie（wps_sid），直接粘贴
  const [lingxiCookie, setLingxiCookie] = useState("");
  // OpenCode Zen：留空 = 匿名免费层；填 Console API Key = 付费档（单槽覆盖）
  const [zenKey, setZenKey] = useState("");
  // JSON / Cookie / cURL 导入（原 ImportPanel 逻辑）
  const [importProvider, setImportProvider] = useState<Provider>(storedImportProvider);
  // 手选渠道优先于自动识别：用户改了输入就清掉，重新按内容识别
  const [manualProvider, setManualProvider] = useState<Provider | null>(null);
  const [nickname, setNickname] = useState("");
  const [raw, setRaw] = useState("");
  const [importError, setImportError] = useState<string | null>(null);
  const detected = useMemo(() => detectProvider(raw), [raw]);
  const effectiveProvider = manualProvider ?? detected ?? importProvider;
  // TRAE 轮询要比较「登录发起时 vs 现在」的凭证数量；ref 让 interval 里
  // 读到的始终是最新值而不触发重渲染。
  const credentialCountRef = useRef(credentialCount);
  credentialCountRef.current = credentialCount;

  // 页面卸载/对话框卸载时清掉所有登录轮询，防止跨页面的僵尸 interval
  useEffect(() => () => {
    Object.values(loginTimersRef.current).forEach((timer) => {
      if (timer !== undefined) window.clearInterval(timer);
    });
  }, []);

  // 关闭即抹掉明文输入：对话框靠 `open` 渲染而不是卸载，state 会跨「开关」存活，
  // 粘贴过 token/Cookie 却没提交的话，下次打开会原样回填。
  const resetSensitive = () => {
    setPasteUrl("");
    setRaccoonToken("");
    setLingxiCookie("");
    // Zen Console API Key 同样是明文（付费档凭据），关闭即抹掉
    setZenKey("");
    setRaw("");
    setNickname("");
    setImportError(null);
  };

  // TRAE 登录中不能关：授权完成的检测靠这里的凭证列表轮询，关了就停。
  const requestClose = () => {
    if (loginProviders.includes("trae")) return;
    resetSensitive();
    onClose();
  };
  // 父组件也可能直接置 open=false（导入成功后自动关闭），统一在关闭态清一次，
  // 不指望每个关闭入口都记得调 resetSensitive。
  useEffect(() => {
    if (!open) resetSensitive();
  }, [open]);
  // 对话框焦点管理：Esc/遮罩关闭都走 requestClose（TRAE 登录中会自我拦截）。
  const dialogRef = useDialogFocus<HTMLDivElement>(requestClose, open);

  if (!open) return null;

  // 导入下拉的全部候选：内置渠道 + 本部署的通用实例（后者随部署变化）
  const importOptions = importProviderOptions(genericProviders);

  /**
   * 导入模板：内置渠道查表；通用上游（含额外实例）共用 Bearer key 模板。
   * 返回空串 = 该渠道没有模板（保持用户已写内容）。
   */
  const templateFor = (provider: string): string =>
    IMPORT_TEMPLATES[provider as Provider]
      ?? (genericProviders.includes(provider) ? GENERIC_IMPORT_TEMPLATE : "");

  const stopPolling = (provider: Provider) => {
    window.clearInterval(loginTimersRef.current[provider]);
    delete loginTimersRef.current[provider];
    setLoginProviders((previous) => previous.filter((item) => item !== provider));
    setLoginCodes((previous) => {
      const next = { ...previous };
      delete next[provider];
      return next;
    });
    setCopiedCode((previous) => (previous === provider ? null : previous));
  };

  const startLogin = async (provider: Provider, forceLogin = false) => {
    onError("");
    onNotice("");
    // 先同步开一个占位窗口：window.open 若在 await 之后才调用，
    // 会脱离用户手势上下文而被浏览器弹窗拦截。
    const popup = window.open("", "_blank");
    if (popup) popup.opener = null;               // 切断对管理台 window 的引用
    // 渠道有专属邀请链接时先开邀请页，再走原登录流程（没链接 = 什么都不做，
    // 与改动前一致）。顺序放在占位窗之后：授权窗才是流程必需的那个，
    // 浏览器只放行一次弹窗时不能让它被邀请页挤掉。
    // 「换账号」是有账号的人要换号，不重复推邀请；用户主动取消弹窗也不影响登录。
    if (!forceLogin) openInviteLink(provider);
    try {
      const started = await api.upstreamStart(provider, forceLogin);
      loginStatesRef.current[provider] = started.state;
      if (started.user_code) {
        setLoginCodes((previous) => ({ ...previous, [provider]: started.user_code as string }));
      }
      if (!started.auth_url) {
        popup?.close();                        // 上游没给授权地址：关掉空白占位窗
      } else {
        const authUrl = safeAuthUrl(started.auth_url);
        if (!authUrl) {
          popup?.close();
          delete loginStatesRef.current[provider];
          onError(t("credentialDialog.invalidAuthUrl"));
          return;
        }
        if (popup && !popup.closed) popup.location.href = authUrl;
      }
      setLoginProviders((previous) => [...new Set([...previous, provider])]);

      if (started.flow === "callback") {
        // TRAE：浏览器完成授权后 302 回本服务的 /authorize，那里直接落库。
        // 前端无法轮询渠道，改为轮询凭证列表，出现新凭证即视为完成。
        // 回调地址一并透出：它由服务端 PUBLIC_BASE_URL 决定，指错主机时
        // 浏览器会静默跳不回来（用户只看到「授权完成但没反应」）。
        // 同时给出粘贴入口：远程 / NAS 部署里 TRAE 跳回调常直接「网络错误」，
        // 那条地址只在浏览器地址栏里，服务端永远收不到（issue #21）。
        setPasteProvider(provider);
        setPasteUrl("");
        onNotice(started.callback_url
          ? `${t("credentialDialog.pasteNoticePrefix")}`
            + `${t("credentialDialog.pasteNoticeUrlBefore")}${started.callback_url}`
            + `${t("credentialDialog.pasteNoticeUrlAfter")}`
          : t("credentialDialog.pasteNoticePrefix")
            + t("credentialDialog.pasteNoticeNoUrl"));
        const deadline = Date.now() + 5 * 60 * 1000;
        const baseline = credentialCountRef.current;
        const timer = window.setInterval(async () => {
          try {
            const after = (await api.credentials()).credentials.length;
            if (after > baseline || Date.now() > deadline) {
              stopPolling(provider);
              if (after > baseline) setPasteProvider(null);
              onNotice(after > baseline
                ? t("credentialDialog.loginSaved")
                : t("credentialDialog.authTimeout"));
            }
          } catch (caught) {
            // 会话过期 / 网络抖动时不能每 3 秒重复抛错，直接停下等用户重试
            stopPolling(provider);
            onError(errorText(caught, t("credentialDialog.authCheckFailed")));
          }
        }, 3000);
        loginTimersRef.current[provider] = timer;
        return;
      }

      if (started.flow === "paste") {
        // CodeArts：门户把 code 302 回 127.0.0.1 回调端口，服务端不监听，
        // 改为让用户把浏览器地址栏里的整条回调链接粘回来，服务端换 token。
        stopPolling(provider);
        setPasteProvider(provider);
        setPasteUrl("");
        onNotice(t("credentialDialog.codeartsPasteNotice"));
        return;
      }

      onNotice(t("credentialDialog.loginOpened"));
      const interval = (started.interval ?? 5) * 1000;
      const timer = window.setInterval(async () => {
        try {
          const result = await api.upstreamPoll(provider, started.state);
          if (result.status === "success") {
            stopPolling(provider);
            const message = loginSuccessNotice(t, result.merged, result.warning);
            onNotice(message);
            onImported(message);
          }
        } catch (caught) {
          stopPolling(provider);
          // 轮询失败多半是上游给的可行动原因（如「这个账号还没开通 OfficeAce」），
          // 兜底文案会把它抹掉，用户只会看到「失败」而不知道该去做什么。
          onError(errorText(caught, t("credentialDialog.pollFailed")));
        }
      }, interval);
      loginTimersRef.current[provider] = timer;
    } catch (caught) {
      // 启动失败：关掉占位窗口，并把授权地址给出来让用户手动打开
      popup?.close();
      onError(errorText(caught, t("credentialDialog.startFailed")));
    }
  };

  const cancelLogin = async (provider: Provider) => {
    onError("");
    // 用 startLogin 记下的 state 取消当前那次流程；并停掉对应的凭证列表轮询。
    const state = loginStatesRef.current[provider];
    const timer = loginTimersRef.current[provider];
    if (timer !== undefined) {
      window.clearInterval(timer);
      delete loginTimersRef.current[provider];
    }
    delete loginStatesRef.current[provider];
    if (pasteProvider === provider) {
      setPasteProvider(null);
      setPasteUrl("");
    }
    try {
      if (state) await api.upstreamCancel(provider, state).catch(() => undefined);
    } finally {
      setLoginProviders((previous) => previous.filter((item) => item !== provider));
      setLoginCodes((previous) => {
        const next = { ...previous };
        delete next[provider];
        return next;
      });
      onNotice(t("credentialDialog.loginCancelled"));
    }
  };

  const completeLogin = async () => {
    if (!pasteProvider) return;
    const state = loginStatesRef.current[pasteProvider];
    if (!state) {
      onError(t("credentialDialog.sessionExpired"));
      return;
    }
    setBusy(true);
    onError("");
    try {
      const result = await api.upstreamComplete(pasteProvider, state, pasteUrl.trim());
      delete loginStatesRef.current[pasteProvider];
      stopPolling(pasteProvider);
      setPasteProvider(null);
      setPasteUrl("");
      const message = loginSuccessNotice(t, result.merged, result.warning);
      onNotice(message);
      onImported(message);
    } catch (caught) {
      onError(errorText(caught, t("credentialDialog.loginFailedPaste")));
    } finally {
      setBusy(false);
    }
  };

  const submitImport = async (event: React.FormEvent) => {
    event.preventDefault();
    setImportError(null);
    const parsed = parseCredentialInput(raw, effectiveProvider, manualProvider === null);
    if (!parsed.ok) {
      setImportError(parsed.error);
      return;
    }
    setBusy(true);
    try {
      const created = await api.importCredential(
        parsed.provider, parsed.credential, nickname);
      setRaw("");
      setNickname("");
      setManualProvider(null);
      setImportProvider(parsed.provider);
      try {
        localStorage.setItem(IMPORT_PROVIDER_KEY, parsed.provider);
      } catch {
        // 存储不可用不影响导入本身
      }
      onImported(created?.tos && created.tos.level !== "green"
        ? `${t("credentialDialog.importedTos")}${created.tos.level} —— ${created.tos.reason}`
        : t("credentialDialog.imported"));
    } catch (caught) {
      onError(errorText(caught, t("credentialDialog.importFailed")));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm"
      onClick={requestClose}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={t("credentialDialog.open")}
        data-testid="add-credential-dialog"
        onClick={(event) => event.stopPropagation()}
        className="max-h-[90vh] w-full max-w-lg animate-in overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl fade-in-0 zoom-in-95"
      >
        <div className="mb-4 flex items-center justify-between">
          <h2 className="flex items-center gap-2 text-sm font-semibold">
            <Plus className="size-4 text-muted-foreground" />
            {t("credentialDialog.open")}
          </h2>
          <Button
            size="icon"
            variant="ghost"
            aria-label={t("credentialDialog.close")}
            data-testid="add-credential-close"
            disabled={loginProviders.includes("trae")}
            onClick={requestClose}
          >
            <X className="size-4" />
          </Button>
        </div>

        <Tabs
          value={tab}
          testId="add-credential-tab"
          onChange={(value) => setTab(value as TabValue)}
          options={[
            { value: "login", label: t("credentialDialog.tabLogin") },
            { value: "import", label: t("credentialDialog.tabImport") },
          ]}
        />

        {tab === "login" ? (
          <div className="mt-4 space-y-4" data-testid="add-credential-login">
            {/* 六个渠道是平级选项，不是六个主操作：用 2 列网格 + 描边按钮，
                只让「渠道图标 + 名称」承担识别；全用实底主色会变成一排同样的
                青绿按钮，谁也看不出该点哪个。 */}
            <div className="grid grid-cols-2 gap-2">
              {LOGIN_PROVIDERS.map((item) => {
                const pending = loginProviders.includes(item);
                return pending ? (
                  <div key={item} className="col-span-2 space-y-2 rounded-lg bg-muted/60 px-3 py-2">
                    <div className="flex items-center justify-between gap-2">
                      <span className="inline-flex items-center gap-2 text-xs text-muted-foreground">
                        <span className="size-1.5 animate-pulse rounded-full bg-primary" aria-hidden />
                        {providerLabel(item)} {t("credentialDialog.loggingIn")}
                      </span>
                      <Button
                        size="sm"
                        variant="ghost"
                        data-testid={`cancel-login-${item}`}
                        onClick={() => void cancelLogin(item)}
                      >
                        {t("credentialDialog.cancelLogin")}
                      </Button>
                    </div>
                    {/* 设备码：GitHub 授权页不认 ?user_code= 预填，必须把码摆出来 */}
                    {loginCodes[item] && (
                      <div className="space-y-1.5" data-testid={`login-code-${item}`}>
                        <div className="text-xs text-muted-foreground">
                          {t("credentialDialog.deviceCodeLabel")}
                        </div>
                        <div className="flex items-center gap-2">
                          <code
                            className="flex-1 rounded-md border border-input bg-background px-3 py-1.5 font-mono text-sm tracking-widest select-all"
                            data-testid={`login-code-value-${item}`}
                          >
                            {loginCodes[item]}
                          </code>
                          <Button
                            size="sm"
                            variant="default"
                            className="shrink-0"
                            data-testid={`copy-login-code-${item}`}
                            onClick={async () => {
                              const ok = await copyText(loginCodes[item] as string);
                              setCopiedCode(ok ? item : null);
                              onNotice(ok
                                ? t("credentialDialog.codeCopied")
                                : t("credentialDialog.codeCopyFailed"));
                            }}
                          >
                            {copiedCode === item
                              ? t("credentialDialog.codeCopied")
                              : t("credentialDialog.copyCode")}
                          </Button>
                        </div>
                        <div className="text-xs leading-relaxed text-muted-foreground">
                          {t("credentialDialog.deviceCodeHint")}
                        </div>
                      </div>
                    )}
                  </div>
                ) : (
                  <div key={item} className="flex items-center gap-1">
                    <Button
                      size="sm"
                      variant="default"
                      className="min-w-0 flex-1 justify-start"
                      data-testid={`start-login-${item}`}
                      disabled={busy}
                      onClick={() => void startLogin(item)}
                    >
                      {t("credentialDialog.login")} {providerLabel(item)}
                    </Button>
                    {item === "officeace" && (
                      // 华为云会话按浏览器走：不先登出，云端会直接放行现有账号，
                      // 用户点「新增」却始终只有同一条凭证。
                      <Button
                        size="sm"
                        variant="ghost"
                        className="shrink-0 px-2 text-xs"
                        data-testid="switch-login-officeace"
                        disabled={busy}
                        onClick={() => void startLogin(item, true)}
                      >
                        {t("credentialDialog.switchAccount")}
                      </Button>
                    )}
                  </div>
                );
              })}
            </div>
            <ul className="space-y-1 text-xs leading-relaxed text-muted-foreground">
              {/* 一句 key 用 `|` 分隔多条提示，避免为 5 行说明各开一个 key */}
              {t("credentialDialog.loginHint").split("|").map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
            {pasteProvider && (
              <div className="space-y-2" data-testid="paste-callback">
                <Field label={`${providerLabel(pasteProvider)} ${t("credentialDialog.callbackLabel")}`} htmlFor="paste-callback-input-el">
                  <Input
                    id="paste-callback-input-el"
                    data-testid="paste-callback-input"
                    value={pasteUrl}
                    onChange={(event) => setPasteUrl(event.target.value)}
                    placeholder={pasteProvider === "trae"
                      ? "/authorize?refreshToken=…&userInfo=…&loginTraceID=…"
                      : "http://127.0.0.1:12800/oauth/callback?code=…&state=…"}
                  />
                </Field>
                <div className="flex items-center gap-2">
                  <Button
                    size="sm"
                    variant="primary"
                    data-testid="paste-callback-submit"
                    disabled={busy || pasteUrl.trim().length === 0}
                    onClick={() => void completeLogin()}
                  >
                    {t("credentialDialog.finishLogin")}
                  </Button>
                  <Button
                    size="sm"
                    variant="danger"
                    data-testid="paste-callback-cancel"
                    onClick={() => void cancelLogin(pasteProvider)}
                  >
                    {t("credentialDialog.cancel")}
                  </Button>
                </div>
              </div>
            )}
            <div className="border-t border-border pt-3">
              <div className="mb-2 text-xs text-muted-foreground">
                {t("credentialDialog.xhxHintBefore")}
                <code>xhx_token</code>
                {t("credentialDialog.xhxHintAfter")}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <div className="w-64">
                  <Input
                    data-testid="raccoon-token"
                    value={raccoonToken}
                    placeholder={t("credentialDialog.xhxPlaceholder")}
                    onChange={(event) => setRaccoonToken(event.target.value)}
                  />
                </div>
                <Button
                  size="sm"
                  variant="primary"
                  data-testid="add-raccoon"
                  disabled={busy || raccoonToken.trim().length === 0}
                  onClick={async () => {
                    setBusy(true);
                    try {
                      await api.importCredential(
                        "raccoon",
                        { access_token: raccoonToken.trim() },
                        tr("小浣熊"),
                      );
                      setRaccoonToken("");
                      onImported(t("credentialDialog.addedXhx"));
                    } catch (caught) {
                      onError(errorText(caught, t("credentialDialog.addFailed")));
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  {t("credentialDialog.addXhx")}
                </Button>
              </div>
            </div>
            <div className="border-t border-border pt-3">
              <div className="mb-2 text-xs text-muted-foreground">
                {t("credentialDialog.lingxiHintBefore")}
                <code>wps_sid</code>
                {t("credentialDialog.lingxiHintAfter")}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <div className="w-64">
                  <Input
                    data-testid="lingxi-cookie"
                    value={lingxiCookie}
                    placeholder={t("credentialDialog.lingxiPlaceholder")}
                    onChange={(event) => setLingxiCookie(event.target.value)}
                  />
                </div>
                <Button
                  size="sm"
                  variant="primary"
                  data-testid="add-lingxi"
                  disabled={busy || lingxiCookie.trim().length === 0}
                  onClick={async () => {
                    setBusy(true);
                    try {
                      await api.importCredential(
                        "lingxi",
                        { cookie: lingxiCookie.trim() },
                        tr("灵犀"),
                      );
                      setLingxiCookie("");
                      onImported(t("credentialDialog.addedLingxi"));
                    } catch (caught) {
                      onError(errorText(caught, t("credentialDialog.addFailed")));
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  {t("credentialDialog.addLingxi")}
                </Button>
              </div>
            </div>
            <div className="border-t border-border pt-3">
              <div className="mb-2 text-xs text-muted-foreground">
                {t("credentialDialog.freeTierHintBefore")}
                <code>/inference/openai/v1</code>
                {t("credentialDialog.freeTierHintAfter")}
              </div>
              <div className="mb-2">
                <Field label={t("credentialDialog.zenKeyLabel")}>
                  <Input
                    data-testid="zen-api-key"
                    type="password"
                    autoComplete="off"
                    placeholder="sk-…"
                    value={zenKey}
                    onChange={(event) => setZenKey(event.target.value)}
                  />
                </Field>
              </div>
              <div className="flex flex-wrap gap-2">
                <Button
                  size="sm"
                  variant="default"
                  data-testid="add-zen"
                  disabled={busy || (hasZen && zenKey.trim().length === 0)}
                  onClick={async () => {
                    const key = zenKey.trim();
                    setBusy(true);
                    try {
                      await api.importCredential(
                        "zen",
                        key ? { api_key: key } : {},
                        "OpenCode Zen",
                      );
                      setZenKey("");
                      onImported(
                        key
                          ? t("credentialDialog.updatedZen")
                          : t("credentialDialog.addedZenFree"),
                      );
                    } catch (caught) {
                      onError(errorText(caught, t("credentialDialog.addFailed")));
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  {hasZen
                    ? zenKey.trim()
                      ? t("credentialDialog.updateZen")
                      : t("credentialDialog.zenAdded")
                    : t("credentialDialog.addZen")}
                </Button>
                <Button
                  size="sm"
                  variant="default"
                  data-testid="add-kilo"
                  disabled={busy || hasKilo}
                  onClick={async () => {
                    setBusy(true);
                    try {
                      await api.importCredential("kilo", {}, "Kilo");
                      onImported(t("credentialDialog.addedKilo"));
                    } catch (caught) {
                      onError(errorText(caught, t("credentialDialog.addFailed")));
                    } finally {
                      setBusy(false);
                    }
                  }}
                >
                  {hasKilo ? t("credentialDialog.kiloAdded") : t("credentialDialog.addKilo")}
                </Button>
              </div>
            </div>
          </div>
        ) : (
          <form onSubmit={submitImport} className="mt-4 space-y-3" data-testid="add-credential-import">
            <div className="flex flex-wrap gap-3">
              <div className="w-40">
                <Field label={t("credentialDialog.provider")} htmlFor="import-provider-select">
                  <Select
                    id="import-provider-select"
                    value={effectiveProvider}
                    data-testid="import-provider"
                    onChange={(event) => {
                      const next = event.target.value as Provider;
                      setManualProvider(next);
                      setImportProvider(next);
                      // 空内容或仍是上一渠道模板 → 换成新渠道模板；手写内容保留
                      const template = templateFor(next);
                      const previousTemplate = templateFor(importProvider);
                      setRaw((current) =>
                        current.trim() === "" || current === previousTemplate
                          ? template
                          : current,
                      );
                    }}
                  >
                    {importOptions.map((item) => (
                      <option key={item} value={item}>
                        {providerLabel(item)}
                      </option>
                    ))}
                  </Select>
                </Field>
              </div>
              <div className="w-48">
                <Field label={t("credentialDialog.nickname")} htmlFor="import-nickname-input">
                  <Input
                    id="import-nickname-input"
                    value={nickname}
                    data-testid="import-nickname"
                    onChange={(event) => setNickname(event.target.value)}
                  />
                </Field>
              </div>
            </div>
            {effectiveProvider === "lingxi" && lingxiCount > 0 && (
              <div data-testid="import-lingxi-warning">
                <Notice tone="warn">
                  {t("credentialDialog.lingxiWarning")}
                </Notice>
              </div>
            )}
            {(() => {
              const risk = tosRisks[effectiveProvider];
              if (!risk) return null;
              return (
                <div data-testid="import-tos-risk">
                  <Notice tone={risk.level === "green" ? "ok" : "warn"}>
                    {t("credentialDialog.tosRating")}
                    {risk.level} —— {risk.reason}
                    {risk.basis !== tr("运营判断")
                      ? `${t("credentialDialog.tosBasis")}${risk.basis}${t("credentialDialog.tosBasisSuffix")}`
                      : ""}
                  </Notice>
                </div>
              );
            })()}
            <Field
              label={t("credentialDialog.payload")}
              htmlFor="import-payload"
              hint={t("credentialDialog.payloadHint")}
            >
              <Textarea
                rows={5}
                id="import-payload"
                value={raw}
                data-testid="import-payload"
                className="font-mono text-xs"
                placeholder={t("credentialDialog.payloadPlaceholder")}
                onChange={(event) => {
                  setRaw(event.target.value);
                  // 改了输入就重新信任内容识别，不再压着手选的渠道
                  setManualProvider(null);
                }}
              />
            </Field>
            {detected && (
              <p
                className="text-xs text-muted-foreground"
                data-testid="import-detected"
              >
                {t("credentialDialog.detected")} {providerLabel(detected)}
                {manualProvider !== null && manualProvider !== detected
                  ? t("credentialDialog.detectedManual")
                  : ""}
              </p>
            )}
            {importError && (
              <div data-testid="import-error">
                <Notice tone="danger">{importError}</Notice>
              </div>
            )}
            <Button type="submit" variant="primary" disabled={busy} data-testid="import-submit">
              {t("credentialDialog.submitImport")}
            </Button>
          </form>
        )}
      </div>
    </div>
  );
}
