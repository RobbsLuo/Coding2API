/**
 * 懒加载 chunk 失效后的自动恢复。
 *
 * 路由页面都是 `lazy()`（见 App.tsx），发版后旧 chunk 的 hash 路径 404，
 * React 拿不到模块就只能白屏。Vite 在这种情况下会往 window 派发
 * `vite:preloadError`，这里接住它并整页刷新一次去拉新 chunk。
 *
 * 用 sessionStorage 做单次限流：同一会话只自动刷一次，避免上游持续 404 时无限重载；
 * 第二次失败交回 ErrorBoundary 的手动「重新加载」按钮。
 */

export const CHUNK_RELOAD_FLAG = "coding2api:chunk-preload-reloaded";

/** 是否已经自动刷新过一次（sessionStorage 不可用时按「已刷过」处理，宁可不刷也不死循环）。 */
function alreadyReloaded(): boolean {
  try {
    return window.sessionStorage.getItem(CHUNK_RELOAD_FLAG) === "1";
  } catch {
    return true;
  }
}

function markReloaded(): void {
  try {
    window.sessionStorage.setItem(CHUNK_RELOAD_FLAG, "1");
  } catch {
    // 存不下标记就跳过；下次仍走 alreadyReloaded 的兜底分支，不会无限重载
  }
}

/**
 * 注册一次 `vite:preloadError` 监听（模块级调用一次，勿放进组件避免重复绑定）。
 *
 * @param target 事件源，默认 window；测试可传入自定义 EventTarget。
 * @param reload 刷新动作，默认整页刷新；测试可注入断言用的替身。
 */
export function installChunkLoadRecovery(
  target: EventTarget = window,
  reload: () => void = () => window.location.reload(),
): void {
  target.addEventListener("vite:preloadError", () => {
    if (alreadyReloaded()) return;
    markReloaded();
    reload();
  });
}
