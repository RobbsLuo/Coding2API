import { Play, RotateCcw, Save, SlidersHorizontal } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import { api } from "../api/client";
import { formatAgo, formatDuration, taskReportLabel } from "../api/display";
import { errorText } from "../lib/errors";
import { cn } from "@/lib/utils";
import { useQueryClient, useRunTask, useSettings, useTasks } from "../api/hooks";
import { useSessionContext } from "../Layout";
import type { RuntimeSetting, TaskBackgroundFailure, TaskRunResult, TaskStatus } from "../api/types";
import { PageHeader } from "../components/PageHeader";
import { PageSkeleton } from "../components/PageSkeleton";
import { ProviderSettingsPanel } from "../components/ProviderSettingsPanel";
import { Badge, Button, Card, EmptyState, Field, Input, Notice, Panel, QueryErrorState, Select, Tabs } from "../ui";
import { tr } from "../i18n";

/** 网关卡在 tabs 里的值：加前缀避免与任务 key 撞车（如任务与分组同名）。 */
const groupTabValue = (key: string) => `gateway-${key}`;

/** 兜底 tab：归属对不上（task 指向未装配任务、后端留空 group）的项都进这里。 */
const OTHER_TAB = "settings-other";

/** tab 文案：去掉任务名里的括号补充（如「模型目录刷新（OpenRouter）」），
 * 十几个 tab 排一行时它会把行撑爆、挤得每个标签折行；完整名仍在卡片标题与告警里。 */
function tabLabel(name: string): string {
  return name.replace(/（[^）]*）/g, "").trim() || name;
}

/** 个别仍偏长的任务名在 tab 上用简称（显示用，不影响卡片标题/告警/接口字段）。 */
const TAB_SHORT_NAMES: Record<string, string> = {
  model_catalog: tr("渠道模型刷新"),
};

/** tab 文案：优先显式简称，其次去掉括号补充，最后回落到原任务名。 */
function tabText(task: { key: string; name: string }): string {
  return tr(TAB_SHORT_NAMES[task.key] ?? tabLabel(task.name));
}

/** 前端只做「文本 → 待提交标量」的粗转；范围/组合校验以后端为准。 */
function toInputValue(setting: RuntimeSetting): string {
  return String(setting.value);
}

function toSubmitValue(setting: RuntimeSetting, raw: string): unknown {
  if (setting.kind === "bool") return raw === "true";
  if (setting.kind === "int") return Number.parseInt(raw, 10);
  if (setting.kind === "float") return Number.parseFloat(raw);
  return raw;
}

/** 提交前的基本校验：拦住空值与非数字，避免把 NaN 发往后端。 */
function isSubmittable(setting: RuntimeSetting, raw: string): boolean {
  if (setting.kind === "str") return raw.trim() !== "";
  if (setting.kind === "bool") return raw === "true" || raw === "false";
  const parsed = Number(raw);
  return raw.trim() !== "" && Number.isFinite(parsed);
}

