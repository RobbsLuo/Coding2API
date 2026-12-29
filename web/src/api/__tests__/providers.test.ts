import { describe, expect, it } from "vitest";
import {
  CHECKIN_PROVIDERS,
  FALLBACK_CHART_COLOR,
  PROVIDER_ABBR,
  PROVIDER_CHART_COLOR,
  PROVIDER_LABEL,
  PROVIDER_ORDER,
  providerAbbr,
  providerChartColor,
  providerLabel,
  providerRank,
} from "../providers";

describe("渠道展示元数据", () => {
  it("已知渠道返回中文名与缩写", () => {
    expect(providerLabel("codebuddy")).toBe("CodeBuddy");
    expect(providerLabel("codebuddy_intl")).toBe("CodeBuddy 国际");
expect(providerLabel("kiro")).toBe("Kiro");
    expect(providerAbbr("codebuddy_intl")).toBe("CBi");
    expect(providerLabel("trae")).toBe("TRAE");
    expect(providerLabel("zen")).toBe("OpenCode Zen");
    expect(providerAbbr("zen")).toBe("OC");
    expect(providerLabel("kilo")).toBe("Kilo");
    expect(providerAbbr("kilo")).toBe("KL");
  });

  it("未知渠道回落为原始 id，颜色用兜底色", () => {
    expect(providerLabel("future")).toBe("future");
    // 缩写取前两字符大写：它要挤在「缩写 x倍率」里，完整 id 会撑爆下拉
    expect(providerAbbr("future")).toBe("FU");
    expect(providerChartColor("future")).toBe(FALLBACK_CHART_COLOR);
  });

  it("动态通用渠道（GENERIC_CHANNELS）不需要进表也能展示", () => {
    // 名字随部署变化，前端不可能穷举：展示名回落原始 id（渠道名本身可读），
    // 缩写取前两字符，颜色用兜底色，排序排在内置渠道之后。
    expect(providerLabel("groq")).toBe("groq");
    expect(providerAbbr("groq")).toBe("GR");
    expect(providerChartColor("groq")).toBe(FALLBACK_CHART_COLOR);
    expect(providerRank("groq")).toBe(PROVIDER_ORDER.length);
    // 空名字不崩（后端已挡，这里只是不让渲染层抛错）
    expect(providerAbbr("")).toBe("");
  });

  it("CHECKIN_PROVIDERS 含 CodeBuddy 国际站（上游 5.12.5 已开放签到）", () => {
    // COD-269：国际站三项签到能力已恢复，前端名单必须同步；
    // Zen / Kilo 仍无签到接口。
    expect(CHECKIN_PROVIDERS.has("codebuddy_intl")).toBe(true);
    expect(CHECKIN_PROVIDERS.has("codebuddy")).toBe(true);
    expect(CHECKIN_PROVIDERS.has("zen")).toBe(false);
    expect(CHECKIN_PROVIDERS.has("kilo")).toBe(false);
  });

  it("每个已知渠道都有标签、缩写与专属配色（三者对齐）", () => {
    const providers = Object.keys(PROVIDER_LABEL);
    expect(providers.sort()).toEqual([
      "codearts", "codebuddy", "codebuddy_intl", "copilot", "kilo", "kiro",
      "lingxi", "minimax_code", "officeace", "opencode_go", "qoder", "qwen_code",
      "raccoon", "trae", "zen",
    ]);
    for (const provider of providers) {
      expect(PROVIDER_ABBR[provider as keyof typeof PROVIDER_ABBR]).toBeTruthy();
      expect(
        PROVIDER_CHART_COLOR[provider as keyof typeof PROVIDER_CHART_COLOR],
      ).toMatch(/^var\(--chart-\d+\)$/);
    }
  });

  it("展示顺序 CB → CB 国际 → TR → 其余，未知渠道排在已知渠道之后", () => {
    expect(PROVIDER_ORDER.slice(0, 3)).toEqual(["codebuddy", "codebuddy_intl", "trae"]);
    // PROVIDER_ORDER 覆盖全部已知渠道，与 PROVIDER_LABEL 对齐
    expect([...PROVIDER_ORDER].sort()).toEqual(Object.keys(PROVIDER_LABEL).sort());
    expect(providerRank("codebuddy")).toBe(0);
    expect(providerRank("codebuddy_intl")).toBe(1);
    expect(providerRank("trae")).toBe(2);
    expect(providerRank("zen")).toBeGreaterThan(providerRank("trae"));
    expect(providerRank("kilo")).toBeGreaterThan(providerRank("trae"));
    expect(providerRank("future")).toBe(PROVIDER_ORDER.length);
  });
});

