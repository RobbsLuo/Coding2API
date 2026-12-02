import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { BatchActionBar } from "../filters";
import { BATCH_BUTTONS } from "../helpers";
import { I18nProvider } from "@/i18n";
import type { Lang } from "@/i18n";

function renderBar(lang: Lang) {
  render(
    <I18nProvider initial={lang}>
      <BatchActionBar selectedCount={2} busy={false} onRun={vi.fn()} onClear={vi.fn()} />
    </I18nProvider>,
  );
}

describe("批量操作条文案", () => {
  it("英文下按钮、取消选择与已选量词全部走字符串表", () => {
    renderBar("en");
    for (const button of BATCH_BUTTONS) {
      expect(screen.getByTestId(`batch-${button.key}`)).not.toBeEmptyDOMElement();
    }
    expect(screen.getByTestId("batch-probe")).toHaveTextContent("Probe quota");
    expect(screen.getByTestId("batch-clear")).toHaveTextContent("Clear selection");
    expect(screen.getByTestId("batch-selected-count")).toHaveTextContent("Selected 2");
  });

  it("中文下保持原有文案与量词", () => {
    renderBar("zh");
    expect(screen.getByTestId("batch-probe")).toHaveTextContent("探测额度");
    expect(screen.getByTestId("batch-clear")).toHaveTextContent("取消选择");
    expect(screen.getByTestId("batch-selected-count")).toHaveTextContent("已选 2 个");
  });
});
