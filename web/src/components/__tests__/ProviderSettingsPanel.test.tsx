import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ProviderSettingsPanel } from "../ProviderSettingsPanel";
import { jsonResponse, mockFetch, renderStandalone, settle, userEvent } from "@/test-utils";

/** 小浣熊 3 项：float 跟随全局、int 渠道覆盖、bool 跟随全局。 */
const PROVIDER_PAGE = {
  provider: "raccoon",
  settings: [
    {
      key: "raccoon_chat_min_interval",
      env_name: "RACCOON_CHAT_MIN_INTERVAL",
      label: "聊天最小间隔（秒）",
      description: "同一凭证两次对话之间的最小间隔。",
      kind: "float",
      value: 0,
      default: 0,
      global_value: 0,
      global_overridden: false,
      scoped_overridden: false,
      minimum: 0,
      maximum: null,
    },
    {
      key: "raccoon_max_concurrency",
      env_name: "RACCOON_MAX_CONCURRENCY",
      label: "最大并发",
      description: "该渠道同时在跑的请求数上限。",
      kind: "int",
      value: 3,
      default: 1,
      global_value: 1,
      global_overridden: false,
      scoped_overridden: true,
      minimum: 1,
      maximum: null,
    },
    {
      key: "raccoon_auto_login",
      env_name: "RACCOON_AUTO_LOGIN",
      label: "自动登录",
      description: "凭证失效时自动走登录流程。",
      kind: "bool",
      value: true,
      default: false,
      global_value: false,
      global_overridden: true,
      scoped_overridden: false,
      minimum: null,
      maximum: null,
    },
  ],
  startup: [
    { env_name: "RACCOON_CAPTCHA_URL", label: "小浣熊领取侧车地址", configured: true },
    { env_name: "RACCOON_PROXY", label: "小浣熊代理", configured: false },
  ],
};

const providerBody = () => JSON.parse(JSON.stringify({ providers: [PROVIDER_PAGE] }));

function mockProviderApi() {
  return mockFetch({
    "/api/settings/providers": providerBody(),
  });
}

/** 取 fetch 里 PUT /api/settings/providers 的 body。 */
function putBodies(spy: ReturnType<typeof mockProviderApi>) {
  return spy.mock.calls
    .filter(([, init]) => (init as RequestInit | undefined)?.method === "PUT")
    .map(([, init]) => JSON.parse(String((init as RequestInit).body)) as { values: Record<string, unknown> });
}

describe("ProviderSettingsPanel", () => {
  it("渲染 3 个设置项与启动期项的已配置 / 未配置标记", async () => {
    mockProviderApi();
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon"]} />);
    await settle();

    for (const key of ["raccoon_chat_min_interval", "raccoon_max_concurrency", "raccoon_auto_login"]) {
      expect(screen.getByTestId(`provider-setting-${key}`)).toBeInTheDocument();
    }

    const startup = screen.getByTestId("provider-startup");
    expect(within(startup).getByTestId("provider-startup-RACCOON_CAPTCHA_URL"))
      .toHaveTextContent("已配置");
    expect(within(startup).getByTestId("provider-startup-RACCOON_PROXY"))
      .toHaveTextContent("未配置");
    // 启动期项只读：没有输入控件
    expect(within(startup).queryByRole("textbox")).not.toBeInTheDocument();
  });

  it("按 scoped_overridden 显示「渠道覆盖」/「跟随全局」，并给出全局生效值与 .env 默认", async () => {
    mockProviderApi();
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon"]} />);
    await settle();

    expect(screen.getByTestId("provider-source-raccoon_max_concurrency")).toHaveTextContent("渠道覆盖");
    expect(screen.getByTestId("provider-source-raccoon_chat_min_interval")).toHaveTextContent("跟随全局");
    expect(screen.getByTestId("provider-global-raccoon_max_concurrency")).toHaveTextContent("1");
    expect(screen.getByTestId("provider-default-raccoon_max_concurrency")).toHaveTextContent("1");
    // 跟随全局的项不能点「恢复默认」
    expect(screen.getByTestId("provider-reset-raccoon_chat_min_interval")).toBeDisabled();
    expect(screen.getByTestId("provider-reset-raccoon_max_concurrency")).toBeEnabled();
  });

  it("保存只提交该 provider 的 dirty 项", async () => {
    const spy = mockProviderApi();
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon"]} />);
    await settle();

    await userEvent.clear(screen.getByTestId("provider-input-raccoon_chat_min_interval"));
    await userEvent.type(screen.getByTestId("provider-input-raccoon_chat_min_interval"), "2.5");
    await userEvent.click(screen.getByTestId("provider-save"));

    await waitFor(() => expect(putBodies(spy)).toHaveLength(1));
    expect(putBodies(spy)[0].values).toEqual({ raccoon_chat_min_interval: 2.5 });
  });

  it("恢复默认对该 key 提交 null 清除渠道覆盖", async () => {
    const spy = mockProviderApi();
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon"]} />);
    await settle();

    await userEvent.click(screen.getByTestId("provider-reset-raccoon_max_concurrency"));

    await waitFor(() => expect(putBodies(spy)).toHaveLength(1));
    expect(putBodies(spy)[0].values).toEqual({ raccoon_max_concurrency: null });
  });

  it("只展示 providerIds 声明的渠道；无可用渠道时给出空态", async () => {
    const spy = mockFetch({ "/api/settings/providers": providerBody() });
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={[]} />);
    await settle();

    expect(screen.getByTestId("no-provider-settings")).toBeInTheDocument();
    expect(spy).toHaveBeenCalled();
  });

  it("多 provider 时出现渠道子 tab", async () => {
    const second = { ...PROVIDER_PAGE, provider: "lingxi" };
    mockFetch({ "/api/settings/providers": { providers: [PROVIDER_PAGE, second] } });
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon", "lingxi"]} />);
    await settle();

    expect(screen.getByTestId("provider-tabs-raccoon")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("provider-tabs-lingxi"));
    expect(screen.getByTestId("provider-page-lingxi")).toBeInTheDocument();
  });

  it("取数失败时显示错误态并可重试", async () => {
    const spy = vi.fn(async () => jsonResponse({ message: "boom" }, 500));
    vi.stubGlobal("fetch", spy);
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon"]} />);
    await waitFor(() =>
      expect(screen.getByTestId("provider-settings-error-state")).toBeInTheDocument(),
    );
    await userEvent.click(within(screen.getByTestId("provider-settings-error-state"))
      .getByRole("button"));
    await waitFor(() => expect(spy.mock.calls.length).toBeGreaterThan(1));
  });

  it("保存失败时显示错误提示，恢复失败同样", async () => {
    const spy = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      if (init?.method === "PUT") {
        return jsonResponse({ error: { code: "boom", message: "写库失败" } }, 500);
      }
      return jsonResponse(providerBody());
    });
    vi.stubGlobal("fetch", spy);
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon"]} />);
    await settle();

    await userEvent.click(screen.getByTestId("provider-reset-raccoon_max_concurrency"));
    await waitFor(() =>
      expect(screen.getByTestId("provider-settings-error")).toHaveTextContent("写库失败"),
    );
    expect(screen.queryByTestId("provider-settings-notice")).not.toBeInTheDocument();
  });

  it("输入非法时禁止保存并提示", async () => {
    mockProviderApi();
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon"]} />);
    await settle();

    await userEvent.clear(screen.getByTestId("provider-input-raccoon_max_concurrency"));
    expect(screen.getByTestId("provider-settings-invalid")).toBeInTheDocument();
    expect(screen.getByTestId("provider-save")).toBeDisabled();
  });

  it("没有 settings 但有 startup 的渠道仍渲染启动期项", async () => {
    mockFetch({
      "/api/settings/providers": {
        providers: [{ provider: "raccoon", settings: [], startup: PROVIDER_PAGE.startup }],
      },
    });
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["raccoon"]} />);
    await settle();

    expect(screen.getByTestId("no-provider-settings-rows")).toBeInTheDocument();
    expect(screen.getByTestId("provider-startup")).toBeInTheDocument();
  });
});