describe("providerBindingOptions（API Key 渠道绑定）", () => {
  it("没有后端下发时不崩，兜底为内置渠道", async () => {
    const { providerBindingOptions } = await import("../../pages/apikeys/meta");
    const options = providerBindingOptions();
    expect(options[0]).toEqual({ value: "", label: "自动（不限定渠道）" });
    expect(options.map((o) => o.value)).toEqual(["", ...PROVIDER_ORDER]);
  });

  it("动态通用渠道追加在内置渠道之后，展示名回落原始 id", async () => {
    const { providerBindingOptions } = await import("../../pages/apikeys/meta");
    const options = providerBindingOptions(["groq", "codebuddy"]);
    // codebuddy 是内置渠道，不该重复出现
    expect(options.filter((o) => o.value === "codebuddy")).toHaveLength(1);
    expect(options.at(-1)).toEqual({ value: "groq", label: "groq" });
    expect(options.length).toBe(PROVIDER_ORDER.length + 2);
  });

  it("列表里已有的绑定值即使不在内置表里也能显示渠道名", async () => {
    const { providerBindingLabel } = await import("../../pages/apikeys/meta");
    expect(providerBindingLabel("groq", ["groq"])).toBe("groq");
    expect(providerBindingLabel("groq")).toBe("groq");
    expect(providerBindingLabel(null)).toBe("自动");
  });

  it("多渠道绑定：按展示名用逗号连接，空串仍为「自动」", async () => {
    const { providerBindingLabel } = await import("../../pages/apikeys/meta");
    expect(providerBindingLabel("trae,codebuddy")).toBe("TRAE, CodeBuddy");
    expect(providerBindingLabel("groq,trae", ["groq"])).toBe("groq, TRAE");
    expect(providerBindingLabel("")).toBe("自动");
  });

  it("bindingSelection：空串 → []，逗号拆分去空白", async () => {
    const { bindingSelection } = await import("../../pages/apikeys/meta");
    expect(bindingSelection("")).toEqual([]);
    expect(bindingSelection(null)).toEqual([]);
    expect(bindingSelection(" trae , codebuddy ")).toEqual(["trae", "codebuddy"]);
  });

  it("bindingSelection：trim + 小写归一（与后端 _parse_binding 口径一致）", async () => {
    const { bindingSelection } = await import("../../pages/apikeys/meta");
    // 纯大写
    expect(bindingSelection("GROQ")).toEqual(["groq"]);
    // 混合大小写
    expect(bindingSelection("TrAe,CoDeBuDdY")).toEqual(["trae", "codebuddy"]);
    // 前后空白 + 大写
    expect(bindingSelection("  GROQ ,  TRAE ")).toEqual(["groq", "trae"]);
  });

  it("providerBindingChoices：去掉空的「自动」项，只留真实渠道", async () => {
    const { providerBindingChoices } = await import("../../pages/apikeys/meta");
    const choices = providerBindingChoices(["groq"]);
    expect(choices.some((o) => o.value === "")).toBe(false);
    expect(choices.at(-1)).toEqual({ value: "groq", label: "groq" });
    expect(choices).toHaveLength(PROVIDER_ORDER.length + 1);
  });
});
