import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";
import { CHUNK_RELOAD_FLAG, installChunkLoadRecovery } from "../chunkReload";

describe("installChunkLoadRecovery", () => {
  let reload: Mock<() => void>;

  beforeEach(() => {
    window.sessionStorage.clear();
    reload = vi.fn<() => void>();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    window.sessionStorage.clear();
  });

  it("vite:preloadError 触发时自动刷新并写入标记", () => {
    const target = new EventTarget();
    installChunkLoadRecovery(target, reload);

    target.dispatchEvent(new Event("vite:preloadError"));

    expect(reload).toHaveBeenCalledTimes(1);
    expect(window.sessionStorage.getItem(CHUNK_RELOAD_FLAG)).toBe("1");
  });

  it("同一会话内重复触发不再自动刷新", () => {
    const target = new EventTarget();
    installChunkLoadRecovery(target, reload);

    target.dispatchEvent(new Event("vite:preloadError"));
    target.dispatchEvent(new Event("vite:preloadError"));
    target.dispatchEvent(new Event("vite:preloadError"));

    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("其他事件不触发刷新", () => {
    const target = new EventTarget();
    installChunkLoadRecovery(target, reload);

    target.dispatchEvent(new Event("vite:preloadError:other"));
    target.dispatchEvent(new Event("error"));

    expect(reload).not.toHaveBeenCalled();
    expect(window.sessionStorage.getItem(CHUNK_RELOAD_FLAG)).toBeNull();
  });

  it("sessionStorage 读不到标记时按已刷过处理，不刷新", () => {
    const target = new EventTarget();
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("storage denied");
    });
    installChunkLoadRecovery(target, reload);

    target.dispatchEvent(new Event("vite:preloadError"));

    expect(reload).not.toHaveBeenCalled();
  });

  it("标记写不进去时仍刷新一次，不抛错", () => {
    const target = new EventTarget();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota exceeded");
    });
    installChunkLoadRecovery(target, reload);

    expect(() => target.dispatchEvent(new Event("vite:preloadError"))).not.toThrow();
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("默认在 window 上监听并调用 location.reload", () => {
    const reloadSpy = vi.fn();
    vi.spyOn(window, "location", "get").mockReturnValue({
      ...window.location,
      reload: reloadSpy,
    } as unknown as Location);
    installChunkLoadRecovery();

    window.dispatchEvent(new Event("vite:preloadError"));

    expect(reloadSpy).toHaveBeenCalledTimes(1);
  });
});
