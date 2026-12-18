import { afterEach, describe, expect, it } from "vitest";
import { setTrLang } from "@/i18n";
import {
  ALERT_RULE_LABEL,
  CREDIT_SOURCE_LABEL,
  METRIC_AXIS_UNIT,
  STATE_LABEL,
  TASK_REPORT_LABEL,
  UPSTREAM_LEVEL_LABEL,
  USAGE_ERROR_LABEL,
  alertRuleLabel,
  creditSourceLabel,
  credentialStateLabel,
  metricAxisUnit,
  taskReportLabel,
  upstreamLevelLabel,
  usageErrorLabel,
} from "../display";
import { TIMELINE_EVENT_LABEL, timelineEventLabel } from "../credentialTimeline";
import type { CredentialState } from "../display";
import type { UpstreamLevel } from "../types";

/**
 * 展示用常量表的英文护栏（COD-44 返工）。
 *
 * 表值必须是**中文源串（msgid）**，翻译留到渲染时由 `xxxLabel()` 过 `tr`：
 * 模块级 `tr(...)` 会把加载瞬间的语言冻进常量，切英文后表里仍是中文
 * （「尝试 3 · 失败 1」就是这么漏出来的）。这里对每张表逐个取值断言
 * 英文下无中日韩字符、中文下与表值完全一致。
 */
const CJK = /[\u4e00-\u9fff]/;

afterEach(() => setTrLang("zh"));

describe("展示表在英文下不留中文", () => {
  it("STATE_LABEL → credentialStateLabel", () => {
    const states = Object.keys(STATE_LABEL) as CredentialState[];
    setTrLang("en");
    const en = states.map((state) => credentialStateLabel(state));
    expect(en.filter((label) => CJK.test(label))).toEqual([]);
    setTrLang("zh");
    expect(states.map((state) => credentialStateLabel(state)))
      .toEqual(states.map((state) => STATE_LABEL[state]));
  });

  it("TASK_REPORT_LABEL → taskReportLabel（含拼接后的整行）", () => {
    const keys = Object.keys(TASK_REPORT_LABEL);
    const report = Object.fromEntries(keys.map((key) => [key, 3]));
    setTrLang("en");
    expect(CJK.test(taskReportLabel(report))).toBe(false);
    expect(taskReportLabel({ unknown_field: 1 })).toBe("unknown_field 1");
    // 表里的每个 key 都出现在整行里（不是被 key 兜底吞掉）
    expect(taskReportLabel(report)).not.toContain("succeeded 3");
    setTrLang("zh");
    expect(taskReportLabel({ attempted: 3, failed: 1 })).toBe("尝试 3 · 失败 1");
    // COD-297：manual 是 skipped 的细分维度，卡片上不能裸出英文 key
    expect(taskReportLabel({ skipped: 1, manual: 1 })).toBe("跳过 1 · 需手动领取 1");
  });

  it("CREDIT_SOURCE_LABEL → creditSourceLabel", () => {
    const sources = Object.keys(CREDIT_SOURCE_LABEL);
    setTrLang("en");
    expect(sources.map(creditSourceLabel).filter((label) => CJK.test(label))).toEqual([]);
    expect(creditSourceLabel("nope")).toBe("nope");
    setTrLang("zh");
    expect(sources.map(creditSourceLabel)).toEqual(sources.map((s) => CREDIT_SOURCE_LABEL[s]));
  });

  it("METRIC_AXIS_UNIT → metricAxisUnit（无单位指标返回 undefined）", () => {
    const metrics = Object.keys(METRIC_AXIS_UNIT);
    setTrLang("en");
    expect(metrics.map(metricAxisUnit).filter((unit) => CJK.test(String(unit)))).toEqual([]);
    expect(metricAxisUnit("latency")).toBeUndefined();
    expect(metricAxisUnit("ttfb")).toBeUndefined();
    setTrLang("zh");
    expect(metrics.map(metricAxisUnit)).toEqual(metrics.map((m) => METRIC_AXIS_UNIT[m]));
  });

  it("USAGE_ERROR_LABEL → usageErrorLabel（未知类型兜底也不回中文）", () => {
    const types = Object.keys(USAGE_ERROR_LABEL);
    setTrLang("en");
    expect(types.map(usageErrorLabel).filter((label) => CJK.test(label))).toEqual([]);
    expect(CJK.test(usageErrorLabel(null))).toBe(false);
    expect(CJK.test(usageErrorLabel("brand_new"))).toBe(false);
    setTrLang("zh");
    expect(types.map(usageErrorLabel)).toEqual(types.map((t) => USAGE_ERROR_LABEL[t as keyof typeof USAGE_ERROR_LABEL]));
  });

  it("UPSTREAM_LEVEL_LABEL → upstreamLevelLabel（未知档位兜底）", () => {
    const levels = Object.keys(UPSTREAM_LEVEL_LABEL) as UpstreamLevel[];
    setTrLang("en");
    expect(levels.map(upstreamLevelLabel).filter((label) => CJK.test(label))).toEqual([]);
    expect(CJK.test(upstreamLevelLabel("brand_new"))).toBe(false);
    setTrLang("zh");
    expect(levels.map(upstreamLevelLabel)).toEqual(levels.map((l) => UPSTREAM_LEVEL_LABEL[l]));
  });

  it("TIMELINE_EVENT_LABEL → timelineEventLabel（未知事件原样透出）", () => {
    const events = Object.keys(TIMELINE_EVENT_LABEL);
    setTrLang("en");
    expect(events.map(timelineEventLabel).filter((label) => CJK.test(label))).toEqual([]);
    expect(timelineEventLabel("brand_new")).toBe("brand_new");
    setTrLang("zh");
    expect(events.map(timelineEventLabel)).toEqual(events.map((e) => TIMELINE_EVENT_LABEL[e]));
  });

  it("ALERT_RULE_LABEL → alertRuleLabel", () => {
    const rules = Object.keys(ALERT_RULE_LABEL);
    setTrLang("en");
    expect(rules.map(alertRuleLabel).filter((label) => CJK.test(label))).toEqual([]);
    setTrLang("zh");
    expect(rules.map(alertRuleLabel)).toEqual(rules.map((r) => ALERT_RULE_LABEL[r]));
  });
});
