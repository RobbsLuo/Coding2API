import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import CodeBuddyColor from "@lobehub/icons/es/CodeBuddy/components/Color";
import GithubCopilotMono from "@lobehub/icons/es/GithubCopilot/components/Mono";
import HuaweiCloudColor from "@lobehub/icons/es/HuaweiCloud/components/Color";
import KiloCodeMono from "@lobehub/icons/es/KiloCode/components/Mono";
import OpenCodeMono from "@lobehub/icons/es/OpenCode/components/Mono";
import QoderColor from "@lobehub/icons/es/Qoder/components/Color";
import QwenColor from "@lobehub/icons/es/Qwen/components/Color";
import SenseNovaMono from "@lobehub/icons/es/SenseNova/components/Mono";
import TraeColor from "@lobehub/icons/es/Trae/components/Color";
import type { ComponentType } from "react";
import { ProviderIcon } from "../ProviderIcon";

type BrandComp = ComponentType<{ size?: number | string; className?: string }>;

/** React useId 生成的渐变 id 每次渲染都不同，比对结构时抹平 */
const normalizeIds = (html: string) => html.replace(/_r_[0-9a-z]+_/g, "_r_ID_");

/** 渠道 → 期望渲染的图标组件（与 ProviderIcon 的 BRAND 表逐条对应，灵犀单独测） */
const EXPECTED: Record<string, BrandComp> = {
  codebuddy: CodeBuddyColor,
  codebuddy_intl: CodeBuddyColor,
  trae: TraeColor,
  zen: OpenCodeMono,
  kilo: KiloCodeMono,
  qoder: QoderColor,
  codearts: HuaweiCloudColor,
  officeace: HuaweiCloudColor,
  raccoon: SenseNovaMono,
  copilot: GithubCopilotMono,
  qwen_code: QwenColor,
};

describe("ProviderIcon", () => {
  it.each(Object.entries(EXPECTED))("渠道 %s 渲染其品牌图标", (provider, Icon) => {
    const { container } = render(<ProviderIcon provider={provider} />);
    const expected = render(<Icon size={14} />);
    expect(container.innerHTML).not.toBe("");
    expect(normalizeIds(container.innerHTML)).toBe(normalizeIds(expected.container.innerHTML));
  });

  it("灵犀用本地打包的官方 logo（CSP 只放行 self）", () => {
    const { container } = render(<ProviderIcon provider="lingxi" size={16} />);
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img?.getAttribute("src")).toContain("lingxi");
    expect(img?.getAttribute("width")).toBe("16");
    expect(img?.getAttribute("height")).toBe("16");
    // 图标是装饰性的：渠道名由相邻文本给出，图片不重复播报
    expect(img?.getAttribute("alt")).toBe("");
    expect(img?.getAttribute("aria-hidden")).toBe("true");
  });

  it("lobehub 渠道仍渲染 SVG", () => {
    const { container } = render(<ProviderIcon provider="trae" />);
    expect(container.querySelector("svg")).not.toBeNull();
    expect(container.querySelector("img")).toBeNull();
  });

  it("未知渠道不渲染", () => {
    const { container } = render(<ProviderIcon provider="unknown" />);
    expect(container).toBeEmptyDOMElement();
  });
});