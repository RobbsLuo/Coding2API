import { useState } from "react";
import { ArrowRight, Boxes, ShieldCheck, TriangleAlert, Zap } from "lucide-react";
import { api, ApiError } from "../api/client";
import { BrandMark } from "../components/Sidebar";
import { useI18n, type MessageKey } from "../i18n";
import { Button, Input, Notice } from "../ui";

/** 左侧品牌区的三条卖点：说明这个网关到底解决什么。文案走 i18n 表。 */
const HIGHLIGHTS: { icon: typeof Boxes; title: MessageKey; text: MessageKey }[] = [
  {
    icon: Boxes,
    title: "login.highlightSchedule",
    text: "login.highlightScheduleText",
  },
  {
    icon: Zap,
    title: "login.highlightPick",
    text: "login.highlightPickText",
  },
  {
    icon: ShieldCheck,
    title: "login.highlightCreds",
    text: "login.highlightCredsText",
  },
];

export function LoginPage() {
  const { t } = useI18n();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setPending(true);
    setError(null);
    try {
      await api.login(username, password);
      // 会话由 Cookie 承载，刷新以让 App 的会话查询重新取值
      window.location.href = "/";
    } catch (caught) {
      const status = caught instanceof ApiError ? caught.status : 0;
      setError(status === 401 ? t("login.errorInvalid") : t("login.errorGeneric"));
      setPending(false);
    }
  };

  return (
    <div className="grid min-h-full lg:grid-cols-[1.1fr_1fr]">
      {/* 品牌区（桌面显示）：产品故事 + 卖点。
          构图：品牌标识贴顶、标题+卖点作为一组在剩余空间里居中、页脚贴底。
          原先 `justify-between` 把三块拉到上下两端，1440 下中间空出一大片，
          标题离视口中心很远。 */}
      <aside className="relative hidden flex-col overflow-hidden bg-[var(--surface-sunken)] p-10 lg:flex">
        {/* 细微网格纹理：控制台质感，不喧宾夺主（比正文低一档，避免抢注意力） */}
        <div
          aria-hidden
          className="pointer-events-none absolute inset-0 opacity-[0.35]"
          style={{
            backgroundImage:
              "radial-gradient(color-mix(in oklch, var(--primary) 22%, transparent) 1px, transparent 1px)",
            backgroundSize: "22px 22px",
          }}
        />
        <div className="relative flex items-center gap-2.5">
          <BrandMark className="size-9" />
          <span className="text-lg font-semibold tracking-tight">Coding2API</span>
        </div>
        <div className="relative flex flex-1 items-center py-8">
          <div className="w-full max-w-md space-y-6">
            <p className="text-2xl leading-snug font-semibold tracking-tight">
              {t("login.tagline")}
            </p>
            <ul className="space-y-5">
              {HIGHLIGHTS.map((item) => (
                <li key={item.title} className="flex gap-3">
                  <span className="mt-0.5 grid size-8 shrink-0 place-items-center rounded-lg bg-primary/10 text-primary">
                    <item.icon className="size-4" />
                  </span>
                  <div>
                    <div className="text-sm font-medium">{t(item.title)}</div>
                    <p className="text-xs leading-relaxed text-muted-foreground">{t(item.text)}</p>
                  </div>
                </li>
              ))}
            </ul>
          </div>
        </div>
        <p className="relative text-xs text-muted-foreground">
          {t("login.disclaimer")}
        </p>
      </aside>

      {/* 表单区 */}
      <div className="grid place-items-center px-6 py-12">
        <form onSubmit={submit} className="w-full max-w-sm">
          <div className="mb-8 text-center lg:text-left">
            <BrandMark className="mx-auto mb-3 size-11 rounded-xl lg:hidden" />
            <h1 className="text-2xl font-semibold tracking-tight">{t("login.title")}</h1>
            <p className="mt-1 text-sm text-muted-foreground">
              {t("login.subtitle")}
            </p>
          </div>

          <div className="space-y-4">
            <label className="block space-y-1.5">
              <span className="text-xs font-medium text-muted-foreground">{t("login.username")}</span>
              <Input
                value={username}
                autoComplete="username"
                placeholder="admin"
                data-testid="login-username"
                onChange={(event) => setUsername(event.target.value)}
              />
            </label>
            <label className="block space-y-1.5">
              <span className="text-xs font-medium text-muted-foreground">{t("login.password")}</span>
              <Input
                type="password"
                value={password}
                autoComplete="current-password"
                placeholder="••••••••"
                data-testid="login-password"
                onChange={(event) => setPassword(event.target.value)}
              />
            </label>
            {error && (
              <div data-testid="login-error" role="alert">
                <Notice tone="danger">
                  <span className="inline-flex items-center gap-1.5">
                    <TriangleAlert className="size-3.5" />
                    {error}
                  </span>
                </Notice>
              </div>
            )}
            <Button
              type="submit"
              variant="primary"
              disabled={pending}
              className="w-full gap-1.5"
            >
              {pending ? t("login.submitting") : t("login.submit")}
              {!pending && <ArrowRight className="size-4" />}
            </Button>
          </div>

          <p className="mt-6 text-center text-xs leading-relaxed text-muted-foreground lg:text-left">
            {t("login.footnote")}
          </p>
        </form>
      </div>
    </div>
  );
}
