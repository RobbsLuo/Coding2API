import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AddCredentialDialog } from "../AddCredentialDialog";
import { jsonResponse, renderPage } from "@/test-utils";
import { I18nProvider } from "@/i18n";

function renderDialog(overrides: Partial<Parameters<typeof AddCredentialDialog>[0]> = {}) {
  const props = {
    open: true,
    onClose: vi.fn(),
    credentialCount: 0,
    hasZen: false,
    hasKilo: false,
    onImported: vi.fn(),
    onNotice: vi.fn(),
    onError: vi.fn(),
    ...overrides,
  };
  renderPage(<AddCredentialDialog {...props} />);
  return props;
}

describe("AddCredentialDialog", () => {
  beforeEach(() => localStorage.clear());

  it("登录分区与 JSON 导入分区通过 Tabs 切换", async () => {
    renderDialog();
    expect(screen.getByTestId("start-login-codebuddy")).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    expect(screen.getByTestId("import-provider")).toBeInTheDocument();
    expect(screen.getByTestId("import-submit")).toBeInTheDocument();

    await userEvent.click(screen.getByTestId("add-credential-tab-login"));
    expect(screen.getByTestId("start-login-codebuddy")).toBeInTheDocument();
  });

  it("小浣熊在「登录渠道」页可直接粘贴 token 添加（无 OAuth 轨道）", async () => {
    const calls: Array<{ url: string; body: unknown }> = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), body: init?.body ? JSON.parse(String(init.body)) : null });
      return jsonResponse({ id: "cred_1", tos: { level: "gray", reason: "r", basis: "b" } });
    }));
    const props = renderDialog();

    // 入口在登录页（用户点「添加凭证」默认看到的那一页），不在 JSON 导入页
    expect(screen.getByTestId("add-raccoon")).toBeInTheDocument();
    // token 为空时不可提交
    expect(screen.getByTestId("add-raccoon")).toBeDisabled();

    await userEvent.click(screen.getByTestId("raccoon-token"));
    await userEvent.paste("eyJhbGciOi.payload.sig");
    await userEvent.click(screen.getByTestId("add-raccoon"));

    const posted = calls.find((call) => call.url.includes("/api/credentials"));
    expect(posted?.body).toMatchObject({
      provider: "raccoon",
      credential: { access_token: "eyJhbGciOi.payload.sig" },
    });
    expect(props.onImported).toHaveBeenCalledWith("已添加小浣熊渠道");
  });

  it("灵犀在「登录渠道」页粘贴 Cookie 即可添加（无 OAuth 轨道）", async () => {
    const calls: Array<{ url: string; body: unknown }> = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), body: init?.body ? JSON.parse(String(init.body)) : null });
      return jsonResponse({ id: "cred_2", tos: { level: "gray", reason: "r", basis: "b" } });
    }));
    const props = renderDialog();

    expect(screen.getByTestId("add-lingxi")).toBeInTheDocument();
    expect(screen.getByTestId("add-lingxi")).toBeDisabled();

    await userEvent.click(screen.getByTestId("lingxi-cookie"));
    await userEvent.paste("wps_sid=abc; uid=42");
    await userEvent.click(screen.getByTestId("add-lingxi"));

    const posted = calls.find((call) => call.url.includes("/api/credentials"));
    expect(posted?.body).toMatchObject({
      provider: "lingxi",
      credential: { cookie: "wps_sid=abc; uid=42" },
    });
    expect(props.onImported).toHaveBeenCalledWith("已添加灵犀渠道");
  });

  it("JSON 导入选择渠道后自动填入默认模板，且不覆盖已手写内容", async () => {
    renderDialog();
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    const payload = screen.getByTestId("import-payload");

    // 下拉切到灵犀：空输入框 → 填 lingxi 模板
    await userEvent.selectOptions(screen.getByTestId("import-provider"), "lingxi");
    expect(payload).toHaveValue('{\n  "cookie": "wps_sid=…; uid=…"\n}');

    // 仍是上一渠道模板 → 跟随渠道换成新模板
    await userEvent.selectOptions(screen.getByTestId("import-provider"), "raccoon");
    expect(payload).toHaveValue('{\n  "access_token": ""\n}');

    // 已手写内容 → 切渠道不覆盖（凭据不可恢复，误清要重新取）
    await userEvent.clear(payload);
    await userEvent.type(payload, '{{"access_token":"typed"}');
    await userEvent.selectOptions(screen.getByTestId("import-provider"), "lingxi");
    expect(payload).toHaveValue('{"access_token":"typed"}');
  });

  it("粘贴 Copy as cURL 自动识别灵犀并导入（HttpOnly Cookie 也可）", async () => {
    const calls: Array<{ url: string; body: unknown }> = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      calls.push({ url: String(input), body: init?.body ? JSON.parse(String(init.body)) : null });
      return jsonResponse({ id: "cred_curl", tos: { level: "gray", reason: "r", basis: "b" } });
    }));
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    await userEvent.click(screen.getByTestId("import-payload"));
    await userEvent.paste(
      "curl 'https://lingxi.wps.cn/api' -H 'cookie: wps_sid=abc; uid=1'",
    );

    // 识别结果直接反映到渠道下拉与提示，不用回头再选
    expect(screen.getByTestId("import-detected")).toHaveTextContent("灵犀");
    expect(screen.getByTestId("import-provider")).toHaveValue("lingxi");

    await userEvent.click(screen.getByTestId("import-submit"));
    const posted = calls.find((call) => call.url.endsWith("/api/credentials"));
    expect(posted?.body).toMatchObject({
      provider: "lingxi",
      credential: { cookie: "wps_sid=abc; uid=1" },
    });
    expect(props.onImported).toHaveBeenCalledWith(expect.stringContaining("凭证已导入"));
    expect(localStorage.getItem("coding2api.importProvider")).toBe("lingxi");
  });

  it("已有灵犀凭证时提示新登录会顶掉旧会话", async () => {
    renderDialog({ lingxiCount: 1 });
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    await userEvent.selectOptions(screen.getByTestId("import-provider"), "lingxi");

    const warning = screen.getByTestId("import-lingxi-warning");
    expect(warning).toHaveTextContent("同一浏览器只保留最近一次登录");
    expect(warning).toHaveTextContent("不同浏览器配置");

    await userEvent.selectOptions(screen.getByTestId("import-provider"), "codebuddy");
    expect(screen.queryByTestId("import-lingxi-warning")).not.toBeInTheDocument();
  });

