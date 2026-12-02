import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { BatchToastContent, GrowthToastContent } from "../toasts";
import { I18nProvider } from "@/i18n";
import type { Lang } from "@/i18n";
import type { BatchResult, GrowthRunResult } from "@/api/types";

const batch: BatchResult = {
  action: "probe",
  total: 7,
  succeeded: 0,
  failed: 7,
  results: [
    { id: "cred_1", ok: false, error: "credential not found" },
    { id: "cred_2", ok: false, error: "action_failed" },
    { id: "cred_3", ok: false, error: "credential does not support probe" },
    { id: "cred_4", ok: false, error: "boom" },
    { id: "cred_5", ok: false, error: "boom" },
    { id: "cred_6", ok: false, error: "boom" },
    { id: "cred_7", ok: false, error: "boom" },
  ],
};

const growth: GrowthRunResult = {
  ok: false,
  report: "",
  credit: null,
  energy: null,
  streak_days: null,
  session_dead: true,
  steps: [
    { name: "领旅行礼物", status: "done", detail: "", credit: null },
    { name: "Buddy 旅行中", status: "idle", detail: "", credit: null },
    { name: "开盲盒", status: "skipped", detail: "", credit: null },
    { name: "连登兑换", status: "failed", detail: "", credit: null },
  ],
};

function renderBatch(lang: Lang) {
  render(
    <I18nProvider initial={lang}>
      <BatchToastContent result={batch} names={new Map()} done={lang === "en" ? "Probe done" : "探测完成"} />
    </I18nProvider>,
  );
}

function renderGrowth(lang: Lang) {
  render(
    <I18nProvider initial={lang}>
      <GrowthToastContent result={growth} />
    </I18nProvider>,
  );
}

describe("凭证页浮层文案", () => {
  it("英文下批量结果句、失败原因与「另有 N 条」走字符串表", () => {
    renderBatch("en");
    expect(screen.getByText(/Probe done/)).toHaveTextContent(": 0 / 7, failed 7");
    const items = screen.getAllByTestId("batch-failure").map((item) => item.textContent);
    expect(items[0]).toContain("Credential not found (it may have been deleted)");
    expect(items[1]).toContain("Action failed; see the server logs");
    expect(items[2]).toContain("This provider does not support this action");
    // 后端未识别的 error 原样展示，不翻译
    expect(items[3]).toContain("boom");
    expect(screen.getByText("2 more failed")).toBeInTheDocument();
  });

  it("中文下保持原有文案", () => {
    renderBatch("zh");
    expect(screen.getByText(/探测完成/)).toHaveTextContent("：成功 0 / 7，失败 7");
    expect(screen.getAllByTestId("batch-failure")[0]).toHaveTextContent("凭证不存在（可能已删除）");
    expect(screen.getByText("另有 2 条失败")).toBeInTheDocument();
  });

  it("英文下成长中心浮层的标题、步骤状态与登录失效提示走字符串表", () => {
    renderGrowth("en");
    expect(screen.getByText(/Growth center/)).toHaveTextContent(
      "Growth center: The session is no longer valid; sign in to this channel again",
    );
    const steps = screen.getAllByTestId("growth-step").map((item) => item.textContent);
    expect(steps[0]).toContain("Claimed");
    expect(steps[1]).toContain("Not run");
    expect(steps[2]).toContain("Disabled");
    expect(steps[3]).toContain("Failed");
    // 步骤名与 report 来自后端，原样展示
    expect(steps[0]).toContain("领旅行礼物");
    expect(screen.getByText(/Sign in to this channel again before claiming/)).toBeInTheDocument();
  });

  it("中文下成长中心浮层保持原有文案", () => {
    renderGrowth("zh");
    expect(screen.getByText(/成长中心/)).toHaveTextContent(
      "成长中心：登录态已失效，需重新登录该渠道",
    );
    expect(screen.getAllByTestId("growth-step")[0]).toHaveTextContent("已领取");
    expect(screen.getByText(/重新登录该渠道后才能领取/)).toBeInTheDocument();
  });
});
