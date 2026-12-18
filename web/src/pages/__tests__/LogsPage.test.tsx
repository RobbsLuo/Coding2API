import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LogsPage, attributionOptionsFrom, filterLines, formatLogTime } from "../LogsPage";
import { MockEventSource, mockFetch, jsonResponse, renderPage, settle, userEvent } from "@/test-utils";
import type { LogLine } from "@/api/logs";

function line(overrides: Partial<LogLine> = {}): LogLine {
  return {
    seq: 1,
    ts: 1_700_000_000.5,
    level: "INFO",
    logger: "src.api.chat",
    message: "请求完成",
    ...overrides,
  };
}

const SNAPSHOT = {
  capacity: 500,
  limit: 500,
  lines: [
    // 归因两列（v46）：页面用它生成渠道 / 凭证筛选项
    line({ seq: 1, message: "启动预热完成", provider: "trae", credential_id: "cred_a" }),
    line({ seq: 2, level: "WARNING", logger: "src.provider.trae", message: "上游 500",
           provider: "qoder", credential_id: "cred_b" }),
  ],
};

describe("LogsPage 纯函数", () => {
  it("按级别与关键字过滤（消息或 logger 命中）", () => {
    const lines = [
      line({ seq: 1, level: "INFO", message: "普通行", logger: "src.a" }),
      line({ seq: 2, level: "ERROR", message: "炸了", logger: "src.b" }),
    ];
    expect(filterLines(lines, new Set(["INFO"]), "").map((item) => item.seq)).toEqual([1]);
    expect(filterLines(lines, new Set(["INFO", "ERROR"]), "炸").map((item) => item.seq))
      .toEqual([2]);
    // 关键字也匹配 logger 名；大小写不敏感、两端空白忽略
    expect(filterLines(lines, new Set(["INFO", "ERROR"]), "  SRC.A ").map((item) => item.seq))
      .toEqual([1]);
  });

  it("按 request_id 过滤整条请求链路（支持页面上的 # 前缀）", () => {
    const lines = [
      line({ seq: 1, message: "换号 cred_a", request_id: "ab12cd34ef" }),
      line({ seq: 2, message: "换号 cred_b", request_id: "ab12cd34ef" }),
      line({ seq: 3, message: "另一条请求", request_id: "ff00ff00ff" }),
      line({ seq: 4, message: "后台任务（无请求上下文）" }),
    ];
    expect(filterLines(lines, new Set(["INFO"]), "ab12cd34").map((item) => item.seq))
      .toEqual([1, 2]);
    expect(filterLines(lines, new Set(["INFO"]), "#AB12CD34").map((item) => item.seq))
      .toEqual([1, 2]);
  });

  it("选项取样：渠道去重排序，凭证用渠道可读名 + id", () => {
    const options = attributionOptionsFrom([
      line({ seq: 1, provider: "qoder", credential_id: "cred_a" }),
      line({ seq: 2, provider: "qoder", credential_id: "cred_a" }),
      line({ seq: 3, provider: "trae", credential_id: "cred_b" }),
      line({ seq: 4 }), // 无归因列的行不产生选项
    ]);
    expect(options.providers).toEqual(["qoder", "trae"]);
    expect(options.credentials.map((item) => item.id)).toEqual(["cred_a", "cred_b"]);
    expect(options.credentials[0].label).toContain("#cred_a");
    expect(options.credentials[0].label).not.toBe("cred_a");
  });

  it("时间戳格式化到毫秒，非法值给破折号", () => {
    expect(formatLogTime(0)).toMatch(/^\d{2}:\d{2}:\d{2}\.\d{3}$/);
    expect(formatLogTime(Number.NaN)).toBe("—");
  });
});

