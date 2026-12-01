import { safeHttpUrl } from "./safeUrl";

/**
 * 渠道 → 邀请（拉新）链接。
 *
 * 「添加凭证」的渠道按钮点下去时，若该渠道有可用邀请链接，先在**新标签页**
 * 打开它，再继续原有的登录流程——用户常是先没有账号才来添加凭证，把邀请
 * 链接藏在文档里等于没有。
 *
 * 清单口径见 COD-28「渠道→链接→可用性结论」：只登记**实测可用**（能注册 /
 * 发奖、未过期）且**本人专属**的链接。取不到或失效的渠道不登记——留空即
 * 保持原流程，宁可少跳也不要跳到失效页。链接含个人邀请码，故不放仓库、
 * 改由部署方注入（见 README「邀请链接」）：
 *
 *   VITE_INVITE_CODEBUDDY=https://www.codebuddy.ai/invite/XXXX
 *
 * 未注入的渠道返回 `null`，调用方按原流程继续（不弹窗、不空跳）。
 */
const INVITE_ENV_KEYS = {
  codebuddy: "VITE_INVITE_CODEBUDDY",
  codebuddy_intl: "VITE_INVITE_CODEBUDDY_INTL",
  trae: "VITE_INVITE_TRAE",
  qoder: "VITE_INVITE_QODER",
  codearts: "VITE_INVITE_CODEARTS",
  officeace: "VITE_INVITE_OFFICEACE",
  zen: "VITE_INVITE_ZEN",
  kilo: "VITE_INVITE_KILO",
  raccoon: "VITE_INVITE_RACCOON",
  lingxi: "VITE_INVITE_LINGXI",
} as const;

/** 登记过邀请链接的渠道。其余渠道（通用上游实例）永远走原流程。 */
export type InviteProvider = keyof typeof INVITE_ENV_KEYS;

/**
 * 取该渠道的邀请链接；没有可用链接返回 `null`。
 *
 * 值可能来自构建期环境变量，仍按外部数据处理：非 http(s)（如 `javascript:`）
 * 一律当没有，绝不把它交给 `window.open`。
 */
export function inviteUrlFor(
  provider: string,
  source: Record<string, string | undefined> = import.meta.env as unknown as Record<string, string | undefined>,
): string | null {
  const key = INVITE_ENV_KEYS[provider as InviteProvider];
  if (!key) return null;
  return safeHttpUrl(source[key]);
}

/**
 * 新标签页打开邀请链接。
 *
 * `noopener` 由第三个参数给出：新标签页拿到本管理台的 `window.opener` 就能
 * 反向改写当前页（会话、表单都在这页）。浏览器不支持时 `window.open` 返回
 * `null`（被拦截、或 jsdom 里没 stub）——那就不跳，也不报错，登录流程照旧。
 */
export function openInviteLink(
  provider: string,
  source?: Record<string, string | undefined>,
): string | null {
  const url = inviteUrlFor(provider, source);
  if (!url) return null;
  window.open(url, "_blank", "noopener,noreferrer");
  return url;
}