it("记住上次成功导入的渠道", async () => {
    localStorage.setItem("coding2api.importProvider", "raccoon");
    renderDialog();
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    expect(screen.getByTestId("import-provider")).toHaveValue("raccoon");
  });

  it("非法 JSON 本地拦截（不触发 onImported）", async () => {    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({})));
    renderDialog();
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    await userEvent.click(screen.getByTestId("import-payload"));
    await userEvent.paste("not-json");
    await userEvent.click(screen.getByTestId("import-submit"));

    expect(screen.getByTestId("import-error")).toHaveTextContent("必须是合法 JSON");
  });

  it("TRAE 登录中禁止关闭对话框（授权完成检测依赖列表轮询）", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        return jsonResponse({
          flow: "callback", state: "m:d", auth_url: "https://trae.example/x",
          interval: null, callback_url: "http://127.0.0.1:8000/authorize",
        });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    vi.stubGlobal("open", () => null);
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("start-login-trae"));
    await screen.findByTestId("cancel-login-trae");

    // 点遮罩与关闭按钮都不会关
    await userEvent.click(screen.getByTestId("add-credential-close"));
    expect(props.onClose).not.toHaveBeenCalled();
  });

  it("poll 登录成功后回调 onImported（关对话框 + 刷新列表）", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://a", interval: 1 });
      }
      if (url.includes("/upstream/poll")) {
        return jsonResponse({ status: "success", credential_id: "cred_new" });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    vi.stubGlobal("open", () => null);
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("start-login-codebuddy"));
    await vi.advanceTimersByTimeAsync(2000);

    expect(props.onImported).toHaveBeenCalledWith("登录成功，凭证已保存。");
    vi.useRealTimers();
  });

  it("poll 重新登录同一账号 → 提示已更新既有凭证", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://a", interval: 1 });
      }
      if (url.includes("/upstream/poll")) {
        return jsonResponse({ status: "success", credential_id: "cred_old", merged: true });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    vi.stubGlobal("open", () => null);
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("start-login-codebuddy"));
    await vi.advanceTimersByTimeAsync(2000);

    expect(props.onImported).toHaveBeenCalledWith("登录成功，已更新该账号的凭证。");
    vi.useRealTimers();
  });

  it("登录成功但上游拒绝该凭据 → 提示里带上 warning（别让用户以为已可用）", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://a", interval: 1 });
      }
      if (url.includes("/upstream/poll")) {
        return jsonResponse({
          status: "success",
          credential_id: "cred_old",
          merged: true,
          warning: "上游模型网关拒绝该凭据（APIG.1009）；重登无效。",
        });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    vi.stubGlobal("open", () => null);
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("start-login-codebuddy"));
    await vi.advanceTimersByTimeAsync(2000);

    expect(props.onImported).toHaveBeenCalledWith(
      "登录成功，已更新该账号的凭证。 但上游模型网关拒绝该凭据（APIG.1009）；重登无效。",
    );
    vi.useRealTimers();
  });

  it("poll 失败时透出上游可行动原因，而不是兜底文案", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://a", interval: 1 });
      }
      if (url.includes("/upstream/poll")) {
        return jsonResponse({ error: {
          code: "upstream_error",
          message: "这个账号还没开通 OfficeAce 服务。请先在 OfficeAce 客户端里登录并兑换邀请码完成开通，再回来重新登录。",
        } }, 400);
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    vi.stubGlobal("open", () => null);
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("start-login-officeace"));
    await vi.advanceTimersByTimeAsync(2000);

    expect(props.onError).toHaveBeenCalledWith(
      expect.stringContaining("还没开通 OfficeAce 服务"));
    vi.useRealTimers();
  });

  it("OfficeAce「换账号」带着 force_login 发起登录", async () => {
    const bodies: unknown[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        bodies.push(JSON.parse(String(init?.body ?? "")));
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://a", interval: 5 });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    vi.stubGlobal("open", () => ({ closed: false, close: vi.fn(), opener: {}, location: { href: "" } }));
    renderDialog();
    await userEvent.click(screen.getByTestId("switch-login-officeace"));

    expect(bodies).toEqual([{ provider: "officeace", force_login: true }]);
  });

  it("拒绝非 http(s) 授权地址，不对弹窗赋值", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s",
                              auth_url: "javascript:alert(1)", interval: 5 });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    const popup = { closed: false, close: vi.fn(), opener: {}, location: { href: "" } };
    vi.stubGlobal("open", () => popup);
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("start-login-codebuddy"));

    expect(popup.location.href).toBe("");        // 恶意 scheme 绝不赋值
    expect(popup.close).toHaveBeenCalled();
    expect(popup.opener).toBeNull();             // opener 已切断
    expect(props.onError).toHaveBeenCalledWith("授权地址无效，已中止登录。");
  });

  it("设备码登录把 user_code 摆给用户并可复制", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://github.com/login/device",
                              interval: 30, user_code: "ABCD-1234" });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    vi.stubGlobal("open", () => ({ closed: false, close: vi.fn(), opener: {}, location: { href: "" } }));
    const writeText = vi.fn(async () => undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("start-login-copilot"));

    const code = await screen.findByTestId("login-code-value-copilot");
    expect(code).toHaveTextContent("ABCD-1234");
    // 授权页仍按原逻辑打开，用户只需把码填进去
    await userEvent.click(screen.getByTestId("copy-login-code-copilot"));
    expect(writeText).toHaveBeenCalledWith("ABCD-1234");
    expect(await screen.findByText("已复制")).toBeInTheDocument();
    expect(props.onNotice).toHaveBeenCalledWith("已复制");
  });

  it("Esc 关闭对话框（无登录进行中时）", async () => {
    const props = renderDialog();
    expect(screen.getByTestId("add-credential-dialog")).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    expect(props.onClose).toHaveBeenCalledTimes(1);
  });
});

