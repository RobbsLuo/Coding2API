/**
 * 分组表「口径说明」的数据源必须与后端实际读的表一致。
 *
 * 回归：凭证分组已改读 `usage_hourly_dim`（全维度小时汇总，永久保留），
 * 说明文案却还写「取自逐请求明细（仅保留 45 天）」，用户会把「永久可查」
 * 读成「45 天后消失」，运维排障时误判数据缺失。
 */
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { userEvent } from "@/test-utils";
import { GroupStatsPanel } from "../GroupStatsPanel";
import {
  GROUP_DIMENSIONS,
  type GroupDimension,
  type GroupRow,
  type StatsSortState,
} from "../constants";

const GROUP_SORT: StatsSortState = {
  sort: "requests",
  order: "desc",
  toggle: () => {},
};

function dimension(value: string): GroupDimension {
  const found = GROUP_DIMENSIONS.find((item) => item.value === value);
  if (!found) throw new Error(`未知分组维度: ${value}`);
  return found;
}

function renderPanel(value: string, rows: GroupRow[] = []) {
  const group = dimension(value);
  // 分组面板会读 `/api/stats/meta`（保留期文案），必须带 QueryClientProvider
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <GroupStatsPanel
        groupDimension={group.value}
        groupDimensions={GROUP_DIMENSIONS}
        onGroupDimensionChange={() => {}}
        percentile="p95"
        onPercentileChange={() => {}}
        groupSort={GROUP_SORT}
        group={group}
        groupRows={rows}
        onDrill={() => {}}
      />
    </QueryClientProvider>,
  );
}

/** 展开折叠的脚注并返回正文第一段（数据源那段）。 */
async function expandDataSourceParagraph(): Promise<HTMLElement> {
  await userEvent.click(screen.getByText("口径说明（数据源 · 延迟 · 速度）"));
  const paragraphs = screen.getByTestId("group-footnote").querySelectorAll("p");
  expect(paragraphs.length).toBeGreaterThan(0);
  return paragraphs[0] as HTMLElement;
}

describe("分组表口径说明与数据源一致", () => {
  it("凭证分组：说明小时汇总永久保留，不再提明细保留期天数", async () => {
    renderPanel("credential");
    const source = await expandDataSourceParagraph();
    expect(source).toHaveTextContent("凭证分组取自全维度小时汇总（永久保留，整点桶粒度）");
    expect(source).toHaveTextContent("无凭证的预热失败等请求不计入");
    expect(source).not.toHaveTextContent("逐请求明细");
    expect(source.textContent).not.toContain("45 天");
    expect(source.textContent).not.toMatch(/\d+ 天/);
  });

  it("渠道分组：仍写小时汇总永久保留", async () => {
    renderPanel("provider");
    const source = await expandDataSourceParagraph();
    expect(source).toHaveTextContent("各维度数据源为小时汇总（永久保留）");
    expect(source).not.toHaveTextContent("凭证分组");
  });
});
