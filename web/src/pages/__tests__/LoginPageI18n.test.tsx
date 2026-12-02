import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { LoginPage } from "../LoginPage";
import { I18nProvider } from "@/i18n";
import { jsonResponse, renderStandalone, userEvent } from "@/test-utils";

/** 英文用户主流程：登录页标题、字段、按钮与错误提示都必须是英文。 */
describe("LoginPage i18n", () => {
  it("英文下渲染英文标题、字段与按钮", () => {
    renderStandalone(
      <I18nProvider initial="en">
        <LoginPage />
      </I18nProvider>,
    );
    expect(screen.getByRole("heading", { name: "Sign in to the console" })).toBeInTheDocument();
    expect(screen.getByText("Username")).toBeInTheDocument();
    expect(screen.getByText("Password")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Sign in/ })).toBeInTheDocument();
  });

  it("英文下 401 错误提示为英文", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => jsonResponse({ error: "invalid credentials" }, 401)),
    );
    renderStandalone(
      <I18nProvider initial="en">
        <LoginPage />
      </I18nProvider>,
    );
    await userEvent.type(screen.getByTestId("login-username"), "root");
    await userEvent.type(screen.getByTestId("login-password"), "bad");
    await userEvent.click(screen.getByRole("button", { name: /Sign in/ }));
    await waitFor(() =>
      expect(screen.getByTestId("login-error")).toHaveTextContent("Wrong username or password"),
    );
    vi.unstubAllGlobals();
  });
});
