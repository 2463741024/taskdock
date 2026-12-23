// Classic plugin scripts and the console module share one implementation.
(() => {
  "use strict";
  const BACKOFF_STEPS_MS = [5000, 10000, 20000, 40000, 60000];
  const RETRYABLE_STATUSES = new Set([500, 502, 503, 504]);

  function backoffDelay(consecutiveFailures, baseIntervalMs = 5000) {
    const base = Number.isFinite(baseIntervalMs) && baseIntervalMs > 0 ? baseIntervalMs : 5000;
    if (!Number.isFinite(consecutiveFailures) || consecutiveFailures <= 0) return base;
    const index = Math.min(Math.floor(consecutiveFailures), BACKOFF_STEPS_MS.length - 1);
    return Math.min(60000, Math.max(base, BACKOFF_STEPS_MS[index]));
  }

  function createRequestSignal(timeoutMs = 0, externalSignal, {
    setTimeoutFn = globalThis.setTimeout.bind(globalThis),
    clearTimeoutFn = globalThis.clearTimeout.bind(globalThis),
  } = {}) {
    const controller = new AbortController();
    let timedOut = false, abortedByCaller = false, timerId = null;
    function cleanup() {
      if (timerId !== null) clearTimeoutFn(timerId);
      timerId = null;
      externalSignal?.removeEventListener("abort", cancel);
    }
    function cancel() {
      if (controller.signal.aborted) return;
      abortedByCaller = true;
      cleanup();
      controller.abort(externalSignal.reason);
    }
    if (externalSignal?.aborted) cancel();
    else externalSignal?.addEventListener("abort", cancel, { once: true });
    if (Number.isFinite(timeoutMs) && timeoutMs > 0 && !controller.signal.aborted) {
      timerId = setTimeoutFn(() => {
        timerId = null;
        timedOut = true;
        cleanup();
        controller.abort(Object.assign(new Error("请求超时"), { name: "TimeoutError" }));
      }, timeoutMs);
    }
    return {
      signal: controller.signal, isTimedOut: () => timedOut,
      isCallerAborted: () => abortedByCaller, cleanup,
    };
  }

  const failure = (message, fields) => Object.assign(new Error(message), fields);
  const stale = () => failure("请求已过期", { stale: true, aborted: true });
  let dirtyCheck = () => false;
  const lastNotification = new Map();
  function notifySession(code, onSession) {
    if (onSession) return onSession(code);
    if (typeof window === "undefined" || window.parent === window) return;
    const plugin = /^\/m\/([a-z0-9-]+)\//.exec(location.pathname)?.[1];
    if (!plugin || performance.now() - lastNotification.get(code) < 1000) return;
    lastNotification.set(code, performance.now());
    window.parent.postMessage({
      type: "taskdock-session-expired", code, plugin, documentAt: performance.timeOrigin,
    }, location.origin);
  }

  async function attempt(url, options, read) {
    const {
      timeoutMs, signal, isCurrent, blobTypes, onSession, onETag, onNotModified, validate, allowEmpty,
      fetchFn = globalThis.fetch, ...init
    } = options;
    const budget = Number.isFinite(timeoutMs) && timeoutMs > 0 ? timeoutMs : read ? 8000 : 30000;
    const scope = createRequestSignal(budget, signal);
    const check = () => {
      scope.signal.throwIfAborted();
      if (isCurrent && !isCurrent()) throw stale();
    };
    // Bound body consumption too, even for transports that ignore cancellation.
    let abort;
    const cancelled = new Promise((_, reject) => {
      abort = () => reject(scope.signal.reason);
      scope.signal.addEventListener("abort", abort, { once: true });
    });
    const bounded = task => Promise.race([task, cancelled]);
    try {
      check();
      const response = await bounded(fetchFn(url, {
        cache: "no-store", ...init, redirect: "manual", signal: scope.signal,
      }));
      check();
      const { status } = response;
      if (response.redirected || response.type === "opaqueredirect" ||
          (status >= 300 && status < 400 && status !== 304)) {
        throw failure("请求被重定向，已阻止", { redirected: true, status, statusUnknown: !read });
      }
      if (read && status === 304 && onNotModified) return onNotModified();
      if (blobTypes && response.ok) {
        const mime = response.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase();
        if (!blobTypes.includes(mime)) throw failure("导出文件格式无效", { invalid: true, status });
        const file = await bounded(response.blob());
        check();
        if (!file.size) throw failure("导出文件为空", { invalid: true, status });
        return file;
      }
      const text = await bounded(response.text());
      check();
      let data;
      try { data = JSON.parse(text); } catch { /* HTTP status takes precedence for error pages. */ }
      if (!response.ok) {
        const code = data?.code;
        const expired = (status === 401 && code === "login_required") ||
          (status === 403 && code === "plugin_session_expired");
        if (expired) notifySession(code, onSession);
        const detail = [data?.error, data?.reason, data?.message].find(v => typeof v === "string" && v);
        const message = code === "plugin_unavailable" ? "插件未运行，请检查插件状态" : detail;
        throw failure(message || `请求失败 (${status})`, {
          status, code, data, expired, statusUnknown: !read && status >= 500,
        });
      }
      if (!data || typeof data !== "object" || Array.isArray(data) ||
          (!allowEmpty && !Object.keys(data).length) ||
          (!read && data.error && Object.keys(data).length === 1) ||
          (validate && !validate(data))) {
        throw failure("响应格式无效", { invalid: true, status, statusUnknown: !read });
      }
      onETag?.(response.headers.get("ETag"));
      return data;
    } catch (error) {
      if (isCurrent && !isCurrent()) throw stale();
      if (scope.isTimedOut()) {
        throw failure(read ? "请求超时" : "请求超时，结果未知，请刷新核对", {
          name: "TimeoutError", timedOut: true, recoverable: read, statusUnknown: !read,
        });
      }
      if (scope.isCallerAborted()) {
        throw failure("请求已取消", { name: "AbortError", aborted: true, statusUnknown: !read });
      }
      if (!read && !error.status) error.statusUnknown = true;
      throw error;
    } finally {
      scope.signal.removeEventListener("abort", abort);
      scope.cleanup();
    }
  }

  async function request(url, { retries = 0, ...options } = {}) {
    const read = (options.method || "GET").toUpperCase() === "GET";
    for (let n = 0; ; n++) {
      try { return await attempt(url, options, read); }
      catch (error) {
        if (!read || n >= Math.min(2, retries) || !Number.isFinite(retries) ||
            error.aborted || error.stale || error.invalid || error.redirected || error.expired ||
            error.code === "plugin_unavailable" ||
            !(error.timedOut || RETRYABLE_STATUSES.has(error.status) ||
              (!error.status && ["TypeError", "NetworkError"].includes(error.name)))) throw error;
        await new Promise(resolve => setTimeout(resolve, backoffDelay(n)));
        if (globalThis.document?.hidden || (options.isCurrent && !options.isCurrent())) throw stale();
      }
    }
  }

  function poll(run, intervalMs, { onError, immediate = true } = {}) {
    let stopped = false, busy = false, queued = false, failures = 0, timer;
    function schedule() {
      clearTimeout(timer);
      if (stopped || document.hidden) return;
      const base = typeof intervalMs === "function" ? intervalMs() : intervalMs;
      timer = setTimeout(refresh, queued ? 0 : backoffDelay(failures, base));
    }
    async function refresh() {
      clearTimeout(timer);
      if (stopped || document.hidden) return;
      if (busy) { queued = true; return; }
      busy = true;
      queued = false;
      try {
        failures = (await run()) === false ? failures + 1 : 0;
      } catch (error) {
        if (!stopped && !error.stale) {
          failures++;
          onError?.(error, failures);
        }
      } finally {
        busy = false;
        schedule();
      }
    }
    function resume() {
      clearTimeout(timer);
      if (!document.hidden && !busy) void refresh();
    }
    function stop() {
      stopped = true;
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("online", resume);
    }
    document.addEventListener("visibilitychange", resume);
    window.addEventListener("online", resume);
    if (immediate) void refresh();
    else schedule();
    return { refresh, stop };
  }

  globalThis.TaskDockRequest = {
    BACKOFF_STEPS_MS, backoffDelay, createRequestSignal, request, poll,
    setDirtyCheck(check) { dirtyCheck = check; },
    isDirty: () => dirtyCheck(),
  };
})();
