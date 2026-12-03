import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

/**
 * 英文语言下的「无中文残留」回归护栏。
 *
 * 侧栏 / 顶栏 / 按钮 / 表单校验 / 弹窗 / 错误提示等界面文案必须经 `tr()`（静态串）或 `trText()`（含插值的
 * 动态串）取词，否则切到英文仍是中文。这里直接扫源码：剥掉注释与 `tr("…")` /
 * `trText(…` 里的 msgid 后，不允许再出现中日韩字符。
 *
 * 允许保留的中文：注释、`tr/trText` 的中文 msgid（英文译文在 i18n/text.ts）。
 */
const FILES = [
  "api/apiKeys.ts",
  "api/client.ts",
  "api/credentialTimeline.ts",
  "api/display.ts",
  "api/keyQuota.ts",
  "api/modelExtras.ts",
  "api/providers.ts",
  "api/statsErrors.ts",
  "api/types.ts",
  "components/AddCredentialDialog.tsx",
  "components/BatchImportDialog.tsx",
  "components/ChangePasswordDialog.tsx",
  "components/CredentialLimitsDialog.tsx",
  "components/CredentialLoginSecretDialog.tsx",
  "components/CredentialTagsDialog.tsx",
  "components/CredentialTimeline.tsx",
  "components/CredentialWebCookieDialog.tsx",
  "components/CredentialWeightDialog.tsx",
  "components/ErrorBoundary.tsx",
  "components/FirstRunWizard.tsx",
  "components/LanguageToggle.tsx",
  "components/LatencyChart.tsx",
  "components/ModelPicker.tsx",
  "components/Pagination.tsx",
  "components/PoolOverview.tsx",
  "components/UsageChart.tsx",
  "lib/credentialImport.ts",
  "lib/navBadges.ts",
  "lib/playgroundParams.ts",
  "pages/ActivatePage.tsx",
  "pages/AlertsPage.tsx",
  "pages/ApiKeysPage.tsx",
  "pages/AuditPage.tsx",
  "pages/BackupsPage.tsx",
  "pages/BillingPage.tsx",
  "pages/LogsPage.tsx",
  "pages/ModelCatalogPage.tsx",
  "pages/PlaygroundPage.tsx",
  "pages/SettingsPage.tsx",
  "pages/StatsPage.tsx",
  "pages/UpstreamStatusPage.tsx",
  "pages/UsersPage.tsx",
  "pages/apikeys/KeyRow.tsx",
  "pages/apikeys/ccSwitch.tsx",
  "pages/apikeys/clientEntry.tsx",
  "pages/apikeys/meta.ts",
  "pages/apikeys/quota.tsx",
  "pages/apikeys/shared.tsx",
  "pages/credentials/actions.tsx",
  "pages/credentials/cells.tsx",
  "pages/credentials/drawers.tsx",
  "pages/credentials/groupHeader.tsx",
  "pages/stats/AuxCharts.tsx",
  "pages/stats/EventsPanel.tsx",
  "pages/stats/FailurePanel.tsx",
  "pages/stats/GroupStatsPanel.tsx",
  "pages/stats/PrivacyNotice.tsx",
  "pages/stats/StatsFilters.tsx",
  "pages/stats/StatsOverviewCards.tsx",
  "pages/stats/TrendChartPanel.tsx",
  "pages/stats/cells.tsx",
  "pages/stats/compression.ts",
  "pages/stats/constants.tsx",
];

const CJK = /[\u4e00-\u9fff]/;

/**
 * 把 `tr(...)` / `trText(...)` 的实参整段抹掉（括号配对、跳过字符串与模板字面量），
 * 再剥掉块注释与行注释——剩下的中文就是「会原样渲染到界面」的硬编码。
 */
function stripCalls(source: string): string {
  const OPEN: Record<string, string> = { "(": ")", "[": "]", "{": "}" };
  let out = "";
  let i = 0;
  while (i < source.length) {
    const rest = source.slice(i);
    const call = /\b(tr|trText)\(/.exec(rest);
    if (!call) {
      out += rest;
      break;
    }
    const start = i + call.index;
    out += source.slice(i, start) + call[1] + "()";
    let j = start + call[0].length;
    let depth = 1;
    while (j < source.length && depth > 0) {
      const ch = source[j];
      if (ch === '"' || ch === "'" || ch === "`") {
        j += 1;
        while (j < source.length && source[j] !== ch) j += source[j] === "\\" ? 2 : 1;
      } else if (OPEN[ch]) {
        depth += 1;
      } else if (ch === ")" || ch === "]" || ch === "}") {
        depth -= 1;
      }
      j += 1;
    }
    i = j;
  }
  return out;
}

function stripTranslated(source: string): string {
  return stripCalls(source)
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .split("\n")
    .filter((line) => !line.trim().startsWith("//"))
    // 行尾注释同样是「不渲染」的：只认空白之后的 `//`，别把 `https://` 当注释切掉。
    .map((line) => line.replace(/(^|\s)\/\/.*$/, ""))
    .join("\n");
}

describe("界面文案英文无中文残留", () => {
  for (const file of FILES) {
    it(`${file} 的界面文案均经 tr / trText 取词`, () => {
      const source = readFileSync(join(process.cwd(), "src", file), "utf8");
      const leftover = stripTranslated(source)
        .split("\n")
        .map((line, index) => ({ line: line.trim(), index: index + 1 }))
        .filter(({ line }) => CJK.test(line));
      expect(leftover).toEqual([]);
    });
  }
});
