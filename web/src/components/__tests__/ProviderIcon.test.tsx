import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import { ProviderIcon } from "../ProviderIcon";

/**
 * 断言渲染出的 SVG 确实是目标品牌。@lobehub/icons 每个图标都渲染
 * `<title>品牌名</title>`，用 title 文本分辨品牌；库里若无 title 则回退到
 * viewBox + 首条 path 的 d 前缀。映射指错品牌时这里必然失败。
 */
export function expectBrand(
  container: HTMLElement,
  brand: { title: string; viewBox: string; pathPrefix: string },
) {
  const svg = container.querySelector("svg");
  expect(svg).not.toBeNull();
  const title = svg?.querySelector("title");
  if (title) {
    expect(title.textContent).toBe(brand.title);
    return;
  }
  expect(svg?.getAttribute("viewBox")).toBe(brand.viewBox);
  expect(svg?.querySelector("path")?.getAttribute("d")?.startsWith(brand.pathPrefix)).toBe(true);
}

describe("ProviderIcon", () => {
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

  it("GitHub Copilot 用库内 Mono 图标（无 Color 变体）", () => {
    const { container } = render(<ProviderIcon provider="copilot" />);
    expect(container.querySelector("img")).toBeNull();
    expectBrand(container, {
      title: "GithubCopilot",
      viewBox: "0 0 24 24",
      pathPrefix: "M19.245 5.364",
    });
    // 无 Color 变体：colored=false 时是同一个 Mono 图标
    const mono = render(<ProviderIcon provider="copilot" colored={false} />);
    expectBrand(mono.container, {
      title: "GithubCopilot",
      viewBox: "0 0 24 24",
      pathPrefix: "M19.245 5.364",
    });
  });

  it("Qwen Code 用库内 Qwen 品牌图标", () => {
    const { container } = render(<ProviderIcon provider="qwen_code" />);
    expect(container.querySelector("img")).toBeNull();
    expectBrand(container, {
      title: "Qwen",
      viewBox: "0 0 24 24",
      pathPrefix: "M19.713 2.825",
    });
    const mono = render(<ProviderIcon provider="qwen_code" colored={false} />);
    expectBrand(mono.container, {
      title: "Qwen",
      viewBox: "0 0 24 24",
      pathPrefix: "M19.713 2.825",
    });
  });

  it("expectBrand 在无 <title> 时回退到 viewBox + 首条 path 前缀", () => {
    const host = document.createElement("div");
    host.innerHTML = '<svg viewBox="0 0 24 24"><path d="M19.713 2.825h-5.907z" /></svg>';
    expectBrand(host, { title: "Qwen", viewBox: "0 0 24 24", pathPrefix: "M19.713 2.825" });
  });

  it("未知渠道不渲染", () => {
    const { container } = render(<ProviderIcon provider="unknown" />);
    expect(container).toBeEmptyDOMElement();
  });
});
