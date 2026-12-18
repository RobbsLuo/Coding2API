import { render, screen } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it } from "vitest";
import { userEvent } from "@/test-utils";
import { ProviderBindingPicker } from "../apikeys/binding";

/** 受控包装：把 onChange 的结果回写 value，模拟真实表单使用方式。 */
function Harness({
  initial = "",
  providers = ["groq"],
}: {
  initial?: string;
  providers?: readonly string[];
}) {
  const [value, setValue] = useState(initial);
  return (
    <div>
      <ProviderBindingPicker
        value={value}
        onChange={setValue}
        providers={providers}
        idPrefix="b"
      />
      <output data-testid="b-value">{value}</output>
    </div>
  );
}

const stored = () => screen.getByTestId("b-value").textContent ?? "";

describe("ProviderBindingPicker（渠道绑定多选）", () => {
  it("默认不勾选 = 自动（空串）；勾选渠道后仅提交该渠道", async () => {
    render(<Harness />);
    expect(stored()).toBe("");
    expect(screen.getByTestId("b-codebuddy")).not.toBeChecked();

    await userEvent.click(screen.getByTestId("b-codebuddy"));
    expect(stored()).toBe("codebuddy");
    expect(screen.getByTestId("b-codebuddy")).toBeChecked();

    // 再勾一个 → 逗号列表；按勾选顺序追加末尾
    await userEvent.click(screen.getByTestId("b-trae"));
    expect(stored()).toBe("codebuddy,trae");

    // 取消一个 → 剩一个
    await userEvent.click(screen.getByTestId("b-codebuddy"));
    expect(stored()).toBe("trae");

    // 取消最后一个 → 回到自动（空串）
    await userEvent.click(screen.getByTestId("b-trae"));
    expect(stored()).toBe("");
  });

  it("全选 = 列出全部渠道；清空 = 自动", async () => {
    render(<Harness />);
    await userEvent.click(screen.getByTestId("b-select-all"));
    const all = stored().split(",");
    expect(all).toContain("codebuddy");
    expect(all).toContain("trae");
    expect(all).toContain("groq");
    expect(screen.getByTestId("b-groq")).toBeChecked();

    await userEvent.click(screen.getByTestId("b-clear"));
    expect(stored()).toBe("");
    expect(screen.getByTestId("b-groq")).not.toBeChecked();
  });

  it("已有自定义顺序的绑定：勾选新项追加末尾，取消只移除该项", async () => {
    render(<Harness initial="trae,codebuddy" />);
    await userEvent.click(screen.getByTestId("b-groq"));
    expect(stored()).toBe("trae,codebuddy,groq");
    await userEvent.click(screen.getByTestId("b-codebuddy"));
    expect(stored()).toBe("trae,groq");
    await userEvent.click(screen.getByTestId("b-select-all"));
    const all = stored().split(",");
    expect(all.slice(0, 2)).toEqual(["trae", "groq"]);
    expect(new Set(all).size).toBe(all.length);
    expect(all).toContain("codebuddy");
  });

  it("已有绑定回显为对应勾选", () => {
    render(<Harness initial="trae,groq" />);
    expect(screen.getByTestId("b-trae")).toBeChecked();
    expect(screen.getByTestId("b-groq")).toBeChecked();
    expect(screen.getByTestId("b-codebuddy")).not.toBeChecked();
  });

  it("后端下发的动态通用实例也会渲染为选项并可勾选", async () => {
    // 动态实例不在 PROVIDER_ORDER 内置清单里，由后端 providers 末位追加
    render(<Harness providers={["groq", "generic-acme"]} />);
    const dynamic = screen.getByTestId("b-generic-acme");
    expect(dynamic).not.toBeChecked();

    await userEvent.click(dynamic);
    expect(stored()).toBe("generic-acme");
    expect(screen.getByTestId("b-generic-acme")).toBeChecked();
  });

  it("大写/带空白的绑定文本回显为已勾选（大小写归一）", () => {
    render(<Harness initial="  GROQ " providers={["groq"]} />);
    expect(screen.getByTestId("b-groq")).toBeChecked();
    expect(stored()).toBe("  GROQ ");
  });
});