describe("关闭对话框清除明文输入", () => {
  /** 开关由外部 state 控制：验证「关闭后再打开」的 state 残留。 */
  function Harness() {
    const [open, setOpen] = useState(true);
    return (
      <>
        <button type="button" data-testid="reopen" onClick={() => setOpen(true)}>重开</button>
        <AddCredentialDialog
          open={open}
          onClose={() => setOpen(false)}
          credentialCount={0}
          hasZen={false}
          hasKilo={false}
          onImported={vi.fn()}
          onNotice={vi.fn()}
          onError={vi.fn()}
        />
      </>
    );
  }

  it("粘过小浣熊 token / 灵犀 Cookie 就关闭，重开时输入框为空", async () => {
    renderPage(<Harness />);
    await userEvent.click(screen.getByTestId("raccoon-token"));
    await userEvent.paste("eyJhbGciOi.payload.sig");
    await userEvent.click(screen.getByTestId("lingxi-cookie"));
    await userEvent.paste("wps_sid=abc; uid=42");
    expect(screen.getByTestId("raccoon-token")).toHaveValue("eyJhbGciOi.payload.sig");

    await userEvent.click(screen.getByTestId("add-credential-close"));
    expect(screen.queryByTestId("add-credential-dialog")).not.toBeInTheDocument();
    await userEvent.click(screen.getByTestId("reopen"));

    expect(screen.getByTestId("raccoon-token")).toHaveValue("");
    expect(screen.getByTestId("lingxi-cookie")).toHaveValue("");
  });

  it("导入页粘贴的原文与昵称也随关闭清空", async () => {
    renderPage(<Harness />);
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    await userEvent.click(screen.getByTestId("import-payload"));
    await userEvent.paste('{"access_token":"secret"}');
    await userEvent.click(screen.getByTestId("add-credential-close"));
    await userEvent.click(screen.getByTestId("reopen"));
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));

    // 清空后输入框不会回填明文，也不会残留上次粘贴内容
    expect(screen.getByTestId("import-payload")).toHaveValue("");
  });

  it("Zen Console API Key 也是明文：关闭重开后输入框为空", async () => {
    renderPage(<Harness />);
    await userEvent.click(screen.getByTestId("zen-api-key"));
    await userEvent.paste("sk-zen-plaintext");
    expect(screen.getByTestId("zen-api-key")).toHaveValue("sk-zen-plaintext");

    await userEvent.click(screen.getByTestId("add-credential-close"));
    await userEvent.click(screen.getByTestId("reopen"));

    expect(screen.getByTestId("zen-api-key")).toHaveValue("");
  });
});