describe("LogsPage", () => {
  beforeEach(() => {
    MockEventSource.reset();
  });

  it("首次加载拉快照并建 SSE，实时行追加", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    expect(screen.getByTestId("logs-list")).toHaveTextContent("启动预热完成");
    expect(screen.getAllByTestId("log-row")).toHaveLength(2);
    // 首屏快照即最新在上：seq 2 在 seq 1 之前
    const initial = screen.getAllByTestId("log-row");
    expect(initial[0]).toHaveTextContent("上游 500");
    expect(initial[1]).toHaveTextContent("启动预热完成");

    const source = MockEventSource.last();
    expect(source.url).toContain("/api/logs/stream");
    source.emit(line({ seq: 3, message: "新的一条" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(3);
    });
    // 最新在上：新行出现在第一行
    const rows = screen.getAllByTestId("log-row");
    expect(rows[0]).toHaveTextContent("新的一条");
    expect(rows[1]).toHaveTextContent("上游 500");
    expect(rows[2]).toHaveTextContent("启动预热完成");
  });

  it("新行到达后出现在顶部（最新在上）", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const source = MockEventSource.last();
    source.emit(line({ seq: 7, message: "刚刚发生" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")[0]).toHaveTextContent("刚刚发生");
    });
    expect(screen.getAllByTestId("log-row")).toHaveLength(3);
  });

  it("跟随最新：在顶部时新行到达吸附顶部（scrollTop 归零）", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const list = screen.getByTestId("logs-list");
    Object.defineProperty(list, "scrollTop", { value: 0, writable: true });
    MockEventSource.last().emit(line({ seq: 3, message: "新行" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")[0]).toHaveTextContent("新行");
    });
    expect(list.scrollTop).toBe(0);
    expect(screen.queryByTestId("logs-new-lines")).not.toBeInTheDocument();
  });

  it("跟随最新：向下翻看旧日志时不强制跳回，提示有新日志并可点击回顶", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const list = screen.getByTestId("logs-list");
    Object.defineProperty(list, "scrollTop", { value: 120, writable: true });
    fireEvent.scroll(list);

    MockEventSource.last().emit(line({ seq: 3, message: "回看时的新行" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")[0]).toHaveTextContent("回看时的新行");
    });
    // 保留用户滚动位置，不强制吸顶；提示按钮在 effect 之后出现，需等待
    expect(list.scrollTop).toBe(120);
    const notice = await screen.findByTestId("logs-new-lines");
    expect(notice).toBeInTheDocument();

    await userEvent.click(notice);
    expect(list.scrollTop).toBe(0);
    await waitFor(() => {
      expect(screen.queryByTestId("logs-new-lines")).not.toBeInTheDocument();
    });
  });

  it("跟随最新关闭时不吸顶，重新勾选后回到顶部", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const list = screen.getByTestId("logs-list");
    Object.defineProperty(list, "scrollTop", { value: 50, writable: true });
    fireEvent.scroll(list);
    await userEvent.click(screen.getByTestId("logs-follow"));
    expect(screen.getByTestId("logs-follow")).not.toBeChecked();

    MockEventSource.last().emit(line({ seq: 3, message: "关闭跟随时的新行" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")[0]).toHaveTextContent("关闭跟随时的新行");
    });
    expect(list.scrollTop).toBe(50);
    expect(screen.queryByTestId("logs-new-lines")).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId("logs-follow"));
    expect(list.scrollTop).toBe(0);
  });

  it("重复 seq 去重，坏帧丢弃但连接继续", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const source = MockEventSource.last();
    source.emit(SNAPSHOT.lines[0]);          // 与快照重复
    source.emitRaw("{ half json");
    source.emit({ message: "没有 seq" });     // 形状不对
    source.emit(line({ seq: 4, message: "有效行" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(3);
    });
    expect(screen.getByTestId("logs-list")).toHaveTextContent("有效行");
  });

  it("级别筛选与关键字过滤都在客户端完成（不再请求接口）", async () => {
    const spy = mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const callsBefore = spy.mock.calls.length;

    await userEvent.click(screen.getByTestId("logs-level-INFO"));
    expect(screen.getAllByTestId("log-row")).toHaveLength(1);
    expect(screen.getByTestId("logs-list")).toHaveTextContent("上游 500");

    await userEvent.type(screen.getByTestId("logs-keyword"), "不存在");
    expect(screen.getByTestId("logs-empty")).toHaveTextContent("没有符合筛选条件的行");

    // 筛选只改本地状态：除首次快照外没有新请求
    expect(spy.mock.calls.length).toBe(callsBefore);
  });

  it("下拉选项不随筛选收缩：选 trae 后仍可一步切到 qoder", async () => {
    const urls: string[] = [];
    mockFetch({
      "/api/logs": (url: string) => {
        urls.push(url);
        const parsed = new URL(url, "http://localhost");
        const provider = parsed.searchParams.get("provider");
        const credentialId = parsed.searchParams.get("credential_id");
        // 模拟服务端：带筛选只回命中行——正是「选项从 lines 派生」会踩的坑
        const lines = SNAPSHOT.lines.filter((item) => (!provider || item.provider === provider)
          && (!credentialId || item.credential_id === credentialId));
        return jsonResponse({ capacity: 500, limit: 500, lines });
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    const providerSelect = screen.getByTestId("logs-provider") as HTMLSelectElement;
    const credentialSelect = screen.getByTestId("logs-credential") as HTMLSelectElement;
    const values = (select: HTMLSelectElement) => [...select.options].map((item) => item.value);
    expect(values(providerSelect)).toEqual(["", "qoder", "trae"]);
    expect(values(credentialSelect)).toEqual(["", "cred_a", "cred_b"]);
    // 用于选项的全量取样只发生一次，且不带筛选参数
    expect(urls.filter((url) => !url.includes("provider=") && !url.includes("credential_id=")))
      .toHaveLength(1);

    await userEvent.selectOptions(providerSelect, "trae");
    await waitFor(() => {
      expect(urls[urls.length - 1]).toContain("provider=trae");
    });
    expect(values(providerSelect)).toEqual(["", "qoder", "trae"]);

    const before = urls.length;
    await userEvent.selectOptions(providerSelect, "qoder");
    await waitFor(() => {
      expect(urls[urls.length - 1]).toContain("provider=qoder");
    });
    // 一次操作一次请求（不必先回「全部渠道」）
    expect(urls.length - before).toBe(1);
    expect(values(providerSelect)).toEqual(["", "qoder", "trae"]);
    expect(values(credentialSelect)).toEqual(["", "cred_a", "cred_b"]);
  });

  it("凭证下拉保留完整列表，可一步切到另一凭证", async () => {
    const urls: string[] = [];
    mockFetch({
      "/api/logs": (url: string) => {
        urls.push(url);
        const parsed = new URL(url, "http://localhost");
        const credentialId = parsed.searchParams.get("credential_id");
        const lines = SNAPSHOT.lines.filter((item) => !credentialId
          || item.credential_id === credentialId);
        return jsonResponse({ capacity: 500, limit: 500, lines });
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    const credentialSelect = screen.getByTestId("logs-credential") as HTMLSelectElement;
    await userEvent.selectOptions(credentialSelect, "cred_a");
    await waitFor(() => {
      expect(urls[urls.length - 1]).toContain("credential_id=cred_a");
    });
    expect([...credentialSelect.options].map((item) => item.value))
      .toEqual(["", "cred_a", "cred_b"]);

    const before = urls.length;
    await userEvent.selectOptions(credentialSelect, "cred_b");
    await waitFor(() => {
      expect(urls[urls.length - 1]).toContain("credential_id=cred_b");
    });
    expect(urls.length - before).toBe(1);
    expect([...credentialSelect.options].map((item) => item.value))
      .toEqual(["", "cred_a", "cred_b"]);
  });

  it("暂停断开连接，继续后重连并回读快照", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const first = MockEventSource.last();
    expect(screen.getByTestId("logs-status")).toHaveTextContent("实时");

    await userEvent.click(screen.getByTestId("logs-pause"));
    expect(first.closed).toBe(true);
    expect(screen.getByTestId("logs-status")).toHaveTextContent("已暂停");

    await userEvent.click(screen.getByTestId("logs-pause"));
    await waitFor(() => {
      expect(MockEventSource.instances.length).toBeGreaterThan(1);
    });
    expect(screen.getByTestId("logs-status")).toHaveTextContent("实时");
  });

  it("清空后显示空态，新行照常追加", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    await userEvent.click(screen.getByTestId("logs-clear"));
    expect(screen.getByTestId("logs-empty")).toHaveTextContent("还没有日志");

    MockEventSource.last().emit(line({ seq: 9, message: "清空后的新行" }));
    await waitFor(() => {
      expect(screen.getByTestId("logs-list")).toHaveTextContent("清空后的新行");
    });
  });

  it("断线（浏览器放弃重连）时给出明确提示", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    MockEventSource.last().fail(MockEventSource.CLOSED);
    await waitFor(() => {
      expect(screen.getByTestId("logs-status")).toHaveTextContent("实时连接已断开");
    });
  });

  it("后端关闭（404）时提示开关位置，而不是报错", async () => {
    mockFetch({
      "/api/logs": () => jsonResponse(
        { error: { code: "not_found", message: "log page disabled" } }, 404),
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await waitFor(() => {
      expect(screen.getByTestId("logs-disabled")).toHaveTextContent("log_buffer_lines");
    });
    expect(screen.queryByTestId("logs-error")).not.toBeInTheDocument();
    expect(MockEventSource.instances).toHaveLength(0);
  });

  it("其它读取失败显示错误提示", async () => {
    mockFetch({
      "/api/logs": () => jsonResponse({ error: { code: "boom", message: "炸" } }, 500),
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await waitFor(() => {
      expect(screen.getByTestId("logs-error")).toBeInTheDocument();
    });
  });

  it("request_id 以短前缀展示（完整值在 title 里）", async () => {
    mockFetch({
      "/api/logs": {
        capacity: 10, limit: 10,
        lines: [line({ seq: 1, request_id: "abcdef0123456789" })],
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const chip = screen.getByTestId("log-request-id");
    expect(chip).toHaveTextContent("#abcdef01");
    expect(chip).toHaveAttribute(
      "title", "只看这条请求的全部日志（request_id=abcdef0123456789）");
  });

  it("点 request_id 徽标即筛出该请求的整条链路", async () => {
    mockFetch({
      "/api/logs": {
        capacity: 10, limit: 10,
        lines: [
          line({ seq: 1, message: "换号 cred_a", request_id: "abcdef0123456789" }),
          line({ seq: 2, message: "另一条请求", request_id: "1234567890abcdef" }),
        ],
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getAllByTestId("log-row")).toHaveLength(2);

    // 最新在上：seq 2 在首行，seq 1（abcdef…）在第二行
    expect(screen.getAllByTestId("log-row")[0]).toHaveTextContent("另一条请求");
    await userEvent.click(screen.getAllByTestId("log-request-id")[1]);
    expect(screen.getByTestId("logs-keyword")).toHaveValue("abcdef0123456789");
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(1);
    });
  });

  it("跟随最新可关闭（不改变已渲染内容）", async () => {
    mockFetch({ "/api/logs": SNAPSHOT });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const follow = screen.getByTestId("logs-follow");
    await userEvent.click(follow);
    expect(follow).not.toBeChecked();
    expect(screen.getAllByTestId("log-row")).toHaveLength(2);
  });

  it("超过缓冲容量后丢弃最旧的行（长连 SSE 不会无限增长）", async () => {
    mockFetch({
      "/api/logs": {
        capacity: 3, limit: 3,
        lines: [
          line({ seq: 1, message: "第一行" }),
          line({ seq: 2, message: "第二行" }),
          line({ seq: 3, message: "第三行" }),
        ],
      },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getAllByTestId("log-row")).toHaveLength(3);

    MockEventSource.last().emit(line({ seq: 4, message: "第四行" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(3);
    });
    const rows = screen.getAllByTestId("log-row");
    // 最新在上：第四行（seq 4）在首行，越往下越旧
    expect(rows[0]).toHaveTextContent("第四行");
    expect(rows[1]).toHaveTextContent("第三行");
    expect(rows[2]).toHaveTextContent("第二行");
    // 最旧的 seq=1 已被丢弃
    expect(screen.getByTestId("logs-list")).not.toHaveTextContent("第一行");
  });

  it("乱序到达的行仍按 seq 降序展示（最新在上，且同样受容量截断）", async () => {
    mockFetch({
      "/api/logs": { capacity: 10, limit: 10, lines: [line({ seq: 2 })] },
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    const source = MockEventSource.last();
    source.emit(line({ seq: 5, message: "后到的更小序号" }));
    source.emit(line({ seq: 3, message: "中间序号" }));
    await waitFor(() => {
      expect(screen.getAllByTestId("log-row")).toHaveLength(3);
    });
    const rendered = screen.getAllByTestId("log-row").map((row) => row.textContent ?? "");
    expect(rendered[0]).toContain("后到的更小序号");
    expect(rendered[1]).toContain("中间序号");
    expect(rendered[2]).toContain("请求完成");
  });
});

describe("LogsPage 渠道 / 凭证筛选（v46）", () => {
  it("filterLines 按渠道与凭证精确匹配，未标注的行不命中", () => {
    const lines = [
      line({ seq: 1, provider: "trae", credential_id: "cred_a", message: "甲" }),
      line({ seq: 2, provider: "qoder", credential_id: "cred_b", message: "乙" }),
      line({ seq: 3, message: "启动期（无上下文）" }),
    ];
    const all = new Set(["INFO"]);
    expect(filterLines(lines, all, "", { provider: "trae", credentialId: "" })
      .map((item) => item.seq)).toEqual([1]);
    expect(filterLines(lines, all, "", { provider: "", credentialId: "cred_b" })
      .map((item) => item.seq)).toEqual([2]);
    // 两条件 AND；未标注行在任何归因条件下都不出现
    expect(filterLines(lines, all, "", { provider: "trae", credentialId: "cred_b" })).toEqual([]);
    expect(filterLines(lines, all, "", { provider: "trae", credentialId: "" })
      .some((item) => item.seq === 3)).toBe(false);
    // 清空归因 = 全量，原有级别 / 关键字过滤仍然生效
    expect(filterLines(lines, all, "", { provider: "", credentialId: "" })).toHaveLength(3);
    expect(filterLines(lines, all, "甲", { provider: "", credentialId: "" })
      .map((item) => item.seq)).toEqual([1]);
  });

  it("选择渠道后带 provider 参数重新请求，清空后恢复全量", async () => {
    const fetchSpy = mockFetch({
      "/api/logs": (url: string) => jsonResponse({
        ...SNAPSHOT,
        // 服务端只回 trae 的行；客户端对实时行按同一语义再筛一遍
        lines: url.includes("provider=trae")
          ? [line({ seq: 1, message: "启动预热完成", provider: "trae", credential_id: "cred_a" })]
          : SNAPSHOT.lines,
      }),
    });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    expect(screen.getAllByTestId("log-row")).toHaveLength(2);

    await userEvent.selectOptions(screen.getByTestId("logs-provider"), "trae");
    await waitFor(() => {
      expect(fetchSpy.mock.calls.some(([url]) => String(url).includes("provider=trae"))).toBe(true);
    });
    await settle();
    expect(screen.getAllByTestId("log-row")).toHaveLength(1);
    expect(screen.getByTestId("log-provider")).toHaveTextContent("TRAE");

    await userEvent.selectOptions(screen.getByTestId("logs-provider"), "");
    await settle();
    expect(screen.getAllByTestId("log-row").length).toBeGreaterThan(1);
  });

  it("导出 CSV：带上渠道筛选、落盘文件名来自响应头并提示行数", async () => {
    const fetchSpy = mockFetch({
      "/api/logs/export": () => new Response("\ufeff时间,级别\n", {
        status: 200,
        headers: {
          "Content-Type": "text/csv; charset=utf-8",
          "Content-Disposition": 'attachment; filename="logs-20260101-120000.csv"',
          "X-Export-Row-Count": "2",
          "X-Export-Truncated": "0",
        },
      }),
      "/api/logs": SNAPSHOT,
    });
    const downloads: { href: string; name: string }[] = [];
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL: () => "blob:x",
      revokeObjectURL: () => undefined,
    });
    const clickSpy = vi.spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function (this: HTMLAnchorElement) {
        downloads.push({ href: this.href, name: this.download });
      });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();

    await userEvent.selectOptions(screen.getByTestId("logs-provider"), "trae");
    await waitFor(() => {
      expect(fetchSpy.mock.calls.some(([url]) => String(url).includes("provider=trae"))).toBe(true);
    });
    await userEvent.click(screen.getByTestId("logs-export-csv"));

    await waitFor(() => {
      expect(downloads).toHaveLength(1);
    });
    expect(downloads[0].name).toBe("logs-20260101-120000.csv");
    const exportCall = fetchSpy.mock.calls
      .map(([url]) => String(url))
      .find((url) => url.includes("/api/logs/export"));
    expect(exportCall).toContain("format=csv");
    expect(exportCall).toContain("provider=trae");
    expect(await screen.findByTestId("logs-export-notice")).toHaveTextContent("已导出 2 行日志");
    clickSpy.mockRestore();
  });

  it("导出 JSONL 被截断时提示收窄筛选", async () => {
    mockFetch({
      "/api/logs/export": () => new Response("{}\n", {
        status: 200,
        headers: {
          "Content-Type": "application/x-ndjson; charset=utf-8",
          "Content-Disposition": 'attachment; filename="logs-20260101-120000.jsonl"',
          "X-Export-Row-Count": "5000",
          "X-Export-Truncated": "1",
        },
      }),
      "/api/logs": SNAPSHOT,
    });
    vi.stubGlobal("URL", {
      ...URL,
      createObjectURL: () => "blob:x",
      revokeObjectURL: () => undefined,
    });
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    await userEvent.click(screen.getByTestId("logs-export-jsonl"));
    expect(await screen.findByTestId("logs-export-notice"))
      .toHaveTextContent("已导出 5000 行，达到上限被截断");
  });

  it("导出失败（如 viewer 403）时显示后端文案，不落盘", async () => {
    mockFetch({
      "/api/logs/export": () => jsonResponse(
        { error: { code: "forbidden", message: "operator only" } }, 403),
      "/api/logs": SNAPSHOT,
    });
    const create = vi.fn(() => "blob:x");
    vi.stubGlobal("URL", { ...URL, createObjectURL: create, revokeObjectURL: () => undefined });
    renderPage(<LogsPage />, { username: "root", is_admin: true });
    await settle();
    await userEvent.click(screen.getByTestId("logs-export-csv"));
    expect(await screen.findByTestId("logs-export-notice"))
      .toHaveTextContent("导出失败：operator only");
    expect(create).not.toHaveBeenCalled();
  });
});
