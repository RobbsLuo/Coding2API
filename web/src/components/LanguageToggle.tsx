import { useI18n } from "../i18n";
import { Button } from "../ui";

/** 中/英切换：写 localStorage 并让整棵 UI 重渲染（见 i18n 的 Provider）。
 *
 * 按钮上显示的是「切过去会得到什么」：中文界面显示 EN，英文界面显示 ZH。
 * 用语言代码而非「中文」二字——英文界面不该出现汉字。
 */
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
      <span className="text-xs font-semibold">{lang === "zh" ? "EN" : "ZH"}</span>
    </Button>
  );
}