describe("TRAE 授权轮询异常", () => {
  it("轮询凭证列表失败时停止轮询并提示，不再每 3 秒重复抛错", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let credentialCalls = 0;
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/upstream/start")) {
        return jsonResponse({
          flow: "callback", state: "m:d", auth_url: "https://trae.example/x",
          interval: null, callback_url: "http://127.0.0.1:8000/authorize",
        });
      }
      if (url.split("?")[0].endsWith("/api/credentials")) credentialCalls += 1;
      // 会话过期：真实失败形态是后端受控 ApiError
      return jsonResponse({ error: { code: "unauthorized", message: "登录已过期" } }, 401);
    }));
    vi.stubGlobal("open", () => null);
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("start-login-trae"));
    await screen.findByTestId("cancel-login-trae");

    await vi.advanceTimersByTimeAsync(3000);
    expect(props.onError).toHaveBeenCalledWith("登录已过期");
    // 轮询已停：再过一个周期不再发请求
    expect(credentialCalls).toBe(1);
    await vi.advanceTimersByTimeAsync(6000);
    expect(credentialCalls).toBe(1);
    vi.useRealTimers();
  });
});

describe("ToS 风险提示", () => {
  it("选择渠道后展示评级与理由（灰区用 warn 语气）", async () => {
    renderDialog({
      tosRisks: {
        codebuddy: { level: "gray", reason: "复用客户端私有协议", basis: "docs/x.md" },
        codebuddy_intl: { level: "gray", reason: "独立账号体系", basis: "运营判断" },
      },
    });
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    expect(screen.getByTestId("import-tos-risk")).toHaveTextContent("gray");
    expect(screen.getByTestId("import-tos-risk")).toHaveTextContent("复用客户端私有协议");
    // 依据不是「运营判断」时补上出处
    expect(screen.getByTestId("import-tos-risk")).toHaveTextContent("docs/x.md");
    await userEvent.selectOptions(screen.getByTestId("import-provider"), "codebuddy_intl");
    expect(screen.getByTestId("import-tos-risk")).toHaveTextContent("独立账号体系");
    expect(screen.getByTestId("import-tos-risk")).not.toHaveTextContent("依据");
  });

  it("导入成功时把灰区评级带进提示", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => jsonResponse({
      id: "c1",
      tos: { level: "gray", reason: "条款未明确允许", basis: "运营判断" },
    })));
    const props = renderDialog();
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    await userEvent.click(screen.getByTestId("import-payload"));
    await userEvent.paste('{"token":"x"}');
    await userEvent.click(screen.getByTestId("import-submit"));

    expect(props.onImported).toHaveBeenCalledWith(
      expect.stringContaining("ToS 评级为 gray"),
    );
  });
});

