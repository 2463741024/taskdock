await import(`./request.js${new URL(import.meta.url).search}`);

export const { BACKOFF_STEPS_MS, backoffDelay, createRequestSignal, request } = globalThis.TaskDockRequest;

function resolveBaseInterval(baseIntervalMs) {
  const value = typeof baseIntervalMs === "function" ? baseIntervalMs() : baseIntervalMs;
  return Number.isFinite(value) && value > 0 ? value : 5000;
}

function makeSnapshot(entry, reason = null) {
  return {
    id: entry.id,
    critical: entry.critical,
    loadOnce: entry.loadOnce,
    requestSeq: entry.requestSeq,
    consecutiveFailures: entry.consecutiveFailures,
    lastSuccessAt: entry.lastSuccessAt,
    loadedOnce: entry.loadedOnce,
    lastErrorMessage: entry.lastErrorMessage,
    nextDelayMs: entry.nextDelayMs,
    inFlight: Boolean(entry.inFlight),
    reason,
  };
}

export function createPartitionController({
  isHidden = () => false,
  setTimeoutFn = globalThis.setTimeout.bind(globalThis),
  clearTimeoutFn = globalThis.clearTimeout.bind(globalThis),
  now = () => Date.now(),
} = {}) {
  const partitions = new Map();
  let disposed = false;

  function clearEntryTimer(entry) {
    if (entry.timerId !== null) {
      clearTimeoutFn(entry.timerId);
      entry.timerId = null;
    }
  }

  function shouldScheduleNext(entry) {
    if (disposed || isHidden()) return false;
    if (entry.loadOnce && entry.loadedOnce && entry.consecutiveFailures === 0) return false;
    return true;
  }

  function scheduleNext(entry) {
    clearEntryTimer(entry);
    if (!shouldScheduleNext(entry)) return;
    const baseMs = resolveBaseInterval(entry.baseIntervalMs);
    const delayMs = backoffDelay(entry.consecutiveFailures, baseMs);
    entry.nextDelayMs = delayMs;
    entry.timerId = setTimeoutFn(() => {
      entry.timerId = null;
      if (disposed || isHidden()) return;
      void runPartition(entry.id, { reason: "poll" });
    }, delayMs);
  }

  function registerPartition(spec) {
    if (!spec || typeof spec.id !== "string" || !spec.id) {
      throw new Error("Partition spec requires a non-empty string id");
    }
    if (typeof spec.run !== "function") {
      throw new Error(`Partition "${spec.id}" requires a run() function`);
    }
    if (partitions.has(spec.id)) {
      throw new Error(`Partition "${spec.id}" is already registered`);
    }
    const baseIntervalMs = spec.baseIntervalMs ?? 5000;
    const entry = {
      id: spec.id,
      critical: Boolean(spec.critical),
      timeoutMs: spec.timeoutMs ?? 8000,
      baseIntervalMs,
      loadOnce: Boolean(spec.loadOnce),
      run: spec.run,
      onSuccess: spec.onSuccess,
      onError: spec.onError,
      onStateChange: spec.onStateChange,
      requestSeq: 0,
      inFlight: null,
      timerId: null,
      consecutiveFailures: 0,
      lastSuccessAt: null,
      loadedOnce: false,
      lastErrorMessage: "",
      nextDelayMs: resolveBaseInterval(baseIntervalMs),
    };
    partitions.set(entry.id, entry);
    return entry.id;
  }

  async function runPartition(id, { force = false, resetBackoff = false, reason = "poll" } = {}) {
    const entry = partitions.get(id);
    if (!entry) throw new Error(`Unknown partition "${id}"`);
    if (disposed) return { id, status: "disposed" };

    if (resetBackoff) {
      entry.consecutiveFailures = 0;
      entry.nextDelayMs = resolveBaseInterval(entry.baseIntervalMs);
      clearEntryTimer(entry);
    }

    if (entry.inFlight) {
      if (!force) {
        return entry.inFlight.promise;
      }
      const prevController = entry.inFlight.controller;
      entry.inFlight = null;
      entry.requestSeq += 1;
      prevController.abort(new Error("superseded"));
    }

    clearEntryTimer(entry);
    const seq = ++entry.requestSeq;
    const controller = new AbortController();
    const isCurrent = () => !disposed && seq === entry.requestSeq;

    let taskSettled = false;
    const taskPromise = (async () => {
      try {
        const result = await entry.run({
          signal: controller.signal,
          timeoutMs: entry.timeoutMs,
          seq,
          isCurrent,
          reason,
        });
        if (!isCurrent()) return { id, status: "stale", seq };

        const previewSnap = {
          ...makeSnapshot(entry, reason),
          consecutiveFailures: 0,
          loadedOnce: true,
          lastSuccessAt: now(),
          lastErrorMessage: "",
          nextDelayMs: resolveBaseInterval(entry.baseIntervalMs),
        };
        if (entry.onSuccess) await entry.onSuccess(result, previewSnap);
        if (!isCurrent()) return { id, status: "stale", seq };

        entry.consecutiveFailures = 0;
        entry.loadedOnce = true;
        entry.lastSuccessAt = previewSnap.lastSuccessAt;
        entry.lastErrorMessage = "";
        entry.nextDelayMs = previewSnap.nextDelayMs;

        const snap = makeSnapshot(entry, reason);
        if (entry.onStateChange) {
          try {
            await Promise.resolve(entry.onStateChange(snap));
          } catch (_) {
            // Isolate state-change listener errors from partition execution.
          }
        }
        return { id, status: "ok", seq, result };
      } catch (error) {
        if (!isCurrent()) return { id, status: "stale", seq };
        if (error?.aborted && !error?.timedOut) {
          return { id, status: "aborted", seq };
        }

        entry.consecutiveFailures += 1;
        entry.lastErrorMessage = error?.message || "请求失败";
        entry.nextDelayMs = backoffDelay(
          entry.consecutiveFailures,
          resolveBaseInterval(entry.baseIntervalMs),
        );

        const snap = makeSnapshot(entry, reason);
        if (entry.onError) {
          try {
            await entry.onError(error, snap);
          } catch (_) {
            // Isolate error-handler exceptions so secondary partitions never break refreshAll.
          }
        }
        if (!isCurrent()) return { id, status: "stale", seq };
        if (entry.onStateChange) {
          try {
            await Promise.resolve(entry.onStateChange(snap));
          } catch (_) {
            // Isolate state-change listener errors.
          }
        }
        return { id, status: "error", seq, error, critical: entry.critical };
      } finally {
        taskSettled = true;
        if (entry.inFlight?.seq === seq) {
          entry.inFlight = null;
        }
        if (!disposed && seq === entry.requestSeq) {
          scheduleNext(entry);
        }
      }
    })();

    if (!taskSettled) {
      entry.inFlight = { seq, controller, promise: taskPromise };
    }
    return taskPromise;
  }

  async function refreshAll({
    force = false,
    resetBackoff = false,
    includeLoadOnce = true,
    reason = "manual",
  } = {}) {
    if (disposed) return { ok: false, results: [], criticalError: null };
    const tasks = [];
    for (const entry of partitions.values()) {
      if (
        !includeLoadOnce &&
        entry.loadOnce &&
        entry.loadedOnce &&
        entry.consecutiveFailures === 0
      ) {
        continue;
      }
      tasks.push(runPartition(entry.id, { force, resetBackoff, reason }));
    }
    const results = await Promise.all(tasks);
    const criticalFailure = results.find((item) => item?.status === "error" && item?.critical);
    return {
      ok: !criticalFailure,
      results,
      criticalError: criticalFailure?.error || null,
    };
  }

  function handleHidden() {
    for (const entry of partitions.values()) {
      clearEntryTimer(entry);
    }
  }

  function handleResume(reason = "resume") {
    if (disposed || isHidden()) return Promise.resolve({ ok: true, results: [] });
    const tasks = [];
    for (const entry of partitions.values()) {
      clearEntryTimer(entry);
      const hadFailure = entry.consecutiveFailures > 0;
      entry.consecutiveFailures = 0;
      entry.nextDelayMs = resolveBaseInterval(entry.baseIntervalMs);
      if (!entry.loadOnce || !entry.loadedOnce || hadFailure) {
        tasks.push(runPartition(entry.id, { force: true, resetBackoff: true, reason }));
      }
    }
    return Promise.all(tasks).then((results) => {
      const criticalFailure = results.find((item) => item?.status === "error" && item?.critical);
      return {
        ok: !criticalFailure,
        results,
        criticalError: criticalFailure?.error || null,
      };
    });
  }

  function retryPartition(id, reason = "retry") {
    return runPartition(id, { force: true, resetBackoff: true, reason });
  }

  function getState(id) {
    const entry = partitions.get(id);
    return entry ? makeSnapshot(entry) : null;
  }

  function listPartitions() {
    return [...partitions.keys()];
  }

  function dispose() {
    disposed = true;
    for (const entry of partitions.values()) {
      clearEntryTimer(entry);
      if (entry.inFlight) {
        entry.requestSeq += 1;
        entry.inFlight.controller.abort(new Error("disposed"));
        entry.inFlight = null;
      }
    }
  }

  return {
    registerPartition,
    runPartition,
    refreshAll,
    handleHidden,
    handleResume,
    retryPartition,
    getState,
    listPartitions,
    dispose,
  };
}