/** 一行配置：左侧文案 + 输入控件 + 来源标记，右侧恢复默认。 */
function SettingRow({
  setting,
  draft,
  onChange,
  onReset,
  disabled,
}: {
  setting: RuntimeSetting;
  draft: string;
  onChange: (value: string) => void;
  onReset: () => void;
  disabled: boolean;
}) {
  const dirty = draft !== toInputValue(setting);
  return (
    <div
      className="border-b border-border py-4 last:border-b-0"
      data-testid={`setting-${setting.key}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-sm font-medium">{setting.label}</span>
            <span data-testid={`source-${setting.key}`}>
              <Badge tone={setting.overridden ? "accent" : "muted"}>
                {setting.overridden ? tr("DB 覆盖") : tr("来自 .env")}
              </Badge>
            </span>
            <code className="text-xs text-muted-foreground">{setting.env_name}</code>
          </div>
          <p className="mt-1 text-xs text-muted-foreground">{setting.description}</p>
        </div>
        <div className="flex items-end gap-2 max-sm:w-full">
          <div className="w-44 max-sm:min-w-0 max-sm:flex-1">
            {/* 输入控件的可读名称：Field 的 label 未与控件 id 关联，读屏拿不到「生效值」属于哪一项 */}
            <Field label={tr("{0} 生效值", [setting.label])} htmlFor={`input-${setting.key}`}>
              {setting.kind === "bool" ? (
                <Select
                  id={`input-${setting.key}`}
                  value={draft}
                  disabled={disabled}
                  data-testid={`input-${setting.key}`}
                  onChange={(event) => onChange(event.target.value)}
                >
                  <option value="true">{tr("开启")}</option>
                  <option value="false">{tr("关闭")}</option>
                </Select>
              ) : (
                <Input
                  id={`input-${setting.key}`}
                  value={draft}
                  disabled={disabled}
                  data-testid={`input-${setting.key}`}
                  onChange={(event) => onChange(event.target.value)}
                />
              )}
            </Field>
          </div>
          <Button
            size="sm"
            variant="ghost"
            disabled={disabled || !setting.overridden}
            data-testid={`reset-${setting.key}`}
            onClick={onReset}
          >
            <RotateCcw className="mr-1 size-3.5" />{tr("恢复默认")}</Button>
        </div>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
        <span data-testid={`default-${setting.key}`}>{tr(".env 默认：")}{String(setting.default)}
        </span>
        {dirty && <span className="text-warn">{tr("未保存的修改")}</span>}
      </div>
    </div>
  );
}

/**
 * 一个后台任务卡片：运行态在上，该任务的可热更配置在下。
 *
 * 归属关系由后端下发（`RuntimeSetting.task`），前端不硬编码 key 列表——
 * 后端加任务/改归属不需要动这里。
 *
 * 「立即运行」按钮只在卡片处于前台 tab 时存在；运行中禁用并按 `task.running`
 * （后端下发的「此刻有一轮在跑」）显示，避免连点打多轮上游。
 */
function TaskCard({
  task,
  serverTime,
  rows,
  running,
  result,
  onRun,
}: {
  task: TaskStatus;
  serverTime: number;
  rows: ReactNode[];
  running: boolean;
  result: TaskRunResult | null;
  onRun: () => void;
}) {
  const tone = task.last_error ? "danger" : task.last_ok ? "ok" : "muted";
  const stateLabel = !task.enabled
    ? tr("已关闭")
    : task.last_error
      ? tr("上次失败")
      : task.last_ok
        ? tr("正常")
        : tr("尚未执行");
  // 结果文案：区分「跑了」「没排上（已在跑）」「跑了但 no-op（被开关跳过）」。
  // 三种都叫「已运行」就是在谎报——尤其第三种，任务其实一步没动。
  const resultText = result
    ? result.busy
      ? tr("该任务正在运行，本次未重复触发")
      : result.ran
        ? result.last_ok === false
          ? tr("已运行，但本轮失败：{0}", [result.last_error ?? tr("未知原因")])
          : result.last_report
          ? tr("已运行一轮：{0}", [taskReportLabel(result.last_report)])
          : tr("已运行一轮")
        : tr("本轮未执行（任务已关闭或未到执行条件）")
    : null;
  return (
    <Card
      className="mb-3 gap-0 p-4 last:mb-0"
      data-testid={`task-${task.key}`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">{tr(task.name)}</span>
        <Badge tone={task.enabled ? tone : "muted"}>{stateLabel}</Badge>
        <span
          className="text-xs text-muted-foreground"
          data-testid={`task-interval-${task.key}`}
        >{tr("周期")}{" "}{formatDuration(task.interval_seconds)}
        </span>
        <span
          className="text-xs text-muted-foreground"
          data-testid={`task-last-${task.key}`}
        >
          {task.last_finished_at
            ? tr("上次执行 {0}", [formatAgo(task.last_finished_at, serverTime)])
            : tr("本进程内尚未执行")}
        </span>
        {task.runs > 0 && (
          <span className="text-xs text-muted-foreground">{tr("已跑")}{" "}{task.runs}{" "}{tr("轮")}</span>
        )}
        <Button
          size="sm"
          variant="default"
          className="ml-auto"
          data-testid={`task-run-${task.key}`}
          // 关着的任务点了也是 no-op（后端会如实回 ran=false），直接禁用比
          // 「点了没反应」更诚实；运行中禁用则防连点。
          disabled={running || task.running || !task.enabled}
          title={!task.enabled ? tr("任务已关闭，先打开对应开关") : undefined}
          onClick={onRun}
        >
          <Play className="mr-1 size-3" />
          {task.running ? tr("运行中…") : tr("立即运行")}
        </Button>
      </div>
      <p className="mt-1 text-xs text-muted-foreground">{task.description}</p>
      {resultText && (
        <p
          className={`mt-1 text-xs ${result?.ran && result.last_ok === false ? "text-destructive" : "text-muted-foreground"}`}
          data-testid={`task-run-result-${task.key}`}
          role="status"
        >
          {resultText}
        </p>
      )}
      {task.last_error && (
        <p className="mt-1 text-xs text-destructive" data-testid={`task-error-${task.key}`}>{tr("最近失败：")}{task.last_error}
        </p>
      )}
      {task.last_report && (
        <p className="mt-1 text-xs text-muted-foreground" data-testid={`task-report-${task.key}`}>{tr("最近结果：")}{taskReportLabel(task.last_report)}
        </p>
      )}
      {rows.length > 0 ? (
        <div className="mt-2">{rows}</div>
      ) : (
        <p className="mt-2 text-xs text-muted-foreground" data-testid={`task-noconfig-${task.key}`}>{tr("无可热更配置（周期固定，见上方说明）。")}</p>
      )}
    </Card>
  );
}

/** 聚合区块一次最多列几条：再长就淹没运行态，剩下的用「另有 N 项」兜住。 */
const FAILURE_ROW_LIMIT = 10;

/**
 * 失败条目的一行文案：任务名 · 凭证前缀 · 错误类别。
 *
 * 聚合条目只带任务 **key**（后端下发的 `name` 在告警 detail 里，不在 entries()），
 * 所以任务名按同响应的 `tasks[].name` 反查——那份文案后端已按语言本地化，
 * 反查不到（任务已卸载）时回落到 key，宁可露出内部键也不显示空白。
 */
function failureLabel(row: TaskBackgroundFailure, names: Record<string, string>): string {
  const who = row.credential ? tr("凭证 {0}", [row.credential]) : tr("凭证池");
  return `${names[row.task] ?? row.task} · ${who} · ${row.kind}`;
}

/**
 * 后台失败聚合（COD-145 下发字段的前端消费点）。
 *
 * 运行态只说「哪一轮挂了」，这块说「哪个任务 / 哪个凭证 / 哪类错误失败了几次」——
 * 阈值以下（count 1~2、还没升级成 alert_events 告警）只有这里看得见。
 * 按 count 降序、同 count 按文案字典序；空数组或字段缺失时整块不渲染。
 */
function BackgroundFailures({ rows, names }: {
  rows: TaskBackgroundFailure[];
  names: Record<string, string>;
}) {
  const sorted = useMemo(
    () => [...rows].sort((a, b) =>
      b.count - a.count || failureLabel(a, names).localeCompare(failureLabel(b, names))),
    [rows, names],
  );
  if (sorted.length === 0) return null;
  const visible = sorted.slice(0, FAILURE_ROW_LIMIT);
  const hidden = sorted.length - visible.length;
  const total = sorted.reduce((sum, row) => sum + row.count, 0);
  return (
    <Card className="mb-3 gap-0 p-4" data-testid="background-failures">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">{tr("后台失败聚合")}</span>
        <Badge tone="danger">{tr("{0} 项 / {1} 次", [sorted.length, total])}</Badge>
      </div>
      <p className="mt-1 text-xs text-muted-foreground">
        {tr("窗口内按「任务 / 凭证 / 错误类别」聚合；已达阈值的会升级为告警。")}
      </p>
      <ul className="mt-2 space-y-1">
        {visible.map((row) => (
          <li
            key={`${row.task}|${row.credential}|${row.kind}`}
            className="flex flex-wrap items-baseline gap-2 text-xs"
            data-testid={`background-failure-${row.task}-${row.kind}`}
          >
            <span className="text-foreground">{failureLabel(row, names)}</span>
            <span className="text-destructive">{tr("失败 {0} 次", [row.count])}</span>
            {row.alerting && <Badge tone="warn">{tr("告警中")}</Badge>}
            {row.hint && <span className="text-muted-foreground">{row.hint}</span>}
          </li>
        ))}
      </ul>
      {hidden > 0 && (
        <p className="mt-1 text-xs text-muted-foreground" data-testid="background-failures-more">
          {tr("另有 {0} 项", [hidden])}
        </p>
      )}
    </Card>
  );
}

/** 二级切换：下划线 tab。容器只有底部一条线，与一级分段胶囊、三级小 chip 拉开层级。 */
function GroupTabs({
  value,
  options,
  onChange,
  testId,
  panelId,
}: {
  value: string;
  options: { value: string; label: string }[];
  onChange: (value: string) => void;
  testId: string;
  /** 这些 tab 共同控制的面板 id（同一块内容，用激活项标注） */
  panelId: string;
}) {
  return (
    <div
      role="tablist"
      data-testid={testId}
      className="flex max-w-full flex-wrap gap-x-1 border-b border-border"
    >
      {options.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            id={`${testId}-tab-${option.value}`}
            role="tab"
            type="button"
            aria-selected={active}
            aria-controls={panelId}
            data-testid={`${testId}-${option.value}`}
            onClick={() => onChange(option.value)}
            className={cn(
              "-mb-px shrink-0 rounded-t-sm border-b-2 px-3 py-2 text-sm font-medium whitespace-nowrap transition-colors focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none",
              active
                ? "border-primary text-foreground"
                : "border-transparent text-muted-foreground hover:text-foreground",
            )}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

/** 三级切换：小 chip，尺寸小于上面两级，激活用浅品牌底。 */
function ChipTabs({
  value,
  options,
  onChange,
  testId,
  panelId,
}: {
  value: string;
  options: { value: string; label: string }[];
  onChange: (value: string) => void;
  testId: string;
  /** 这些 tab 共同控制的面板 id（同一块内容，用激活项标注） */
  panelId: string;
}) {
  return (
    <div role="tablist" data-testid={testId} className="flex max-w-full flex-wrap gap-1">
      {options.map((option) => {
        const active = option.value === value;
        return (
          <button
            key={option.value}
            id={`${testId}-tab-${option.value}`}
            role="tab"
            type="button"
            aria-selected={active}
            aria-controls={panelId}
            data-testid={`${testId}-${option.value}`}
            onClick={() => onChange(option.value)}
            className={cn(
              "shrink-0 rounded-md px-2 py-1 text-xs font-medium whitespace-nowrap transition-colors focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none",
              active
                ? "bg-primary/10 text-primary-ink"
                : "text-muted-foreground hover:bg-muted hover:text-foreground",
            )}
          >
            {option.label}
          </button>
        );
      })}
    </div>
  );
}

export function SettingsPage() {
  const session = useSessionContext();
  const { data, isLoading, isError, error: settingsError, refetch } =
    useSettings(session.username);
  const tasksQuery = useTasks(session.username);
  const runTask = useRunTask(session.username);
  const client = useQueryClient();
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // 两级 tab 的选择：一级（任务 / 配置 / 渠道）→ 二级（任务业务分组或网关卡组）→ 任务。
  // 三个 key 分开存：切走再切回时各自的二级选择还在。
  const [section, setSection] = useState<"tasks" | "gateway" | "providers">("tasks");
  const [taskGroupKey, setTaskGroupKey] = useState<string | null>(null);
  const [gatewayGroupKey, setGatewayGroupKey] = useState<string | null>(null);
  const [taskKey, setTaskKey] = useState<string | null>(null);
  // 手动触发：正在跑的 key + 最近一次结果（按 key 存，切 tab 回来还在）
  const [runningKey, setRunningKey] = useState<string | null>(null);
  const [runResults, setRunResults] = useState<Record<string, TaskRunResult>>({});
  const [runError, setRunError] = useState<{ key: string; text: string } | null>(null);

  const settings = useMemo(() => data?.settings ?? [], [data]);
  // 有独立渠道页的 provider（旧后端可能不下发：缺省空数组，整块隐藏）。
  const providerIds = useMemo(() => data?.provider_pages ?? [], [data]);
  const tasks = useMemo(() => tasksQuery.data?.tasks ?? [], [tasksQuery.data]);
  // 旧后端可能不下发该字段：缺省成空数组，整块隐藏而不是渲染空面板。
  const backgroundFailures = useMemo(
    () => tasksQuery.data?.background_failures ?? [],
    [tasksQuery.data],
  );
  // 聚合条目只给任务 key：名称按同响应的 tasks[].name 反查（后端已本地化）。
  const taskNames = useMemo(
    () => Object.fromEntries(tasks.map((task) => [task.key, task.name])),
    [tasks],
  );
  const serverTime = tasksQuery.data?.server_time ?? Date.now() / 1000;

  // 服务端刷新后，未保存的草稿要保留；已被保存的项则回到服务端值。
  useEffect(() => {
    setDrafts((previous) => {
      const next: Record<string, string> = {};
      for (const setting of settings) {
        next[setting.key] = previous[setting.key] ?? toInputValue(setting);
      }
      return next;
    });
  }, [settings]);

  const dirty = settings.filter(
    (setting) => drafts[setting.key] !== undefined && drafts[setting.key] !== toInputValue(setting),
  );
  const invalid = dirty.filter((setting) => !isSubmittable(setting, drafts[setting.key]));

  // 两级 tab：一级「后台任务 / 网关配置」；任务按后端下发的业务分组
  // （TASK_GROUPS）二级切换、组内每个任务一个 tab；配置按网关卡组二级切换。
  // 归属对不上的配置项落进「其他」，绝不吞掉配置。
  const groups = useMemo(() => data?.groups ?? [], [data]);
  const taskGroups = useMemo(() => tasksQuery.data?.groups ?? [], [tasksQuery.data]);
  const taskKeys = new Set(tasks.map((task) => task.key));
  const assignTab = (setting: RuntimeSetting) => {
    if (setting.task && taskKeys.has(setting.task)) return setting.task;
    if (groups.some((group) => group.value === setting.group)) {
      return groupTabValue(setting.group as string);
    }
    return OTHER_TAB;
  };

  // 后端下发的中文分组 / 任务名在英文界面按源串查表翻译，未命中则原样透传
  // （见 i18n/text.ts 的 TEXT_EN）。
  const taskGroupOptions = taskGroups
    .filter((group) => tasks.some((task) => task.group === group.value))
    .map((group) => ({ value: group.value, label: tr(group.label) }));
  const gatewayGroupOptions = groups
    // 只列出「确实有配置项」的组，避免点开是空页
    .filter((group) => settings.some((s) => assignTab(s) === groupTabValue(group.value)))
    .map((group) => ({ value: groupTabValue(group.value), label: tr(group.label) }));
  if (settings.some((setting) => assignTab(setting) === OTHER_TAB)) {
    gatewayGroupOptions.push({ value: OTHER_TAB, label: tr("其他") });
  }

  // 一级 tab 的可用性：任务 / 网关 / 渠道，各自有内容才出现。
  // 只有一块时直接落到它，不摆一排只有一个选项的 tab。
  const sectionOrder = ["tasks", "gateway", "providers"] as const;
  type Section = (typeof sectionOrder)[number];
  const sectionAvailable: Record<Section, boolean> = {
    tasks: taskGroupOptions.length > 0,
    gateway: gatewayGroupOptions.length > 0,
    providers: providerIds.length > 0,
  };
  const availableSections = sectionOrder.filter((value) => sectionAvailable[value]);
  const hasSections = availableSections.length > 1;
  const activeSection: Section = availableSections.includes(section)
    ? section
    : (availableSections[0] ?? "tasks");
  const sectionOptions = sectionOrder
    .filter((value) => sectionAvailable[value])
    .map((value) => ({
      value,
      label:
        value === "tasks" ? tr("后台任务") : value === "gateway" ? tr("网关配置") : tr("渠道配置"),
    }));

  const activeTaskGroup =
    taskGroupKey && taskGroupOptions.some((option) => option.value === taskGroupKey)
      ? taskGroupKey
      : taskGroupOptions[0]?.value;
  const taskGroupTasks = tasks.filter((task) => task.group === activeTaskGroup);
  const activeTask =
    taskGroupTasks.find((task) => task.key === taskKey) ?? taskGroupTasks[0];

  const activeGatewayGroup =
    gatewayGroupKey && gatewayGroupOptions.some((option) => option.value === gatewayGroupKey)
      ? gatewayGroupKey
      : gatewayGroupOptions[0]?.value;
  const activeRows =
    activeSection === "tasks" && activeTask
      ? settings.filter((setting) => setting.task === activeTask.key)
      : settings.filter((setting) => assignTab(setting) === activeGatewayGroup);

  const refresh = () => client.invalidateQueries({ queryKey: ["admin"] });

  const save = async () => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const values: Record<string, unknown> = {};
      for (const setting of dirty) {
        values[setting.key] = toSubmitValue(setting, drafts[setting.key]);
      }
      await api.updateSettings(values);
      setNotice(tr("已保存 {0} 项，立即生效（DB 覆盖 .env）。", [dirty.length]));
      setDrafts({});
      await refresh();
      // 黑名单/默认模型改了要立刻反映到 Playground：那里自带列表缓存
      // （queryKey ["playground-models"]，TTL 内不会重取），不失效会显示旧列表。
      await client.invalidateQueries({ queryKey: ["playground-models"] });
    } catch (caught) {
      setError(errorText(caught, tr("保存失败，请稍后重试。")));
    } finally {
      setBusy(false);
    }
  };

  const reset = async (setting: RuntimeSetting) => {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await api.updateSettings({ [setting.key]: null });
      setNotice(tr("「{0}」已恢复 .env 默认值。", [setting.label]));
      // 只丢这一项的草稿：其它 tab 里未保存的修改不能因为「恢复默认」被静默丢弃。
      setDrafts((previous) => {
        const next = { ...previous };
        delete next[setting.key];
        return next;
      });
      await refresh();
    } catch (caught) {
      setError(errorText(caught, tr("恢复失败，请稍后重试。")));
    } finally {
      setBusy(false);
    }
  };

  const renderSetting = (setting: RuntimeSetting) => (
    <SettingRow
      key={setting.key}
      setting={setting}
      draft={drafts[setting.key] ?? toInputValue(setting)}
      disabled={busy}
      onChange={(value) => setDrafts((previous) => ({ ...previous, [setting.key]: value }))}
      onReset={() => void reset(setting)}
    />
  );

  // 卡片内分节（后端下发 `section`）：19 项平铺一列太长，按「基础与迟滞 /
  // 规则阈值 …」切段；没有 section 的配置项照旧直排，不插空标题。
  const renderSettings = (rows: RuntimeSetting[]) => {
    const nodes: ReactNode[] = [];
    let current: string | null = null;
    for (const setting of rows) {
      if (setting.section && setting.section !== current) {
        nodes.push(
          <h4
            key={`section-${setting.key}`}
            className="mt-4 border-b border-border/70 pb-1 text-xs font-semibold tracking-wide text-muted-foreground first:mt-0"
            data-testid={`setting-section-${setting.key}`}
          >
            {setting.section}
          </h4>,
        );
      }
      current = setting.section;
      nodes.push(renderSetting(setting));
    }
    return nodes;
  };

  const triggerRun = async (key: string) => {
    setRunningKey(key);
    setRunError(null);
    try {
      const result = await runTask.mutateAsync(key);
      setRunResults((previous) => ({ ...previous, [key]: result }));
    } catch (caught) {
      setRunError({ key, text: errorText(caught, tr("触发失败，请稍后重试。")) });
    } finally {
      setRunningKey(null);
    }
  };

  return (
    <div className="space-y-6" data-testid="settings-page">
      <PageHeader
        eyebrow={tr("管理")}
        title={tr("任务与配置")}
        description={tr("后台任务的运行情况、周期与开关；改的值存进数据库并立即生效，无需重启。")}
        icon={<SlidersHorizontal className="size-5" />}
      />

      <Notice tone="warn">{tr("覆盖优先级：")}<strong>{tr("数据库覆盖值 > .env")}</strong>{tr("。直接改 .env 对已覆盖的项无效—— 请先在此「恢复默认」，或直接改本页的值。启动期项（密钥、端口、数据目录、上游白名单） 不在本页，改它们必须重启。")}</Notice>

      <Panel
        title={activeSection === "providers"
          ? tr("渠道配置")
          : tr("可热更配置（{0}）", [settings.length])}
        action={activeSection === "providers" ? undefined : (
          <div className="flex items-center gap-2">
            <span className="text-xs text-muted-foreground" data-testid="dirty-count">
              {dirty.length ? tr("{0} 项待保存", [dirty.length]) : tr("无改动")}
            </span>
            <Button
              size="sm"
              variant="primary"
              disabled={busy || dirty.length === 0 || invalid.length > 0}
              data-testid="save-settings"
              onClick={() => void save()}
            >
              <Save className="mr-1 size-3.5" />{tr("保存")}</Button>
          </div>
        )}
      >
        {hasSections && (
          <div className="mb-3">
            <Tabs
              value={activeSection}
              options={sectionOptions}
              onChange={(value) => setSection(value as Section)}
              testId="settings-sections"
              compact
            />
          </div>
        )}
        {activeSection === "providers" ? (
          <ProviderSettingsPanel username={session.username} providerIds={providerIds} />
        ) : (
        <>
        {error && (
          <div className="mb-3" data-testid="settings-error" role="alert">
            <Notice tone="danger">{error}</Notice>
          </div>
        )}
        {notice && (
          <div className="mb-3" data-testid="settings-notice" role="status">
            <Notice tone="ok">{notice}</Notice>
          </div>
        )}
        {invalid.length > 0 && (
          <div className="mb-3" data-testid="settings-invalid" role="alert">
            <Notice tone="danger">{tr("有")}{" "}{invalid.length}{" "}{tr("项填写不合法（不能为空或非数字），请先修正。")}</Notice>
          </div>
        )}
        {isLoading ? (
          <PageSkeleton variant="table" rows={5} />
        ) : isError ? (
          <QueryErrorState
            title={tr("运行时配置加载失败")}
            description={errorText(settingsError, tr("拿不到运行时配置，请稍后重试。"))}
            onRetry={() => void refetch()}
            data-testid="settings-error-state"
          />
        ) : settings.length === 0 ? (
          <EmptyState
            icon={<SlidersHorizontal className="size-5" />}
            title={tr("没有可热更配置")}
            description={tr("当前没有可在线调整的配置。")}
            data-testid="no-settings"
          />
        ) : (
          <>
            {!tasksQuery.isLoading && tasks.length === 0 && (
              <p className="mb-4 text-xs text-muted-foreground" data-testid="no-tasks">{tr("拿不到任务运行态（调度尚未启动或接口不可用）；下面按配置项直接列出。")}</p>
            )}

            {tasksQuery.isLoading ? (
              <PageSkeleton variant="table" rows={4} />
            ) : (
              <>
                {activeSection === "tasks" ? (
                  <>
                    <div className="mb-3">
                      <GroupTabs
                        value={activeTaskGroup ?? ""}
                        options={taskGroupOptions}
                        onChange={setTaskGroupKey}
                        testId="settings-task-groups"
                        panelId="settings-task-groups-panel"
                      />
                    </div>

                    <div
                      role="tabpanel"
                      id="settings-task-groups-panel"
                      aria-labelledby={`settings-task-groups-tab-${activeTaskGroup ?? ""}`}
                    >
                      {/* 组内只有一个任务时不摆第三排 tab：一排只有一个选项只是噪音 */}
                      {taskGroupTasks.length > 1 && (
                        <div className="mb-3">
                          <ChipTabs
                            value={activeTask?.key ?? ""}
                            options={taskGroupTasks.map((task) => ({
                              value: task.key,
                              label: tabText(task),
                            }))}
                            onChange={setTaskKey}
                            testId="settings-task-tabs"
                            panelId="settings-task-tabs-panel"
                          />
                        </div>
                      )}

                      <div
                        // 只有一个任务时没有任务级 tab，就不挂 tabpanel 语义
                        role={taskGroupTasks.length > 1 ? "tabpanel" : undefined}
                        id={taskGroupTasks.length > 1 ? "settings-task-tabs-panel" : undefined}
                        aria-labelledby={taskGroupTasks.length > 1 && activeTask
                          ? `settings-task-tabs-tab-${activeTask.key}`
                          : undefined}
                      >
                        {activeTask ? (
                          <>
                            <TaskCard
                              task={activeTask}
                              serverTime={serverTime}
                              rows={renderSettings(activeRows)}
                              running={runningKey === activeTask.key}
                              result={runResults[activeTask.key] ?? null}
                              onRun={() => void triggerRun(activeTask.key)}
                            />
                            {runError && runError.key === activeTask.key && (
                              <div data-testid="task-run-error" role="alert">
                                <Notice tone="danger">{runError.text}</Notice>
                              </div>
                            )}
                          </>
                        ) : (
                          <p className="text-xs text-muted-foreground" data-testid="no-task-in-group">{tr("该分组下没有已装配的任务。")}</p>
                        )}
                      </div>
                    </div>
                    {/* 聚合放在任务卡片之后：先看「哪个任务在跑」，再看「哪里在坏」。
                        位置在两级 tab 之外——它不是某个任务的属性。 */}
                    <BackgroundFailures
                      rows={backgroundFailures}
                      names={taskNames}
                    />
                  </>
                ) : (
                  <>
                    <div className="mb-3">
                      <GroupTabs
                        value={activeGatewayGroup ?? ""}
                        options={gatewayGroupOptions}
                        onChange={setGatewayGroupKey}
                        testId="settings-gateway-groups"
                        panelId="settings-gateway-groups-panel"
                      />
                    </div>
                    <div
                      role="tabpanel"
                      id="settings-gateway-groups-panel"
                      aria-labelledby={`settings-gateway-groups-tab-${activeGatewayGroup ?? ""}`}
                    >
                      {activeRows.length > 0 ? (
                        renderSettings(activeRows)
                      ) : (
                        <p className="text-xs text-muted-foreground" data-testid="no-gateway-settings">{tr("这里没有配置项。")}</p>
                      )}
                    </div>
                  </>
                )}
              </>
            )}
          </>
        )}
        </>
        )}
      </Panel>
    </div>
  );
}
