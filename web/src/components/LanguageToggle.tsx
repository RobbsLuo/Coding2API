import { useI18n } from "../i18n";
import { Button } from "../ui";

/** 中/英切换：写 localStorage 并让整棵 UI 重渲染（见 i18n 的 Provider）。 */
export function LanguageToggle() {
  const { lang, setLang, t } = useI18n();
  const next = lang === "zh" ? "en" : "zh";
  return (
    <Button
      size="icon"
      variant="ghost"
      onClick={() => setLang(next)}
      aria-label={t("layout.langToggle")}
      title={t("layout.langToggle")}
    >
      <span className="text-xs font-semibold">{lang === "zh" ? "EN" : "中"}</span>
    </Button>
  );
}
