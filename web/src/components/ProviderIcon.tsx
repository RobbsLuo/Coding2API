import CodeBuddyColor from "@lobehub/icons/es/CodeBuddy/components/Color";
import GithubCopilotMono from "@lobehub/icons/es/GithubCopilot/components/Mono";
import HuaweiCloudColor from "@lobehub/icons/es/HuaweiCloud/components/Color";
import KiloCodeMono from "@lobehub/icons/es/KiloCode/components/Mono";
import OpenCodeMono from "@lobehub/icons/es/OpenCode/components/Mono";
import QoderColor from "@lobehub/icons/es/Qoder/components/Color";
import SenseNovaMono from "@lobehub/icons/es/SenseNova/components/Mono";
import QwenColor from "@lobehub/icons/es/Qwen/components/Color";
import MinimaxColor from "@lobehub/icons/es/Minimax/components/Color";
import KiroColor from "@lobehub/icons/es/Kiro/components/Color";
import TraeColor from "@lobehub/icons/es/Trae/components/Color";
import type { ComponentType } from "react";
import lingxiLogo from "../assets/lingxi.png";

type BrandComp = ComponentType<{ size?: number | string; className?: string }>;

/**
 * 灵犀（WPS 灵犀）没有 @lobehub 图标，用官方 CDN 的 logo 本地打包：
 * CSP 的 `img-src` 只放行 `'self' data:`，不能直连 CDN。
 */
function LingxiLogo({ size = 14, className }: { size?: number | string; className?: string }) {
  return <img src={lingxiLogo} alt="" aria-hidden width={size} height={size} className={className} />;
}

/**
 * 渠道品牌 logo：优先品牌彩色版（Color），库内没有 Color 变体的渠道退回 Mono，
 * 两者都没有的用本地打包的官方 logo（如灵犀）。一个渠道一张表，未知渠道不渲染。
 */
const BRAND: Record<string, BrandComp> = {
  codebuddy: CodeBuddyColor,
  // 国际版与国内站同一品牌、同一 logo，用渠道名区分而非图标
  codebuddy_intl: CodeBuddyColor,
  trae: TraeColor,
  // Zen 无独立彩色版：OpenCode 品牌 Mono 充当
  zen: OpenCodeMono,
  // Go 与 Zen 同厂同品牌（不同套餐），沿用同一 logo
  opencode_go: OpenCodeMono,
  // Kilo 同理，@lobehub/icons 只提供 Mono（无 Color 变体）
  kilo: KiloCodeMono,
  qoder: QoderColor,
  // CodeArts 无独立图标，用母公司 HuaweiCloud 品牌图标
  codearts: HuaweiCloudColor,
  // officeAce 同为华为云产品（AgentArts 办公智能体），沿用母公司图标
  officeace: HuaweiCloudColor,
  // 小浣熊（商汤）：用母公司 SenseNova 图标（库内只有 Mono 变体）
  raccoon: SenseNovaMono,
  // WPS 灵犀：库内无品牌图标，用官方 logo（彩色 PNG，无 Mono 变体）
  lingxi: LingxiLogo,
  // GitHub Copilot：@lobehub/icons 只提供 Mono（无 Color）
  copilot: GithubCopilotMono,
  // Qwen Code：用母公司 Qwen 品牌图标
  qwen_code: QwenColor,
  minimax_code: MinimaxColor,
  // Kiro（AWS CodeWhisperer 血统）：@lobehub/icons 提供 Color 与 Mono
  kiro: KiroColor,
};

/**
 * 渠道品牌 logo：品牌彩色版为主，库内无彩色版时退回 Mono；未知渠道不渲染。
 * 图标来自 @lobehub/icons，库里没有的渠道用本地打包的官方 logo（如灵犀）。
 * 深路径 import 绕开 Avatar 变体（其依赖 @lobehub/ui 的 emoji-mart JSON 在
 * vitest/node 下无法加载）。
 */
export function ProviderIcon({
  provider,
  size = 14,
  className,
}: {
  provider: string;
  size?: number;
  className?: string;
}) {
  const Icon = BRAND[provider];
  if (!Icon) return null;
  return <Icon size={size} className={className} />;
}
