import { useState } from "react";
import { trText } from "../i18n";
import { tr } from "../i18n";
import { Check, Copy, KeyRound, Plus, RefreshCw, SlidersHorizontal, UserRoundCheck, UserRoundX, X } from "lucide-react";
import { api, ApiError } from "../api/client";
import { formatTime } from "../api/display";
import { useSessionContext } from "../Layout";
import { useUserMutation, useUsers } from "../api/hooks";
import type { ActivationIssued, Role, UserRow } from "../api/types";
import { ROLE_LABELS, ROLE_OPTIONS } from "../api/types";
import { useDialogFocus } from "../hooks/useDialogFocus";
import { useSort } from "../hooks/useSort";
import { PageHeader } from "../components/PageHeader";
import { PageSkeleton } from "../components/PageSkeleton";
import { Pagination } from "../components/Pagination";
import { SortableHead } from "../components/SortableHead";
import { DEFAULT_PAGE_SIZE } from "../lib/constants";
import { copyText } from "../lib/clipboard";
import { errorText } from "../lib/errors";
import {
  Badge,
  Button,
  EmptyState,
  Field,
  Input,
  Notice,
  Panel,
  QueryErrorState,
  Select,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "../ui";

/** 一次性激活令牌展示卡：明文只出现这一次，与 API Key 同一心智模型。 */
function TokenCard({
  issued,
  onDismiss,
}: {
  issued: ActivationIssued;
  onDismiss: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const [copyFailed, setCopyFailed] = useState(false);
  const link = `${window.location.origin}/activate?token=${encodeURIComponent(issued.activate_token)}`;
  const copy = async () => {
    const ok = await copyText(link);
    setCopied(ok);
    // 局域网 http 部署没有 Clipboard API：必须明说，否则用户以为已经复制走
    setCopyFailed(!ok);
  };
  return (
    <Panel title={trText(`${issued.username} 的激活链接`)}>
      <Notice tone="warn">
{trText("此链接只显示这一次，请立即复制并通过可信渠道转交本人；有效期至")}{" "}
        {formatTime(issued.expires_at)}。
      </Notice>
      <div className="mt-3 flex items-center gap-2">
        <code
          data-testid="activation-link"
          className="flex-1 truncate rounded-lg border border-input bg-muted/40 px-3 py-2 font-mono text-xs"
        >
          {link}
        </code>
        <Button size="sm" variant="ghost" onClick={copy} data-testid="copy-activation">
          {copied ? <Check className="mr-1 size-3.5" /> : <Copy className="mr-1 size-3.5" />}
          {copied ? tr("已复制") : tr("复制")}
        </Button>
        <Button size="sm" variant="ghost" onClick={onDismiss}>
          {tr("我已转交")}
        </Button>
      </div>
      {copyFailed && (
        <p className="mt-2 text-xs text-danger" data-testid="copy-activation-failed">
          {tr("浏览器不允许自动复制，请手动选中上方链接复制。")}
        </p>
      )}
    </Panel>
  );
}

export function UsersPage() {
  const session = useSessionContext();
  const { sort, order, toggle } = useSort("username", "asc",
    { created_at: "desc", enabled: "desc" });
  const [page, setPage] = useState(0);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const { data, isLoading, isError, error: queryError, refetch, isFetching } =
    useUsers(session.username, sort, order, pageSize, page * pageSize);
  const [username, setUsername] = useState("");
  const [role, setRole] = useState<Role>("viewer");
  const [issued, setIssued] = useState<ActivationIssued | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // 新建用户收进对话框（低频动作不常驻占屏），由「全部用户」右上角触发
  const [createOpen, setCreateOpen] = useState(false);
  const createDialogRef = useDialogFocus<HTMLDivElement>(
    () => setCreateOpen(false),
    createOpen,
  );
  // 策略对话框：当前编辑的用户（null = 关闭）+ 两个可编辑字段
  const [policyUser, setPolicyUser] = useState<UserRow | null>(null);
  const [policyModels, setPolicyModels] = useState("");
  const [policyQuota, setPolicyQuota] = useState("");
  const policyDialogRef = useDialogFocus<HTMLDivElement>(
    () => setPolicyUser(null),
    policyUser !== null,
  );

  const create = useUserMutation(
    (args: { username: string; role: Role }) => api.createUser(args.username, args.role),
    session.username,
  );
  const updateRole = useUserMutation(
    (args: { username: string; role: Role }) => api.updateUserRole(args.username, args.role),
    session.username,
  );
  const setEnabled = useUserMutation(
    (args: { username: string; enabled: boolean }) =>
      args.enabled ? api.enableUser(args.username) : api.disableUser(args.username),
    session.username,
  );
  const resetPassword = useUserMutation(
    (args: { username: string }) => api.resetUserPassword(args.username),
    session.username,
  );
  // 用户级策略（Playground 直连的模型白名单 + 配额）
  const setPolicy = useUserMutation(
    (args: { username: string; allowedModels: string; quota: string }) =>
      api.setUserPolicy(args.username, args.allowedModels, args.quota),
    session.username,
  );

  const users = data?.users ?? [];

  // 换排序 = 换数据集：回到第一页，避免停在越界页码上（空白）
  const toggleSort = (columnKey: string) => {
    toggle(columnKey);
    setPage(0);
  };
  const changePageSize = (size: number) => {
    setPageSize(size);
    setPage(0);
  };
  const report = (caught: unknown, fallback: string) => {
    const message = caught instanceof ApiError ? caught.message : "";
    if (message.includes("last active admin")) {
      setError(tr("不能移除最后一个活跃管理员，否则无人能管理系统。"));
    } else if (/your own|yourself/.test(message)) {
      setError(tr("不能对自己执行此操作，请让另一位管理员处理"));
    } else {
      setError(fallback);
    }
  };

  const submitCreate = async (event: React.FormEvent) => {
    event.preventDefault();
    setError(null);
    setIssued(null);
    try {
      const result = await create.mutateAsync({ username: username.trim(), role });
      setIssued(result);
      setUsername("");
      setRole("viewer");
      setCreateOpen(false);
    } catch (caught) {
      report(caught, tr("创建失败：用户名可能已存在，或角色非法。"));
    }
  };

  const changeRole = async (user: UserRow, next: Role) => {
    setError(null);
    setBusy(user.username);
    try {
      await updateRole.mutateAsync({ username: user.username, role: next });
    } catch (caught) {
      report(caught, tr("变更角色失败。"));
    } finally {
      setBusy(null);
    }
  };

  const toggleEnabled = async (user: UserRow) => {
    setError(null);
    setBusy(user.username);
    try {
      await setEnabled.mutateAsync({ username: user.username, enabled: !user.enabled });
    } catch (caught) {
      report(caught, tr("变更启用状态失败。"));
    } finally {
      setBusy(null);
    }
  };

  const issueReset = async (user: UserRow) => {
    setError(null);
    setIssued(null);
    setBusy(user.username);
    try {
      setIssued(await resetPassword.mutateAsync({ username: user.username }));
    } catch (caught) {
      report(caught, tr("重置密码失败。"));
    } finally {
      setBusy(null);
    }
  };

  const openPolicy = (user: UserRow) => {
    setError(null);
    setPolicyModels(user.allowed_models ?? "");
    setPolicyQuota(user.quota ?? "");
    setPolicyUser(user);
  };

  const submitPolicy = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!policyUser) return;
    setError(null);
    setBusy(policyUser.username);
    try {
      await setPolicy.mutateAsync({
        username: policyUser.username,
        allowedModels: policyModels.trim(),
        quota: policyQuota.trim(),
      });
      setPolicyUser(null);
    } catch (caught) {
      report(caught, tr("保存用户策略失败：配额需为 JSON 对象（如 {\"daily_requests\": 200}）。"));
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="space-y-6" data-testid="users-page">
      <PageHeader
        eyebrow={tr("管理")}
        title={tr("用户管理")}
        description={tr("创建账号、分配角色、停用或重置密码。新建账号得到一次性激活链接、由本人自设密码——没有管理员已知的共享密码。")}
        icon={<KeyRound className="size-5" />}
      />

      {/* 表格操作（改角色/启停/重置）的错误：对话框收起时在页面级展示；
          新建失败则在对话框内展示（见下方对话框），两者共用 users-error 测试位 */}
      {!createOpen && error && (
        <div data-testid="users-error" role="alert">
          <Notice tone="danger">{error}</Notice>
        </div>
      )}

      {/* 激活链接是一次性敏感信息：出现/消失对读屏要有感知 */}
      <div aria-live="polite">
        {issued && <TokenCard issued={issued} onDismiss={() => setIssued(null)} />}
      </div>

      <Panel
        title={tr("全部用户")}
        action={
          <Button
            size="sm"
            variant="primary"
            data-testid="open-create-user-dialog"
            onClick={() => {
              setError(null);
              setCreateOpen(true);
            }}
          >
            <Plus className="size-4" />{trText("新建用户")}
          </Button>
        }
      >
        {isLoading ? (
          <PageSkeleton variant="table" rows={6} />
        ) : isError ? (
          <QueryErrorState
            title={tr("用户列表加载失败")}
            description={errorText(queryError, tr("拿不到用户列表，请稍后重试。"))}
            onRetry={() => void refetch()}
            data-testid="users-error-state"
          />
        ) : users.length === 0 ? (
          <EmptyState
            icon={<KeyRound className="size-5" />}
            title={tr("还没有用户")}
            description={tr("点右上角「新建用户」创建账号，系统生成一次性激活链接由本人自设密码。")}
            data-testid="no-users"
          />
        ) : (
          <>
          <Table data-testid="users-table" cards>
            <TableHeader>
              <TableRow>
                <SortableHead label={tr("用户名")} columnKey="username" active={sort === "username"}
                              direction={order} onToggle={toggleSort} testId="sort-username" />
                <SortableHead label={tr("角色")} columnKey="role" active={sort === "role"}
                              direction={order} onToggle={toggleSort} testId="sort-role" />
                <SortableHead label={tr("状态")} columnKey="enabled" active={sort === "enabled"}
                              direction={order} onToggle={toggleSort} testId="sort-enabled" />
                <SortableHead label={tr("创建者")} columnKey="created_by" active={sort === "created_by"}
                              direction={order} onToggle={toggleSort} testId="sort-created_by" />
                <SortableHead label={tr("创建时间")} columnKey="created_at" active={sort === "created_at"}
                              direction={order} onToggle={toggleSort} testId="sort-created_at" />
                <TableHead className="text-right">{tr("操作")}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {users.map((user) => (
                <TableRow key={user.username} data-testid={`user-row-${user.username}`}>
                  <TableCell label={tr("用户名")} className="font-medium">
                    {user.username}
                    {user.username === session.username && (
                      <span className="ml-1.5 text-xs text-muted-foreground">{tr("（我）")}</span>
                    )}
                  </TableCell>
                  <TableCell label={tr("角色")}>
                    <Select
                      value={user.role}
                      disabled={busy === user.username}
                      aria-label={trText(`${user.username} 的角色`)}
                      data-testid={`role-${user.username}`}
                      onChange={(event) => void changeRole(user, event.target.value as Role)}
                    >
                      {ROLE_OPTIONS.map((option) => (
                        <option key={option.value} value={option.value}>
                          {option.label}
                        </option>
                      ))}
                    </Select>
                  </TableCell>
                  <TableCell label={tr("状态")}>
                    {user.enabled ? (
                      <Badge tone="ok">{tr("启用")}</Badge>
                    ) : (
                      <Badge tone="danger">{tr("已禁用")}</Badge>
                    )}
                    {user.pending_activation && (
                      <span className="ml-1.5">
                        <Badge tone="warn">{tr("待激活")}</Badge>
                      </span>
                    )}
                    {user.must_change_password && (
                      <span className="ml-1.5">
                        <Badge tone="warn">{tr("需改密")}</Badge>
                      </span>
                    )}
                  </TableCell>
                  <TableCell label={tr("创建者")} className="text-xs text-muted-foreground">
                    {user.created_by ?? tr("引导导入")}
                  </TableCell>
                  <TableCell label={tr("创建时间")} className="text-xs tabular-nums">
                    {formatTime(user.created_at)}
                  </TableCell>
                  <TableCell label={tr("操作")} className="text-right">
                    <span className="inline-flex flex-wrap gap-1">
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={busy === user.username}
                        data-testid={`policy-${user.username}`}
                        onClick={() => openPolicy(user)}
                      >
                        <SlidersHorizontal className="mr-1 size-3.5" />
                        {tr("策略")}
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={busy === user.username}
                        data-testid={`reset-${user.username}`}
                        onClick={() => void issueReset(user)}
                      >
                        <RefreshCw className="mr-1 size-3.5" />
                        {tr("重置密码")}
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        // 停用默认不红色：7 行 6 个红按钮会让红色变成背景噪声，
                        // 只在 hover / 聚焦时给 destructive 提示。
                        className={
                          user.enabled
                            ? "text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                            : undefined
                        }
                        disabled={busy === user.username}
                        data-testid={`toggle-${user.username}`}
                        onClick={() => void toggleEnabled(user)}
                      >
                        {user.enabled ? (
                          <>
                            <UserRoundX className="mr-1 size-3.5" />
                            {tr("禁用")}
                          </>
                        ) : (
                          <>
                            <UserRoundCheck className="mr-1 size-3.5" />
                            {tr("启用")}
                          </>
                        )}
                      </Button>
                    </span>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
          <Pagination
            testId="users"
            page={page}
            pageSize={pageSize}
            total={data?.total ?? 0}
            busy={isFetching}
            onPageChange={setPage}
            onPageSizeChange={changePageSize}
          />
          </>
        )}
      </Panel>

      <Notice tone="muted">
{trText("角色：")}{ROLE_LABELS.admin}{trText(" 可管理用户与配置；")}{ROLE_LABELS.operator}{" "}
{trText("可增删凭证；")}{ROLE_LABELS.viewer}{trText(" 只读。禁用、改角色与重置密码会立即令其所有会话失效。")}
      </Notice>

      {policyUser && (
        <div
          className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm"
          onClick={() => setPolicyUser(null)}
        >
          <div
            ref={policyDialogRef}
            role="dialog"
            aria-modal="true"
            aria-label={tr("用户策略")}
            data-testid="user-policy-dialog"
            onClick={(event) => event.stopPropagation()}
            className="max-h-[90vh] w-full max-w-lg animate-in overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl fade-in-0 zoom-in-95"
          >
            <div className="mb-4 flex items-center justify-between">
              <h2 className="flex items-center gap-2 text-sm font-semibold">
                <SlidersHorizontal className="size-4 text-muted-foreground" />
{policyUser.username}{trText(" 的策略")}
              </h2>
              <Button
                size="icon"
                variant="ghost"
                aria-label={tr("关闭")}
                data-testid="user-policy-close"
                onClick={() => setPolicyUser(null)}
              >
                <X className="size-4" />
              </Button>
            </div>
            <form onSubmit={submitPolicy} className="space-y-3">
              <Notice tone="muted">
                {tr("只约束该用户在 Playground 的会话直连（不约束其 API Key）：没设过策略时")}
                {tr("任何登录用户都能直调任意模型，绕过 Key 的模型白名单与配额。")}
              </Notice>
              <Field label={tr("模型白名单（逗号分隔，留空不限制）")} htmlFor="user-policy-models">
                <Input
                  id="user-policy-models"
                  value={policyModels}
                  data-testid="user-policy-models"
                  placeholder={tr("例如 glm-5.3*,deepseek-v4.1-flash")}
                  autoComplete="off"
                  onChange={(event) => setPolicyModels(event.target.value)}
                />
              </Field>
              <Field label={tr("配额（JSON 对象，留空不限制）")} htmlFor="user-policy-quota">
                <Input
                  id="user-policy-quota"
                  value={policyQuota}
                  data-testid="user-policy-quota"
                  placeholder={tr('例如 {"daily_requests": 200, "rpm": 5}')}
                  autoComplete="off"
                  onChange={(event) => setPolicyQuota(event.target.value)}
                />
              </Field>
              <p className="text-xs text-muted-foreground">
                {tr("配额项与 Key 一致：daily_requests / daily_tokens / daily_cost_usd /")}
                {tr("rpm / tpm / max_concurrency。用量按用户名聚合——该用户经由任何入口的")}
                {tr("流量都计入。")}
              </p>
              {error && (
                <div data-testid="user-policy-error" role="alert">
                  <Notice tone="danger">{error}</Notice>
                </div>
              )}
              <div className="flex justify-end gap-2">
                <Button type="button" variant="ghost" onClick={() => setPolicyUser(null)}>
                  {tr("取消")}
                </Button>
                <Button type="submit" variant="primary" disabled={setPolicy.isPending}>
                  {tr("保存")}
                </Button>
              </div>
            </form>
          </div>
        </div>
      )}

      {createOpen && (
        <div
          className="fixed inset-0 z-50 grid place-items-center bg-black/50 p-4 backdrop-blur-sm"
          onClick={() => setCreateOpen(false)}
        >
          <div
            ref={createDialogRef}
            role="dialog"
            aria-modal="true"
            aria-label={tr("新建用户")}
            data-testid="create-user-dialog"
            onClick={(event) => event.stopPropagation()}
            className="max-h-[90vh] w-full max-w-lg animate-in overflow-y-auto rounded-xl border border-border bg-card p-5 shadow-xl fade-in-0 zoom-in-95"
          >
            <div className="mb-4 flex items-center justify-between">
              <h2 className="flex items-center gap-2 text-sm font-semibold">
                <Plus className="size-4 text-muted-foreground" />
                {tr("新建用户")}
              </h2>
              <Button
                size="icon"
                variant="ghost"
                aria-label={tr("关闭")}
                data-testid="create-user-close"
                onClick={() => setCreateOpen(false)}
              >
                <X className="size-4" />
              </Button>
            </div>
            <form onSubmit={submitCreate} className="space-y-3">
              <Field label={tr("用户名")} htmlFor="new-user-name-input">
                <Input
                  id="new-user-name-input"
                  value={username}
                  data-testid="new-user-name"
                  placeholder={tr("例如 alice")}
                  autoComplete="off"
                  onChange={(event) => setUsername(event.target.value)}
                />
              </Field>
              <Field label={tr("角色")} htmlFor="new-user-role-select">
                <Select
                  id="new-user-role-select"
                  value={role}
                  data-testid="new-user-role"
                  onChange={(event) => setRole(event.target.value as Role)}
                >
                  {ROLE_OPTIONS.map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </Select>
              </Field>
              {error && (
                <div data-testid="users-error" role="alert">
                  <Notice tone="danger">{error}</Notice>
                </div>
              )}
              <div className="flex justify-end gap-2">
                <Button type="button" variant="ghost" onClick={() => setCreateOpen(false)}>
                  {tr("取消")}
                </Button>
                <Button type="submit" variant="primary" disabled={create.isPending || !username.trim()}>
                  <Plus className="mr-1 size-4" />
                  {tr("创建")}
                </Button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
