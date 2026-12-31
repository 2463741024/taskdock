const assetQuery = new URL(import.meta.url).search;
const [
  { byId: $, icons, icon, node }, { createDashboard }, { createInstallations },
  { createNavigation }, { createPlugins }, { createSettings },
] = await Promise.all([
  import(`./console-view.js${assetQuery}`),
  import(`./console/dashboard.js${assetQuery}`),
  import(`./console/installations.js${assetQuery}`),
  import(`./console/navigation.js${assetQuery}`),
  import(`./console/plugins.js${assetQuery}`),
  import(`./console/settings.js${assetQuery}`),
]);

async function init(token) {
  const { createPartitionController, request } = await import(`./resilience.js${assetQuery}`);
  const state = {
    modules: { installed: [], catalog: [], updates: [], pending: [], origins: {} },
    modulesLoaded: false, settings: null, settingsLoaded: false, sourceRows: [],
    actionBusy: false, installationBusy: false, returningToLogin: false,
    navigationRoute: null, settingTab: "general",
  };
  let moduleETag, lastSignature;
  let refreshingCount = 0;
  const systemTheme = matchMedia("(prefers-color-scheme: dark)");
  const resilience = createPartitionController({ isHidden: () => document.hidden });
  const context = {
    $, node, icon, icons, button, window, document, systemTheme, state, resilience,
    api, run, notice, confirmAction, refresh,
  };
  const { renderTimeline, renderSchedulerHealth, renderAbout, showDegradedStatus, hideDegradedStatus, setHealth } =
    createDashboard(context);
  const { install, startInstallation, readInstallation, commitInstallation } = createInstallations(context);
  const {
    consoleHasDraft, settingsSnapshot, fillSettings, loadSources, loadDependencies,
    syncDependencyControls, showSetting, savePolicy,
  } = createSettings({
    ...context, syncFrame: () => syncFrame(),
    onSourcesChanged() {
      renderInstalled();
      renderCatalog();
    },
  });
  const { returnToLogin, syncFrame, renderNavigation, resumeRoute } =
    createNavigation({ ...context, showSetting, consoleHasDraft });
  const { renderInstalled, renderCatalog, renderMetrics } = createPlugins({
    ...context, install, startInstallation, lifecycle, renderSchedulerHealth, savePolicy,
  });

  function notice(text, error = false, pending = false) {
    const dialog = document.querySelector("dialog[open]");
    if (dialog) {
      let status = dialog.querySelector(".dialog-status");
      if (!status) { status = node("p"); status.setAttribute("role", "status"); dialog.append(status); }
      status.className = "dialog-status" + (error ? " error" : "");
      status.textContent = text;
    }
    const toast = node("div", undefined, "toast" + (error ? " error" : "") + (pending ? " pending" : ""));
    toast.setAttribute("role", error ? "alert" : "status");
    const close = node("button", undefined, "icon-button");
    close.type = "button";
    close.setAttribute("aria-label", "关闭通知");
    close.title = "关闭通知";
    close.append(icon("x"));
    close.onclick = () => toast.remove();
    toast.append(icon(pending ? "loader-circle" : error ? "circle-alert" : "circle-check"), node("span", text), close);
    $("notifications").append(toast);
    while ($("notifications").childElementCount > 3) $("notifications").firstElementChild.remove();
    icons();
    if (!pending && !error) setTimeout(() => toast.remove(), 6000);
    return toast;
  }

  async function api(path, body, method, requestOptions = {}) {
    const resolvedMethod = body !== undefined ? (method || "POST") : (method || "GET");
    const isReadOnlyGet = resolvedMethod === "GET" && body === undefined;
    const options = { headers: { "X-TaskDock-Token": token }, cache: "no-store" };
    if (body !== undefined) {
      options.method = resolvedMethod;
      if (body instanceof FormData) options.body = body;
      else {
        options.headers["Content-Type"] = "application/json";
        options.body = JSON.stringify(body);
      }
    } else if (method) {
      options.method = resolvedMethod;
    }
    if (
      path === "modules" &&
      isReadOnlyGet &&
      state.modulesLoaded &&
      moduleETag &&
      !requestOptions.bypassETag
    ) {
      options.headers["If-None-Match"] = moduleETag;
    }
    const { bypassETag, ...controls } = requestOptions;
    if (path === "modules" && isReadOnlyGet) {
      options.validate = value => ["installed", "catalog", "updates", "pending"].every(key =>
        Array.isArray(value[key]) && value[key].every(row => row && typeof row === "object")) &&
        value.origins && typeof value.origins === "object";
      if (options.headers["If-None-Match"]) options.onNotModified = () => state.modules;
      options.onETag = etag => { moduleETag = etag; };
    }
    if (path === "modules" && body?.background) options.validate = value => typeof value.job === "string" && value.job;
    if (path === "installations") options.validate = ({ job }) => job === null ||
      (typeof job?.id === "string" && Array.isArray(job.logs) &&
        ["running", "cancelling", "succeeded", "failed", "cancelled"].includes(job.state));
    if (path === "settings") options.validate = value => ["system", "light", "dark"].includes(value.theme);
    if (path === "scheduler-health") options.allowEmpty = true;
    if (!isReadOnlyGet && ["modules", "packages/upload", "updates", "dependencies/check"].includes(path))
      options.timeoutMs = 120000;
    const data = await request("/api/" + path, {
      ...options, ...controls,
      onSession(code) { if (code === "login_required") returnToLogin(); },
    });
    if (data.error && Object.keys(data).length === 1) throw new Error(data.error);
    return data;
  }

  async function run(button, action) {
    if (state.actionBusy || state.installationBusy) {
      notice("正在执行其他操作，请稍后再试");
      return;
    }
    state.actionBusy = true;
    document.body.dataset.actionBusy = "true";
    button.disabled = true;
    const progress = notice("正在处理，请稍候…", false, true);
    try {
      const result = await action();
      if (result !== false)
        notice(result?.message || (result?.delayed ? "已延迟更新：" + result.reason : "操作已完成"));
      lastSignature = null;
    } catch (error) {
      notice(error.message, true);
    } finally {
      progress.remove();
      button.disabled = false;
      state.actionBusy = false;
      delete document.body.dataset.actionBusy;
    }
    void refresh().catch(() => {});
  }

  function button(label, action) {
    const el = node("button", label);
    el.type = "button";
    el.onclick = () => run(el, action);
    return el;
  }

  function confirmAction(title, detail, items = [], labels = {}) {
    const dialog = $("confirmation");
    $("confirm-title").textContent = title;
    $("confirm-detail").textContent = detail;
    dialog.querySelector('[value="confirm"]').textContent = labels.confirm || "确认";
    dialog.querySelector('[value="cancel"]').textContent = labels.cancel || "取消";
    $("confirm-plan").replaceChildren(
      ...items.map((item) => node("li", `${item.title} · ${item.version}`)),
    );
    return new Promise((resolve) => {
      dialog.onclose = () => resolve(dialog.returnValue === "confirm");
      dialog.returnValue = "cancel";
      dialog.showModal();
    });
  }

  async function lifecycle(item, action) {
    const { plan } = await api("plan", { id: item.id, action });
    if (
      !(await confirmAction(
        action === "start" ? "启动模块" : "停止模块",
        action === "start"
          ? "将按以下顺序启动模块及尚未启用的依赖。"
          : "将先停止调用方，再停止所选模块。",
        plan,
      ))
    )
      return false;
    return api("modules", { id: item.id, action, plan });
  }

  function applyCoreState({ fetchedSettings, snapshot, job, installReqSeq, data, nextETag }) {
    if (fetchedSettings) {
      fillSettings(fetchedSettings, snapshot);
      lastSignature = null;
    }
    state.modules = data;
    commitInstallation(job, installReqSeq, false);
    state.modulesLoaded = true;
    const signature = JSON.stringify(data);
    if (signature !== lastSignature) {
      renderNavigation();
      renderInstalled();
      renderCatalog();
      renderMetrics();
      lastSignature = signature;
    } else resumeRoute();
    setHealth(data.degraded ? "degraded" : "ok");
    $("connection-banner").hidden = true;
    $("connection-message").textContent = "";
    moduleETag = nextETag;
  }

  resilience.registerPartition({
    id: "core",
    critical: true,
    timeoutMs: 8000,
    baseIntervalMs: () => (state.installationBusy ? 2000 : 5000),
    async run({ signal, timeoutMs, isCurrent }) {
      let fetchedSettings = null;
      let snapshot;
      if (!state.settingsLoaded) {
        snapshot = settingsSnapshot();
        fetchedSettings = await api("settings", undefined, "GET", { timeoutMs, signal });
        if (!isCurrent()) return null;
      }
      const { job, seq: installReqSeq } = await readInstallation();
      if (!isCurrent()) return null;
      let nextETag = moduleETag;
      const data = await api("modules", undefined, "GET", {
        timeoutMs,
        signal,
        onETag: (etag) => {
          nextETag = etag;
        },
      });
      if (!isCurrent()) return null;
      return { fetchedSettings, snapshot, job, installReqSeq, data, nextETag };
    },
    onSuccess(result) {
      if (result) applyCoreState(result);
    },
    onError(error, meta) {
      setHealth("offline");
      const retrySeconds = Math.max(1, Math.round((meta?.nextDelayMs ?? 5000) / 1000));
      $("connection-message").textContent =
        `服务连接异常（连续失败 ${meta?.consecutiveFailures ?? 1} 次，${retrySeconds} 秒后自动重试）：${error?.message || "请求失败"}`;
      $("connection-banner").hidden = false;
    },
  });

  resilience.registerPartition({
    id: "timeline",
    isActive: () => state.navigationRoute === "overview",
    critical: false,
    timeoutMs: 10000,
    baseIntervalMs: 5000,
    run: ({ signal, timeoutMs }) => api("timeline", undefined, "GET", { timeoutMs, signal }),
    onSuccess(data) {
      hideDegradedStatus("timeline-status");
      renderTimeline(data);
    },
    onError(error, meta) {
      showDegradedStatus("timeline-status", "任务时间线", error, meta, "timeline");
    },
  });

  resilience.registerPartition({
    id: "about",
    critical: false,
    timeoutMs: 10000,
    baseIntervalMs: 5000,
    loadOnce: true,
    run: ({ signal, timeoutMs }) => api("about", undefined, "GET", { timeoutMs, signal }),
    onSuccess(about) {
      hideDegradedStatus("overview-events-status");
      hideDegradedStatus("about-status");
      renderAbout(about);
    },
    onError(error, meta) {
      showDegradedStatus("overview-events-status", "更新与运行记录", error, meta, "about");
      showDegradedStatus("about-status", "框架信息", error, meta, "about");
    },
  });

  resilience.registerPartition({
    id: "scheduler-health",
    isActive: () => state.navigationRoute === "overview" || state.navigationRoute === "plugins",
    critical: false,
    timeoutMs: 8000,
    baseIntervalMs: 5000,
    run: ({ signal, timeoutMs }) =>
      api("scheduler-health", undefined, "GET", { timeoutMs, signal }),
    onSuccess(data) {
      hideDegradedStatus("overview-scheduler-status");
      hideDegradedStatus("plugins-scheduler-status");
      const schedulerHealth = data && typeof data === "object" && !Array.isArray(data) ? data : {};
      renderSchedulerHealth({ data: schedulerHealth });
    },
    onError(error, meta) {
      showDegradedStatus("overview-scheduler-status", "自治调度健康状态", error, meta, "scheduler-health");
      showDegradedStatus("plugins-scheduler-status", "自治调度健康状态", error, meta, "scheduler-health");
    },
  });

  async function refresh({ force = true, includeLoadOnce = true } = {}) {
    refreshingCount += 1;
    document.body.dataset.refreshing = "true";
    try {
      const summary = await resilience.refreshAll({
        force,
        resetBackoff: force,
        includeLoadOnce,
        reason: "manual",
      });
      if (summary.criticalError) throw summary.criticalError;
      return summary;
    } finally {
      refreshingCount = Math.max(0, refreshingCount - 1);
      if (refreshingCount === 0) delete document.body.dataset.refreshing;
    }
  }

  icons();
  syncDependencyControls();

  $("retry-connection").onclick = async () => {
    const retryBtn = $("retry-connection");
    retryBtn.disabled = true;
    try {
      await refresh({ force: true, includeLoadOnce: true });
    } catch (_) {
      // Core failure status is updated in-place on #connection-banner.
    } finally {
      retryBtn.disabled = false;
    }
  };

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      resilience.handleHidden();
    } else {
      void resilience.handleResume("visibility");
    }
  });

  window.addEventListener("online", () => {
    if (!document.hidden) {
      void resilience.handleResume("online");
    }
  });

  await Promise.allSettled([
    loadSources({ timeoutMs: 8000 }),
    loadDependencies({ timeoutMs: 8000 }),
    refresh({ force: true, includeLoadOnce: true }),
  ]);
}

const meta = globalThis.document?.querySelector('meta[name="taskdock-token"]');
if (meta) init(meta.content).catch(error => {
  $("connection-message").textContent = error.message;
  $("connection-banner").hidden = false;
});