describe("AddCredentialDialog：通用上游动态渠道", () => {
  beforeEach(() => localStorage.clear());

  it("genericProviders 里的渠道出现在导入下拉，且选中后填 Bearer key 模板", async () => {
    renderDialog({ genericProviders: ["generic", "groq"] });
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));

    const select = screen.getByTestId("import-provider");
    // 额外实例是真正的 option，不只是显示出来
    expect(
      Array.from(select.querySelectorAll("option")).map((o) => o.getAttribute("value")),
    ).toEqual(expect.arrayContaining(["generic", "groq"]));

    await userEvent.selectOptions(select, "groq");
    expect(JSON.parse(String((screen.getByTestId("import-payload") as HTMLTextAreaElement).value)))
      .toEqual({ api_key: "sk-…" });
  });

  it("没配通用上游时不出现 generic / 动态渠道的选项", async () => {
    renderDialog();
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    const values = Array.from(
      screen.getByTestId("import-provider").querySelectorAll("option"),
    ).map((o) => o.getAttribute("value"));
    expect(values).not.toContain("generic");
    expect(values).not.toContain("groq");
  });

  it("切回内置渠道时，通用上游的模板被替换掉（不被当成手写内容保留）", async () => {
    renderDialog({ genericProviders: ["groq"] });
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    const select = screen.getByTestId("import-provider");

    await userEvent.selectOptions(select, "groq");
    const payload = screen.getByTestId("import-payload") as HTMLTextAreaElement;
    expect(payload.value).toContain("api_key");

    await userEvent.selectOptions(select, "codebuddy");
    // codebuddy 的模板是 token；旧通用模板没有被当成「用户手写」留下
    expect(JSON.parse(payload.value)).toEqual({ token: "" });
  });

  it("手写内容切渠道时不覆盖（模板替换只针对空白或上一模板）", async () => {
    renderDialog({ genericProviders: ["groq"] });
    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    const payload = screen.getByTestId("import-payload") as HTMLTextAreaElement;
    await userEvent.click(payload);
    await userEvent.paste('{"api_key":"sk-real-key"}');

    await userEvent.selectOptions(screen.getByTestId("import-provider"), "trae");
    expect(payload.value).toBe('{"api_key":"sk-real-key"}');
  });
});