describe("ProviderSettingsPanel 字符串项（指纹清洗规则表）", () => {
  /** CodeBuddy 渠道页：一个 str 项（JSON 规则表）+ 一个 bool 项。 */
  const CODEBUDDY_PAGE = {
    provider: "codebuddy",
    settings: [
      {
        key: "codebuddy_sanitize_policy",
        env_name: "CODEBUDDY_SANITIZE_POLICY",
        label: "指纹清洗规则",
        description: "JSON：{enabled, rules}。",
        kind: "str",
        value: '{"rules":[{"from":"FP"}]}',
        default: "",
        global_value: "",
        global_overridden: false,
        scoped_overridden: true,
        minimum: null,
        maximum: null,
      },
    ],
    startup: [],
  };

  const body = () => JSON.parse(JSON.stringify({ providers: [CODEBUDDY_PAGE] }));

  it("str 项用多行 textarea 渲染并可保存原文", async () => {
    const spy = mockFetch({ "/api/settings/providers": body() });
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["codebuddy"]} />);
    await settle();

    const input = screen.getByTestId("provider-input-codebuddy_sanitize_policy");
    // 多行控件（textarea 的 tagName 是 TEXTAREA，不是 INPUT）
    expect(input.tagName).toBe("TEXTAREA");
    expect(input).toHaveValue('{"rules":[{"from":"FP"}]}');

    // userEvent.type 把 `{` 当特殊键；直接派发 change 更贴近 textarea 真实输入
    fireEvent.change(input, { target: { value: '{"enabled":false}' } });
    await userEvent.click(screen.getByTestId("provider-save"));

    await waitFor(() =>
      expect(
        spy.mock.calls
          .filter(([, init]) => (init as RequestInit | undefined)?.method === "PUT")
          .map(([, init]) => JSON.parse(String((init as RequestInit).body))),
      ).toEqual([{ values: { codebuddy_sanitize_policy: '{"enabled":false}' } }]),
    );
  });

  it("str 项清空视为非法，禁止保存", async () => {
    mockFetch({ "/api/settings/providers": body() });
    renderStandalone(<ProviderSettingsPanel username="root" providerIds={["codebuddy"]} />);
    await settle();

    await userEvent.clear(screen.getByTestId("provider-input-codebuddy_sanitize_policy"));
    expect(screen.getByTestId("provider-settings-invalid")).toBeInTheDocument();
    expect(screen.getByTestId("provider-save")).toBeDisabled();
  });
});