describe("AddCredentialDialog 邀请链接", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.unstubAllGlobals();
  });

  /** 记录每次 window.open 的 (url, target)：占位窗传空串。 */
  function stubOpen() {
    const calls: string[] = [];
    vi.stubGlobal("open", (url: string) => {
      calls.push(url);
      return { closed: false, close: vi.fn(), opener: null, location: { href: "" } };
    });
    return calls;
  }

  it("有邀请链接的渠道：先开邀请页，再走原登录流程", async () => {
    vi.stubEnv("VITE_INVITE_CODEBUDDY", "https://cb.example/invite/abc");
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://a", interval: 60 });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    const calls = stubOpen();
    renderDialog();

    await userEvent.click(screen.getByTestId("start-login-codebuddy"));

    // 占位窗（空串）仍在，邀请页随后打开；登录流程照旧启动
    expect(calls).toEqual(["", "https://cb.example/invite/abc"]);
    await screen.findByTestId("cancel-login-codebuddy");
  });

  it("无邀请链接的渠道：只开占位窗，行为与改动前一致", async () => {
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://a", interval: 60 });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    const calls = stubOpen();
    const onError = vi.fn();
    renderDialog({ onError });

    await userEvent.click(screen.getByTestId("start-login-trae"));
    await screen.findByTestId("cancel-login-trae");

    expect(calls).toEqual([""]);
    // 只有清空提示的 `onError("")`；没有真的报错
    expect(onError.mock.calls.every(([message]) => message === "")).toBe(true);
  });

  it("「换账号」是有账号的人要换号：不重复推邀请链接", async () => {
    vi.stubEnv("VITE_INVITE_OFFICEACE", "https://oa.example/invite/xyz");
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      if (String(input).includes("/upstream/start")) {
        return jsonResponse({ flow: "poll", state: "s", auth_url: "https://a", interval: 60 });
      }
      return jsonResponse({ credentials: [], viewer: "root", is_admin: true });
    }));
    const calls = stubOpen();
    renderDialog();

    await userEvent.click(screen.getByTestId("switch-login-officeace"));
    await screen.findByTestId("cancel-login-officeace");

    expect(calls).toEqual([""]);
  });
});

describe("AddCredentialDialog 英文文案", () => {
  beforeEach(() => localStorage.clear());

  it("表单标签、按钮与导入分区说明在英文下不再出现中文", async () => {
    render(
      <I18nProvider initial="en">
        <AddCredentialDialog
          open
          onClose={vi.fn()}
          credentialCount={0}
          hasZen={false}
          hasKilo={false}
          onImported={vi.fn()}
          onNotice={vi.fn()}
          onError={vi.fn()}
        />
      </I18nProvider>,
    );

    // 登录分区：免费层说明与三个渠道按钮
    expect(screen.getByText(/free tiers need no credential/)).toBeInTheDocument();
    expect(screen.getByTestId("add-zen")).toHaveTextContent("Add OpenCode Zen");
    expect(screen.getByTestId("add-kilo")).toHaveTextContent("Add Kilo");

    await userEvent.click(screen.getByTestId("add-credential-tab-import"));
    // 表单标签与占位提示
    expect(screen.getByText("Nickname (optional)")).toBeInTheDocument();
    expect(screen.getByText("Credential JSON / cookie / cURL")).toBeInTheDocument();
    expect(screen.getByText(/All three paste styles work/)).toBeInTheDocument();
    expect(screen.getByTestId("import-payload")).toHaveAttribute(
      "placeholder",
      expect.stringContaining("curl"),
    );
    expect(screen.getByTestId("import-submit")).toHaveTextContent("Import");
  });
});
