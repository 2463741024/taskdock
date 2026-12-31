const assetQuery = new URL(import.meta.url).search;
const { byId: $, icons, icon, node } = await import(`./console-view.js${assetQuery}`);
const { createPartitionController, request } = await import(`./resilience.js${assetQuery}`);

const token = document.querySelector('meta[name="taskdock-token"]').content;
const titles = {
  overview: "总览",
  game: "米游社",
  accounts: "米游社账号",
  sign: "米游社签到",
  redeem: "原神兑换码",
  ai: "AI 签到工具",
  stats: "统计与日志",
  plugins: "插件管理",
  settings: "设置",
  mail: "邮件设置",
  about: "关于",
};
let state = {
  installed: [],
  catalog: [],
  updates: [],
  pending: [],
  origins: {},
};
let settings = null,
  settingsLoaded = false,
  sourcesLoaded = false,
  sourcesSeq = 0,
  sourcesInFlight = null,
  dependenciesLoaded = false,
  dependenciesSeq = 0,
  dependenciesInFlight = null,
  installationSeq = 0,
  committedInstallationSeq = 0,
  schedulerHealth = {},
  sourceRows = [],
  lastSignature,
  lastTimelineSignature,
  lastSchedulerSignature,
  moduleETag,
  refreshingCount = 0,
  actionBusy = false;
const systemTheme = matchMedia("(prefers-color-scheme: dark)");
let installation = null;
let installationBusy = false;
let cancelPending = false;
const catalogSelections = new Map();
let settingTab = "general";
let sourceSaving = false;
let sourceOriginal = "";
let sourceClosing = false;
const pluginSearch = $("plugin-search");
const updateFilter = $("update-filter");
const statusFilter = $("plugin-status-filter");
const catalogSearch = $("catalog-search");
const catalogInstallFilter = $("catalog-install-filter");
let returningToLogin = false;
let settingsSeq = 0;
let dependencyEdit = 0, dependencyDirty = false;
let deferredRoute = false;
const settingsEdits = new Map();
const dirtySettings = new Set();
const returnRouteKey = "taskdock.return-route";
const frame = $("workspace");
let modulesLoaded = false;
let dependencySettings, dependencyRegistries;
const navigationExpanded = new Map();
let navigationRoute;
let navigationHash = location.hash;
const missedTasks = new Set();
function renderTimeline(data) {
  // The response timestamp changes on every poll, even when the schedule does not.
  const signature = JSON.stringify([data.overdue, data.items, data.errors]);
  if (signature === lastTimelineSignature) return;
  const container = $("task-timeline");
  container.replaceChildren();
  $("timeline-summary").textContent = data.overdue ? `${data.overdue} 项逾期` : "";
  for (const task of data.items) {
    const row = node("div", undefined, "timeline-row");
    const stamp = task.planned_at ? new Date(task.planned_at * 1000).toLocaleString("zh-CN", {
      timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
    }) : "待排期";
    row.append(node("time", stamp), node("span", task.title),
      node("span", task.label, "timeline-state " + task.state));
    container.append(row);
    const key = task.key + ":" + task.planned_at;
    if (task.state === "overdue" && !missedTasks.has(key)) {
      missedTasks.add(key);
      notice(task.title + " 已超过计划时间，请检查插件运行状态", true);
    }
  }
  for (const error of data.errors) container.append(node("p", error.message, "muted"));
  if (!data.items.length && !data.errors.length) container.append(node("p", "暂无已启用的任务计划", "muted"));
  lastTimelineSignature = signature;
}
const SAFE_ICON_NAME = /^[a-z0-9-]{1,40}$/;
const NAV_RANK_MIN = -10000;
const NAV_RANK_MAX = 100000;
const MODULE_RANK = Object.freeze({
  "miyoushe-account": 10,
  "automation-workspace": 20,
  "miyoushe-sign": 30,
  "genshin-redeem": 40,
  "starrail-codes": 50,
  "game-updates": 60,
  "genshin-events": 70,
  "genshin-notes": 80,
  "skland-account": 100,
  "skland-sign": 110,
  "ai-checkin": 120,
  "mail-delivery": 130,
});
const MODULE_RANK_FALLBACK = Number.MAX_SAFE_INTEGER;
function normalizeNavRank(value) {
  return Number.isInteger(value) && value >= NAV_RANK_MIN && value <= NAV_RANK_MAX
    ? value
    : null;
}
function resolveInstalledModule(itemOrId) {
  if (typeof itemOrId === "object" && itemOrId) return itemOrId;
  return state.installed.find((row) => row.id === itemOrId) || null;
}
function moduleRank(itemOrId) {
  const id = typeof itemOrId === "string" ? itemOrId : itemOrId?.id;
  const item = resolveInstalledModule(itemOrId);
  const declared = normalizeNavRank(item?.nav_rank);
  if (declared !== null) return declared;
  return id && Object.hasOwn(MODULE_RANK, id) ? MODULE_RANK[id] : MODULE_RANK_FALLBACK;
}
function compareModules(a, b) {
  const idA = typeof a === "string" ? a : String(a?.id ?? "");
  const idB = typeof b === "string" ? b : String(b?.id ?? "");
  return moduleRank(a) - moduleRank(b) || idA.localeCompare(idB);
}
function compareModuleIds(a, b) {
  return compareModules(a, b);
}
const legacyPlatforms = {
  "miyoushe-account": "miyoushe", "miyoushe-sign": "miyoushe",
  "genshin-redeem": "miyoushe",
  "genshin-events": "miyoushe", "starrail-codes": "miyoushe",
  "skland-account": "skland", "skland-sign": "skland",
};
const platformTitles = { miyoushe: "米游社", skland: "森空岛" };
const gameNoticeRoutes = {
  "miyoushe/game-notices": "miyoushe",
  "skland/game-notices": "skland",
};
const defaultGameNotice = "miyoushe/game-notices";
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
    modulesLoaded &&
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
    if (options.headers["If-None-Match"]) options.onNotModified = () => state;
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
  if (actionBusy || installationBusy) {
    notice("正在执行其他操作，请稍后再试");
    return;
  }
  actionBusy = true;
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
    actionBusy = false;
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
function applyTheme(themeOverride) {
  const theme = themeOverride ?? (dirtySettings.has("theme") ? $("settings").elements.theme.value : settings?.theme);
  document.documentElement.dataset.theme =
    theme === "system"
      ? systemTheme.matches
        ? "dark"
        : "light"
      : theme || "light";
  syncFrame();
}
systemTheme.addEventListener("change", () => { if (settings) applyTheme(); });
function canLeaveFrame() {
  return frame.hidden || frame.contentDocument?.dispatchEvent(
    new Event("taskdock:before-navigate", { cancelable: true }),
  ) !== false;
}
function frameHasDraft() {
  return !frame.hidden && frame.contentDocument && frame.contentWindow?.TaskDockRequest?.isDirty();
}
function consoleHasDraft() {
  return dirtySettings.size || dependencyDirty || ($("source-dialog").open && sourceChanged());
}
let sessionNotice;
function sessionWarning(message) {
  if (sessionNotice?.isConnected && sessionNotice.textContent === message) return;
  sessionNotice?.remove();
  sessionNotice = notice(message, true);
}
function returnToLogin() {
  if (returningToLogin) return;
  if (consoleHasDraft() || frameHasDraft() || !canLeaveFrame()) {
    sessionWarning("登录已失效，有未保存的修改。请保留草稿后刷新登录。");
    return;
  }
  returningToLogin = true;
  if (location.hash) sessionStorage.setItem(returnRouteKey, location.hash);
  location.replace("/access/login");
}
const sessionReloads = new Map();
const reloadingDocuments = new WeakSet();
window.addEventListener("message", event => {
  if (event.origin !== location.origin || event.source !== frame.contentWindow || frame.hidden) return;
  const { type, code, plugin, documentAt } = event.data || {};
  if (type !== "taskdock-session-expired" ||
      !["login_required", "plugin_session_expired"].includes(code) ||
      typeof plugin !== "string" || !/^[a-z0-9-]+$/.test(plugin)) return;
  const src = frame.getAttribute("src");
  if (!src?.startsWith(`/m/${plugin}/?`) || frame.contentDocument?.location.pathname !== `/m/${plugin}/` ||
      frame.contentWindow.performance.timeOrigin !== documentAt ||
      !state.installed.some(item => item.id === plugin && item.active && !item.stopping)) return;
  if (code === "login_required") returnToLogin();
  else {
    const last = sessionReloads.get(plugin);
    if (reloadingDocuments.has(frame.contentDocument)) return;
    if (last !== undefined && performance.now() - last < 60000) {
      sessionWarning("插件会话反复失效，请保留草稿后手动刷新页面。");
      return;
    }
    if (frameHasDraft() || !canLeaveFrame()) {
      sessionWarning("插件会话已失效，有未保存的修改。请保留草稿后刷新页面。");
      return;
    }
    sessionReloads.set(plugin, performance.now());
    reloadingDocuments.add(frame.contentDocument);
    frame.setAttribute("data-loading", "");
    frame.src = src;
  }
});
function syncFrame() {
  const route = location.hash.slice(1) || "overview";
  if (!$("workspace").hidden)
    $("workspace").contentWindow?.postMessage(
      {
        type: "taskdock-view",
        tab: route.startsWith("settings") && settingTab === "mail" ? "mail" : route,
        theme: document.documentElement.dataset.theme,
      },
      location.origin,
    );
}
frame.addEventListener("load", async () => {
  const source = frame.getAttribute("src");
  if (!source) return;
  const doc = frame.contentDocument;
  if (!doc?.head || !doc.location?.pathname.startsWith("/m/")) {
    try { await api("settings", undefined, "GET", { timeoutMs: 8000 }); } catch (_) { /* The API takes care of expired sessions. */ }
    if (frame.getAttribute("src") === source) frame.removeAttribute("data-loading");
    return;
  }
  doc.documentElement.classList.add("taskdock-plugin", "embedded");
  doc.documentElement.dataset.theme = document.documentElement.dataset.theme ||
    (systemTheme.matches ? "dark" : "light");
  const styles = [];
  for (const file of ["ui.css", "plugin-ui.css"]) {
    const link = doc.createElement("link");
    link.rel = "stylesheet";
    link.href = "/static/" + file + assetQuery;
    styles.push(new Promise(resolve => {
      link.onload = link.onerror = resolve;
      doc.head.append(link);
    }));
  }
  const sdk = doc.createElement("script");
  sdk.src = "/static/plugin-ui.js" + assetQuery;
  sdk.onload = syncFrame;
  doc.head.append(sdk);
  const scrollbars = doc.createElement("script");
  scrollbars.src = "/static/scrollbars.js" + assetQuery;
  doc.head.append(scrollbars);
  syncFrame();
  await Promise.all(styles);
  if (frame.contentDocument === doc) frame.removeAttribute("data-loading");
});
function availableRoutes() {
  const running = new Set(
    state.installed
      .filter((item) => item.active && !item.stopping)
      .map((item) => item.id),
  );
  const workspace = state.installed.find(
    (item) => item.id === "automation-workspace" && item.view,
  );
  const parts = (workspace?.version || "0").split(".").map(Number);
  const splitViews = parts[0] > 1 || (parts[0] === 1 &&
    (parts[1] > 2 || (parts[1] === 2 && parts[2] >= 5)));
  const gameUpdates = state.installed.find(
    (item) => item.id === "game-updates" && item.view && running.has(item.id),
  );
  const [major, minor, patch] = (gameUpdates?.version || "0").split(".").map(Number);
  const scopedNotices = major > 1 || (major === 1 && (minor > 0 || patch >= 2));
  return {
    overview: true,
    plugins: true,
    settings: true,
    about: true,
    game: Boolean(
      workspace && !splitViews &&
      ["miyoushe-account", "miyoushe-sign", "genshin-redeem"].some((id) =>
        running.has(id),
      ),
    ),
    accounts: Boolean(workspace && splitViews && running.has("miyoushe-account")),
    sign: Boolean(workspace && splitViews && running.has("miyoushe-sign")),
    redeem: Boolean(workspace && splitViews && running.has("genshin-redeem")),
    ai: Boolean(workspace && running.has("ai-checkin")),
    stats: Boolean(workspace),
    mail: Boolean(workspace && running.has("mail-delivery")),
    [defaultGameNotice]: scopedNotices,
    "skland/game-notices": scopedNotices,
  };
}
function route(manual = false) {
  if (!modulesLoaded) return;
  // A background catalog change must not navigate away from a live draft.
  if (!manual && frameHasDraft()) {
    deferredRoute = true;
    const current = new URL(frame.src);
    const active = state.installed.find(item => current.pathname === `/m/${item.id}/` && item.active && !item.stopping);
    if (!active || current.searchParams.get("v") !== active.sha256)
      sessionWarning("插件状态已变化。请保留未保存的修改，再刷新页面。");
    return;
  }
  deferredRoute = false;
  let key =
    location.hash.slice(1) ||
    (location.pathname === "/plugins" ? "plugins" : "overview");
  const routes = availableRoutes();
  if (key === "game" && !routes.game) {
    key = ["accounts", "sign", "redeem"].find(name => routes[name]) || "overview";
    history.replaceState(null, "", "#" + key);
  }
  if (key === "mail") {
    key = "settings/mail";
    history.replaceState(null, "", "#settings/mail");
  }
  if (key === "settings/game-notices") {
    const active = state.installed.some(item => item.id === "game-updates" && item.view && item.active && !item.stopping);
    key = routes[defaultGameNotice] ? defaultGameNotice : active ? "plugin:game-updates" : "settings/general";
    history.replaceState(null, "", "#" + key);
  }
  if (key === "plugin:game-updates" && routes[defaultGameNotice]) {
    key = defaultGameNotice;
    history.replaceState(null, "", "#" + key);
  }
  const settingsPage = key === "settings" || key.startsWith("settings/");
  if (settingsPage) {
    const requested = key.split("/")[1] || settingTab;
    settingTab = ["general", "updates", "sources", "dependencies", ...(routes.mail ? ["mail"] : [])].includes(requested)
      ? requested : "general";
    key = settingTab === "mail" ? "settings/mail" : "settings";
    if (location.hash.startsWith("#settings/") && !routes.mail && requested === "mail")
      history.replaceState(null, "", "#settings");
    showSetting(settingTab);
  }
  const plugin = key.startsWith("plugin:")
    ? state.installed.find((item) => item.id === key.slice(7) && item.view)
    : null;
  if (!routes[key] && !plugin && !settingsPage) {
    key = "overview";
    history.replaceState(null, "", "#overview");
  }
  const platform = routes[key] && Object.hasOwn(gameNoticeRoutes, key) ? gameNoticeRoutes[key] : null;
  $("page-title").textContent = platform ? platformTitles[platform] + " · 游戏版本提醒" :
    plugin?.title || titles[settingsPage ? "settings" : key];
  document.querySelectorAll("[data-page]").forEach((el) => {
    el.hidden = el.dataset.page !== (settingsPage ? "settings" : key);
  });
  document.querySelectorAll("[data-route]").forEach((el) => {
    const current = el.dataset.route === (settingsPage ? "settings" : key);
    el.toggleAttribute("aria-current", current);
    if (current) el.setAttribute("aria-current", "page");
  });
  document.querySelectorAll(".navigation-group").forEach((group) => {
    const current = Boolean(group.querySelector('[aria-current="page"]'));
    group.querySelector(".navigation-toggle").classList.toggle("has-current", current);
    if (current && navigationRoute !== key) setNavigationExpanded(group, true);
  });
  navigationRoute = key;
  void resilience.syncActive("route");
  navigationHash = location.hash;
  const mail = settingsPage && settingTab === "mail";
  const container = mail ? $("settings-mail") : document.querySelector("main");
  if (frame.parentElement !== container) container.append(frame);
  frame.hidden =
    !mail && !platform && (Boolean(routes[key] && !["game", "accounts", "sign", "redeem", "ai", "stats"].includes(key)) ||
    (!plugin && !routes[key]));
  if (!frame.hidden) {
    const module =
      (platform ? state.installed.find(item => item.id === "game-updates") : plugin) ||
      state.installed.find((item) => item.id === "automation-workspace");
    const params = new URLSearchParams({ embedded: "1", v: module.sha256 });
    if (platform) params.set("platform", platform);
    const src = "/m/" + encodeURIComponent(module.id) + "/?" + params;
    if (frame.getAttribute("src") !== src) {
      frame.setAttribute("data-loading", "");
      frame.src = src;
    }
    else syncFrame();
  } else frame.removeAttribute("src");
}
const narrowNavigation = matchMedia("(max-width: 760px)");
function setMobileNavigation(open, restoreFocus = false) {
  const trigger = $("open-navigation");
  const wasOpen = trigger.getAttribute("aria-expanded") === "true";
  open = open && narrowNavigation.matches;
  document.body.classList.toggle("navigation-open", open);
  document.querySelector(".content").inert = open;
  $("sidebar").inert = narrowNavigation.matches && !open;
  $("navigation-backdrop").hidden = !open;
  trigger.setAttribute("aria-expanded", String(open));
  if (open) $("close-navigation").focus();
  else if (wasOpen && restoreFocus && narrowNavigation.matches) trigger.focus();
}
narrowNavigation.addEventListener("change", () => setMobileNavigation(false));
setMobileNavigation(false);
$("open-navigation").addEventListener("click", () => setMobileNavigation(true));
$("close-navigation").addEventListener("click", () => setMobileNavigation(false, true));
$("navigation-backdrop").addEventListener("click", () => setMobileNavigation(false, true));
addEventListener("keydown", (event) => {
  if (event.key === "Escape" && document.body.classList.contains("navigation-open")) {
    setMobileNavigation(false, true);
    return;
  }
  if (navigationRoute !== "plugins" || event.isComposing || document.querySelector("dialog[open]") ||
      document.body.classList.contains("navigation-open")) return;
  const search = $("installed-panel").hidden ? catalogSearch : pluginSearch;
  if (event.key === "/" && !event.ctrlKey && !event.metaKey && !event.altKey &&
      !document.activeElement?.matches("input, textarea, select") &&
      !document.activeElement?.isContentEditable) {
    event.preventDefault();
    search.focus();
  } else if (event.key === "Escape" && event.target === search && search.value) {
    event.preventDefault();
    search.value = "";
    search.dispatchEvent(new Event("input", { bubbles: true }));
  }
});
addEventListener("hashchange", () => {
  if (location.hash !== navigationHash && (!canLeaveFrame() ||
      (frameHasDraft() && !confirm("插件有未保存的修改，确定离开？")))) {
    history.replaceState(null, "", navigationHash || location.pathname + location.search);
    return;
  }
  route(true);
  setMobileNavigation(false, true);
  $("page-content").scrollTop = 0;
  if (!frame.hidden && frame.contentDocument?.scrollingElement)
    frame.contentDocument.scrollingElement.scrollTop = 0;
});
document.addEventListener("click", (event) => {
  const el = event.target.closest("[data-route],[data-go]");
  if (el) {
    const destination = el.dataset.route || el.dataset.go;
    if (location.hash === "#" + destination) setMobileNavigation(false, true);
    else location.hash = destination;
  }
});
$("sidebar").querySelector(".brand").addEventListener("click", () => {
  if (location.hash === "#overview") setMobileNavigation(false, true);
});
function setNavigationExpanded(group, expanded) {
  const toggle = group.querySelector(".navigation-toggle");
  toggle.setAttribute("aria-expanded", String(expanded));
  group.querySelector(".navigation-children").hidden = !expanded;
  navigationExpanded.set(group.dataset.group, expanded);
}
function renderNavigation() {
  const routes = availableRoutes();
  document.querySelector('[data-setting="mail"]').hidden = !routes.mail;
  for (const [key, visible] of Object.entries(routes)) {
    const el = document.querySelector(`[data-route="${key}"]`);
    if (el) el.hidden = !visible;
  }
  const groups = new Map();
  const standalone = [];
  const add = (id, title, entry) => {
    if (!groups.has(id)) groups.set(id, { title, entries: [] });
    if (entry.title.startsWith(title) && entry.title.length > title.length)
      entry = { ...entry, title: entry.title.slice(title.length).trim() || entry.title };
    groups.get(id).entries.push(entry);
  };
  if (routes.game)
    add("miyoushe", "米游社", {
      route: "game", title: "账号、签到与兑换", icon: "gamepad-2", module: "automation-workspace",
    });
  for (const [route, title, icon, module] of [
    ["accounts", "账号管理", "users", "miyoushe-account"],
    ["stats", "统计与日志", "chart-no-axes-combined", "automation-workspace"],
    ["sign", "社区及各游戏签到", "calendar-check", "miyoushe-sign"],
    ["redeem", "原神兑换码", "ticket", "genshin-redeem"],
  ]) {
    if (routes[route]) add("miyoushe", "米游社", { route, title, icon, module });
  }
  for (const item of [...state.installed].sort(compareModules)) {
    if (!item.view || !item.active || item.stopping || item.id === "automation-workspace") continue;
    if (item.id === "game-updates" && routes[defaultGameNotice]) continue;
    const group = item.navigation?.group || (Object.hasOwn(legacyPlatforms, item.id) ? legacyPlatforms[item.id] : undefined);
    const entry = {
      route: "plugin:" + item.id, title: item.title, icon: pluginIcon(item), module: item.id,
    };
    const groupTitle = group
      ? (Object.hasOwn(platformTitles, group) ? platformTitles[group] : item.navigation?.group_title)
      : undefined;
    if (group && groupTitle) add(group, groupTitle, entry);
    else standalone.push(entry);
  }
  for (const [route, platform] of Object.entries(gameNoticeRoutes))
    if (routes[route]) add(platform, platformTitles[platform], {
      route, title: "游戏版本提醒", icon: "bell",
      module: platform === "miyoushe" ? "game-updates" : null,
    });
  const byModule = (a, b) =>
    compareModuleIds(a.module || a.route, b.module || b.route) || a.route.localeCompare(b.route);
  for (const data of groups.values()) data.entries.sort(byModule);
  standalone.sort(byModule);
  const groupRank = entries => Math.min(...entries.map(entry => moduleRank(entry.module)));
  const link = (entry) => {
    const el = node("button", entry.title);
    el.type = "button";
    el.prepend(icon(entry.icon));
    el.dataset.route = entry.route;
    return el;
  };
  $("platform-navigation").replaceChildren(
    ...[...groups].sort(([a, left], [b, right]) =>
      groupRank(left.entries) - groupRank(right.entries) || a.localeCompare(b)).map(([id, data]) => {
      const group = node("div", undefined, "navigation-group");
      group.dataset.group = id;
      const toggle = node("button", undefined, "navigation-toggle");
      toggle.type = "button";
      toggle.setAttribute("aria-controls", "navigation-group-" + id);
      toggle.append(icon("layers"), node("span", data.title), icon("chevron-right"));
      const children = node("div", undefined, "navigation-children");
      children.id = "navigation-group-" + id;
      children.append(...data.entries.map(link));
      group.append(toggle, children);
      setNavigationExpanded(group, navigationExpanded.get(id) || false);
      toggle.onclick = () => setNavigationExpanded(group, toggle.getAttribute("aria-expanded") !== "true");
      return group;
    }),
  );
  $("plugin-navigation").replaceChildren(...standalone.map(link));
  route();
  icons();
}
function phase(item) {
  return item.stopping ? "停止中" : item.environment_ready === false ? "环境缺失" : item.active ? "运行中" : "已停止";
}
function pluginStatus(item) {
  if (item.error || item.stopping || item.environment_ready === false) return "attention";
  return item.active ? "running" : "stopped";
}
const LEGACY_PLUGIN_ICONS = Object.freeze({
  "automation-workspace": "layout-dashboard", "miyoushe-account": "users", "miyoushe-sign": "calendar-check",
  "genshin-redeem": "ticket", "mail-delivery": "mail", "ai-checkin": "sparkles",
  "genshin-events": "calendar-days", "skland-account": "users", "skland-sign": "calendar-check",
  "service-monitor": "activity", "webpage-monitor": "globe", "game-updates": "rss", "ai-summarizer": "file-text",
});
function pluginIcon(itemOrId) {
  const id = typeof itemOrId === "string" ? itemOrId : itemOrId?.id;
  const item = resolveInstalledModule(itemOrId);
  if (typeof item?.icon === "string" && SAFE_ICON_NAME.test(item.icon)) return item.icon;
  return id && Object.hasOwn(LEGACY_PLUGIN_ICONS, id) ? LEGACY_PLUGIN_ICONS[id] : "puzzle";
}
function filterPlugins(listId, search, matches) {
  if (!modulesLoaded) return;
  const keyword = search.value.trim().toLowerCase();
  let visible = 0;
  for (const row of $(listId).querySelectorAll("article")) {
    row.hidden = !(row.dataset.search.includes(keyword) && matches(row.dataset));
    if (!row.hidden) visible++;
  }
  $(listId + "-empty").hidden = visible > 0;
}
function filterInstalled() {
  const updatesOnly = updateFilter.getAttribute("aria-pressed") === "true";
  filterPlugins("installed", pluginSearch, row =>
    (!updatesOnly || row.update === "true") && (!statusFilter.value || row.status === statusFilter.value));
}
function filterCatalog() {
  const status = catalogInstallFilter.value;
  filterPlugins("catalog", catalogSearch, row =>
    !status || row.installed === String(status === "installed"));
}
function filterEmpty(id, message, reset) {
  const empty = node("p", message, "empty");
  empty.id = id;
  const clear = node("button", "清空筛选");
  clear.type = "button";
  clear.onclick = reset;
  empty.append(" ", clear);
  return empty;
}
function setInstalledFilters(search = "", updates = false, status = "") {
  pluginSearch.value = search;
  updateFilter.setAttribute("aria-pressed", String(updates));
  statusFilter.value = status;
  filterInstalled();
}
function renderInstalled() {
  const list = $("installed"),
    overview = $("overview-modules");
  list.replaceChildren();
  overview.replaceChildren();
  for (const item of [...state.installed].sort(compareModules)) {
    const article = node("article"),
      text = node("div", undefined, "plugin-identity"),
      heading = node("h3", item.title);
    const identity = node("div"), mark = node("span", undefined, "plugin-mark");
    mark.append(icon(pluginIcon(item)));
    identity.append(heading);
    const badge = node(
      "span",
      phase(item),
      "badge status-cell" + (item.active ? "" : " stopped"),
    );
    if (item.description) identity.append(node("p", item.description));
    if (item.error) identity.append(node("div", item.error, "error"));
    text.append(mark, identity);
    const controls = node("div", undefined, "actions");
    if (!item.active && (item.environment_ready === false || item.error))
      controls.append(button(item.error ? "修复插件" : "修复环境", () => startInstallation({ action: "prepare", id: item.id })));
    const viewRoute = item.id === "automation-workspace" ? "stats" : "plugin:" + item.id;
    if (item.view)
      controls.append(
        button("打开", () => {
          $("plugin-dialog").close();
          location.hash = viewRoute;
          return false;
        }),
      );
    const lifecycleButton = button(item.active ? "停止" : "启用", () =>
        lifecycle(item, item.active ? "stop" : "start"),
    );
    lifecycleButton.prepend(icon(item.active ? "square" : "play"));
    const rowActions = node("div", undefined, "actions");
    rowActions.append(lifecycleButton);
    const candidate = state.updates.find((row) => row.id === item.id);
    if (candidate) {
      const upgrade = button("", () => install(candidate));
      upgrade.className = "icon-button";
      upgrade.title = "更新至 " + candidate.version;
      upgrade.setAttribute("aria-label", "更新" + item.title);
      upgrade.append(icon("arrow-up"));
      rowActions.prepend(upgrade);
    }
    const policy = node("select", undefined, "policy");
    policy.setAttribute("aria-label", item.title + "更新策略");
    for (const [value, label] of Object.entries({
      inherit: "跟随全局",
      notify: "仅检查提醒",
      auto: "自动更新",
      fixed: "固定版本",
    }))
      policy.add(new Option(label, value));
    policy.value = settings?.policies?.[item.id] || "inherit";
    policy.onchange = () =>
      run(policy, async () => {
        if (!settings) {
          policy.value = "inherit";
          throw new Error("设置尚未加载完成，请稍后重试");
        }
        try {
          settingsSeq++;
          settings = await api("settings", {
            policies: { ...(settings.policies || {}), [item.id]: policy.value },
          });
          settingsLoaded = true;
        } catch (error) {
          policy.value = settings?.policies?.[item.id] || "inherit";
          throw error;
        }
      });
    const policyLabel = node("label", undefined, "setting-row");
    policyLabel.append(node("span", "更新策略"), policy);
    const origin = node("select");
    origin.setAttribute("aria-label", item.title + "更新来源");
    origin.add(new Option("选择更新来源", ""));
    for (const source of [{ id: "local", name: "本地目录" }, ...sourceRows])
      origin.add(new Option(source.name, source.id));
    origin.value = state.origins[item.id] || "";
    origin.onchange = () =>
      run(origin, async () => {
        if (
          await confirmAction(
            "更换更新来源",
            "后续更新将使用所选来源，自动更新不会自行跨来源。",
          )
        )
          try {
            return await api("updates", {
              action: "origin", id: item.id, source: origin.value,
            });
          } catch (error) {
            origin.value = state.origins[item.id] || "";
            throw error;
          }
        origin.value = state.origins[item.id] || "";
        return false;
      });
    const originLabel = node("label", undefined, "setting-row");
    originLabel.append(node("span", "更新来源"), origin);
    controls.append(
      button("卸载", async () => {
        if (
          await confirmAction(
            "卸载 " + item.title,
            "插件数据保留供重装使用。控制台卸载后不会自动装回。",
          )
        )
          { $("plugin-dialog").close(); return api("modules", { id: item.id, action: "remove" }); }
        return false;
      }),
    );
    const detail = node("button", undefined, "icon-button");
    detail.type = "button";
    detail.title = "插件详情与设置";
    detail.setAttribute("aria-label", item.title + "详情");
    detail.append(icon("ellipsis"));
    detail.onclick = () => {
      $("plugin-dialog").querySelector(".dialog-status")?.remove();
      $("plugin-heading").textContent = item.title + " · " + item.version;
      $("plugin-description").textContent = item.description || item.id;
      $("plugin-controls").replaceChildren(policyLabel, originLabel, controls);
      $("plugin-dialog").showModal();
      icons();
    };
    rowActions.append(detail);
    const version = node("span", item.version, "version-cell");
    if (candidate) version.append(node("span", "可更新 " + candidate.version, "update-tag"));
    const sourceId = state.origins[item.id];
    const sourceName = sourceRows.find(source => source.id === sourceId)?.name || ({local: "本地目录", bundled: "镜像随附", cache: "本机缓存"})[sourceId] || "未选择";
    article.dataset.search = (item.title + " " + item.id + " " + (item.description || "")).toLowerCase();
    article.dataset.plugin = item.id;
    article.dataset.version = item.version;
    article.dataset.update = String(Boolean(candidate));
    article.dataset.status = pluginStatus(item);
    article.append(text, version, badge, node("span", sourceName, "origin-cell muted"), rowActions);
    list.append(article);
    const tile = node("article");
    tile.dataset.plugin = item.id;
    const moduleInfo = node("div");
    const moduleStatus = node("span", phase(item), "module-phase");
    moduleStatus.dataset.phase = article.dataset.status;
    const moduleMeta = node("p", undefined, "module-meta");
    moduleMeta.append(node("span", item.version), moduleStatus);
    moduleInfo.append(
      node("h3", item.title),
      moduleMeta,
    );
    if (item.error) moduleInfo.append(node("div", item.error, "error"));
    tile.append(moduleInfo);
    const actions = node("div", undefined, "actions");
    if (item.view) {
      const open = node("button", "打开", "module-open");
      open.type = "button";
      open.onclick = () => { location.hash = viewRoute; };
      actions.append(open);
    }
    const overviewLifecycle = button(item.active ? "停止" : "启动", () =>
      lifecycle(item, item.active ? "stop" : "start"),
    );
    overviewLifecycle.classList.add("module-lifecycle");
    actions.append(overviewLifecycle);
    tile.append(actions);
    if (item.last_run && Number.isFinite(item.last_run.at)) {
      const latest = node("div", undefined, "module-last-run");
      latest.title = "最近业务调用：" + item.last_run.operation + "。调用完成不代表签到或兑换成功，业务结果见统计与日志。";
      const runDate = new Date(item.last_run.at * 1000);
      const stamp = node("time", runDate.toLocaleString("zh-CN", { hour12: false }));
      stamp.dateTime = runDate.toISOString();
      latest.append(node("span", "最近一次", "muted"), node("strong", item.last_run.status,
        item.last_run.status === "调用异常" ? "error" : ""), stamp);
      tile.append(latest);
    }
    overview.append(tile);
  }
  list.append(filterEmpty("installed-empty", "没有符合条件的插件", () => {
    setInstalledFilters();
    pluginSearch.focus();
  }));
  renderSchedulerHealth({ force: true });
  filterInstalled();
  $("installed-count").textContent = state.installed.length;
  icons();
}
pluginSearch.oninput = statusFilter.onchange = filterInstalled;
catalogSearch.oninput = catalogInstallFilter.onchange = filterCatalog;
updateFilter.onclick = () => {
  updateFilter.setAttribute("aria-pressed", String(updateFilter.getAttribute("aria-pressed") !== "true"));
  filterInstalled();
};
$("close-plugin").onclick = () => $("plugin-dialog").close();
const pluginTabs = document.querySelectorAll("[data-plugin-tab]");
function selectPluginTab(selected) {
  pluginTabs.forEach(tab => tab.setAttribute("aria-pressed", String(tab.dataset.pluginTab === selected)));
  $("installed-panel").hidden = selected !== "installed";
  $("catalog-panel").hidden = selected !== "catalog";
}
pluginTabs.forEach(tab => tab.onclick = () => selectPluginTab(tab.dataset.pluginTab));
function openPluginsWithFilter({ tab = "installed", search, updates, status }) {
  selectPluginTab(tab);
  setInstalledFilters(search, updates, status);
  location.hash = "plugins";
}
const metricFilters = {
  all: {},
  running: { status: "running" },
  updates: { updates: true },
  attention: { status: "attention" },
};
document.querySelectorAll(".metric-card").forEach(card => {
  card.onclick = () => openPluginsWithFilter(metricFilters[card.dataset.metricFilter]);
});
$("update-notice").onclick = () =>
  openPluginsWithFilter(state.updates.length ? metricFilters.updates : metricFilters.attention);
async function install(item, upload = {}) {
  const current = upload.installed_version === undefined
    ? state.installed.find((row) => row.id === item.id)?.version
    : upload.installed_version;
  const comparison = current && item.version.localeCompare(current, "en", { numeric: true });
  const relation = upload.relation || (!current ? "install" : comparison > 0 ? "upgrade"
    : comparison < 0 ? "downgrade" : "reinstall");
  const titles = { install: "安装插件", upgrade: "升级插件", reinstall: "同版本重装插件", downgrade: "降级插件" };
  const versions = current && current !== item.version ? `${current} → ${item.version}` : item.version;
  if (
    !(await confirmAction(
      titles[relation],
      `${item.title} · ${versions}。` +
        (relation === "downgrade" ? "目标版本低于当前已安装版本，确认降级吗？" : "") +
        (item.source === "cache" ? "本机插件包未经来源认证，仅安装你信任的插件。" : "") +
        (current
          ? "受影响的运行中模块会暂时停止并恢复；任务保护期间将延迟执行。"
          : "请先安装所需依赖。"),
    ))
  )
    return false;
  return startInstallation({
    action: "install",
    id: item.id,
    source: item.source,
    version: item.version,
    sha256: item.sha256,
  });
}
$("upload-package").onclick = () => {
  if (actionBusy || installationBusy) { notice("正在执行其他操作，请稍后再上传"); return; }
  $("package-file").click();
};
$("package-file").onchange = async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  event.target.value = "";
  const maxBytes = Number(event.target.dataset.maxBytes);
  if (!file.name.toLowerCase().endsWith(".zip") || file.size === 0 || file.size > maxBytes) {
    notice(`请选择非空且不超过 ${maxBytes} 字节的插件 ZIP 包`, true);
    return;
  }
  await run($("upload-package"), async () => {
    const form = new FormData();
    form.append("file", file);
    const result = await api("packages/upload", form);
    notice("插件包已校验，等待确认安装");
    const installed = await install(result.package, result);
    return installed === false ? { message: "插件包已保存到本机缓存，尚未安装" } : installed;
  });
};
function renderInstallation(job) {
  const previous = installation;
  const changed = previous?.id !== job?.id || previous?.state !== job?.state;
  installation = job;
  if (changed) {
    installationBusy = !!job && ["running", "cancelling"].includes(job.state);
    $("installation-progress").hidden = !job;
    $("installation-progress").setAttribute("aria-busy", String(installationBusy));
  }
  if (!job) return;
  const bar = $("installation-bar");
  const cancel = $("installation-cancel");
  if (changed) {
    $("installation-detail").open = installationBusy || job.state === "failed";
    bar.hidden = !installationBusy;
    cancel.hidden = !installationBusy;
    $("installation-retry").hidden = !["failed", "cancelled"].includes(job.state);
  }
  const disabled = cancelPending || job.state === "cancelling" || !job.cancellable;
  if (cancel.disabled !== disabled) cancel.disabled = disabled;
  const title = state.installed.find(item => item.id === job.module)?.title || job.module;
  const heading = `${title} · ${job.version}`;
  if ($("installation-title").textContent !== heading) $("installation-title").textContent = heading;
  const phase = job.phase +
    (job.total ? ` · ${((job.completed ?? 0) / 1048576).toFixed(1)} / ${(job.total / 1048576).toFixed(1)} MB` : "");
  if ($("installation-phase").textContent !== phase) $("installation-phase").textContent = phase;
  if (changed || previous.total !== job.total || previous.completed !== job.completed) {
    if (job.total) {
      bar.max = job.total;
      bar.value = job.completed ?? 0;
    } else bar.removeAttribute("value");
  }
  const logs = $("installation-logs");
  const text = job.logs.map((line) =>
    `[${new Date(line.at * 1000).toLocaleTimeString("zh-CN")}] ${line.text}`).join("\n");
  if (logs.textContent === text) return;
  const following = logs.scrollHeight - logs.scrollTop - logs.clientHeight < 40;
  logs.textContent = text;
  if (following) logs.scrollTop = logs.scrollHeight;
}
function commitInstallation(job, reqSeq, isWrite = false) {
  if (isWrite) {
    committedInstallationSeq = ++installationSeq;
    renderInstallation(job);
    return true;
  }
  if (reqSeq < committedInstallationSeq) return false;
  committedInstallationSeq = reqSeq;
  renderInstallation(job);
  return true;
}
let installationRead;
async function readInstallation() {
  // Share one GET between the core partition and foreground installer. Never
  // reuse a snapshot that predates an acknowledged submit or cancellation.
  while (installationRead && installationRead.seq < committedInstallationSeq)
    await installationRead.promise.catch(() => {});
  if (!installationRead) {
    const seq = ++installationSeq;
    const promise = api("installations").then(({ job }) => ({ job, seq }))
      .finally(() => { installationRead = null; });
    installationRead = { seq, promise };
  }
  return installationRead.promise;
}
const installingIds = new Set();
async function startInstallation(payload) {
  if (installingIds.has(payload.id)) throw new Error("该插件正在更新，请稍后重试");
  installingIds.add(payload.id);
  try {
    const result = await submitInstallation(payload);
    if (payload.action === "install" && result?.delayed && result.reason_code === "missing_update_guard" &&
        result.can_stop_update === true && result.confirmation &&
        Array.isArray(result.affected) && result.affected.length &&
        result.affected.every(id => typeof id === "string" && id) &&
        await confirmAction(`停止并更新插件：${payload.id}`,
          `部分插件缺少定时任务保护接口。是否停止相关插件并立即更新？更新后将恢复：${result.affected.join("、")}`)) {
      return await submitInstallation({ ...payload, stop_update: true, confirmation: result.confirmation });
    }
    return result;
  } finally {
    installingIds.delete(payload.id);
  }
}
async function submitInstallation(payload) {
  const response = await api("modules", { ...payload, background: true });
  committedInstallationSeq = ++installationSeq;
  while (true) {
    let job, seq;
    try {
      ({ job, seq } = await readInstallation());
    } catch (error) {
      error.statusUnknown = true;
      error.message = `安装结果未知，请查看安装日志：${error.message}`;
      throw error;
    }
    if (!commitInstallation(job, seq, false)) continue;
    if (!job || job.id !== response.job) {
      const error = new Error("安装任务已变化，安装结果未知，请查看安装日志");
      error.statusUnknown = true;
      throw error;
    }
    if (job.state === "succeeded") return job.result;
    if (["failed", "cancelled"].includes(job.state)) {
      const error = new Error(job.error || job.phase);
      error.cancelled = job.state === "cancelled";
      throw error;
    }
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
}
$("batch-update").onclick = event => run(event.currentTarget, async () => {
  const candidates = [...state.updates];
  if (!candidates.length || !await confirmAction("更新全部插件", `依次提交 ${candidates.length} 个可用更新，任务保护期间的更新会延迟。`)) return false;
  const status = $("batch-status");
  status.hidden = false;
  const results = { updated: 0, delayed: 0, failed: 0 };
  for (const [index, item] of candidates.entries()) {
    status.textContent = `更新 ${index + 1}/${candidates.length} · ${item.title}`;
    try {
      const result = await startInstallation({
        action: "install", id: item.id, source: item.source, version: item.version, sha256: item.sha256,
      });
      results[result?.delayed ? "delayed" : "updated"]++;
    } catch (error) {
      results.failed++;
      const message = error.statusUnknown
        ? `${item.title} · 安装结果未知，已暂停后续批量更新：${error.message}`
        : `${item.title} · ${error.message}`;
      notice(message, true);
      if (error.cancelled || error.statusUnknown || error.expired || returningToLogin) {
        results.failed += candidates.length - index - 1;
        break;
      }
    }
  }
  status.textContent = `已更新 ${results.updated} · 已延迟 ${results.delayed} · 未完成 ${results.failed}`;
  return results.failed ? false : { message: status.textContent };
});
$("installation-cancel").onclick = async () => {
  if (!installation || cancelPending) return;
  cancelPending = true;
  $("installation-cancel").disabled = true;
  try {
    const { job } = await api("installations", { action: "cancel", id: installation.id });
    commitInstallation(job, installationSeq, true);
  } catch (error) { notice(error.message, true); }
  finally {
    cancelPending = false;
    $("installation-cancel").disabled = !installation?.cancellable || installation.state === "cancelling";
  }
  void resilience.retryPartition("core");
};
$("installation-retry").onclick = (event) =>
  run(event.currentTarget, () => startInstallation(installation.request));
function renderCatalog() {
  const list = $("catalog");
  list.replaceChildren();
  const sourceNames = {
    local: "本地目录",
    bundled: "镜像随附",
    cache: "本机缓存",
    ...Object.fromEntries(sourceRows.map((row) => [row.id, row.name])),
  };
  const enabled = new Set(
    sourceRows.filter((row) => row.enabled).map((row) => row.id),
  );
  const versions = new Map();
  for (const item of state.catalog.filter(
    (item) =>
      !item.retired &&
      (enabled.has(item.source) ||
        ["local", "bundled", "cache"].includes(item.source)),
  )) {
    const key = item.id + "/" + item.version + "/" + item.sha256;
    if (!versions.has(key)) versions.set(key, { key, item, sources: [] });
    const sources = versions.get(key).sources;
    if (!sources.includes(item.source)) sources.push(item.source);
  }
  const rows = [...versions.values()].sort(
    (a, b) =>
      a.item.id.localeCompare(b.item.id) ||
      b.item.version.localeCompare(a.item.version, "en", { numeric: true }),
  );
  const groups = new Map();
  for (const row of rows) {
    if (!groups.has(row.item.id)) groups.set(row.item.id, []);
    groups.get(row.item.id).push(row);
  }
  for (const [id, releases] of groups) {
    const latest = releases[0].item;
    const article = node("article"),
      text = node("div");
    const existing = state.installed.find((row) => row.id === id);
    article.dataset.search = [id, ...releases.flatMap(({ item }) => [item.title, item.version, item.description])]
      .join(" ").toLowerCase();
    article.dataset.installed = String(Boolean(existing));
    const summary = node("p",
      `${existing ? "当前 " + existing.version + " · " : ""}${releases.length} 个可选版本`);
    const description = node("p");
    const dependencies = node("p");
    text.append(node("h3", latest.title), summary, description, dependencies);
    const actions = node("div", undefined, "actions");
    const version = node("select", undefined, "catalog-version");
    version.setAttribute("aria-label", latest.title + "版本");
    for (const release of releases) {
      const sameVersion = releases.filter((row) => row.item.version === release.item.version).length > 1;
      const label = release.item.version + (sameVersion ? " · " + release.item.sha256.slice(0, 8) : "") +
        (release.item.sha256 === existing?.sha256 ? "（当前）" : "");
      version.add(new Option(label, release.key));
    }
    const saved = catalogSelections.get(id);
    version.value = releases.some((row) => row.key === saved?.key) ? saved.key : releases[0].key;
    const source = node("select", undefined, "catalog-source");
    source.setAttribute("aria-label", latest.title + "安装来源");
    const command = button(existing ? "切换版本" : "安装", () => {
      const selected = releases.find((row) => row.key === version.value);
      return install({ ...selected.item, source: source.value });
    });
    const remember = () => catalogSelections.set(id, { key: version.value, source: source.value });
    const selectRelease = () => {
      const { item, sources } = releases.find((row) => row.key === version.value);
      const preferred = source.value || saved?.source || state.origins[id];
      source.replaceChildren(...sources.map((key) => new Option(sourceNames[key] || key, key)));
      source.value = sources.includes(preferred) ? preferred : sources[0];
      source.disabled = sources.length === 1;
      description.textContent = item.description || "";
      description.hidden = !item.description;
      dependencies.textContent = item.requires.length ? "依赖 " + item.requires.join("、") : "";
      dependencies.hidden = !item.requires.length;
      const current = existing?.sha256 === item.sha256;
      command.textContent = current ? "当前版本" : existing ? "切换版本" : "安装";
      command.disabled = current;
      remember();
    };
    version.onchange = selectRelease;
    source.onchange = remember;
    selectRelease();
    actions.append(version, source, command);
    article.append(text, actions);
    list.append(article);
  }
  $("catalog-count").textContent = groups.size;
  list.append(filterEmpty("catalog-empty", rows.length ? "没有符合条件的模块" : "暂无可安装版本", () => {
    catalogSearch.value = catalogInstallFilter.value = "";
    filterCatalog();
    catalogSearch.focus();
  }));
  filterCatalog();
  const status = state.source_status;
  const github = status?.sources.find(row => row.id === "github");
  const lastOk = github?.last_ok_at
    ? new Date(github.last_ok_at * 1000).toLocaleString("zh-CN") : "暂无成功记录";
  const availability = !github ? "（未配置）" : github.enabled ? "" : "（已停用）";
  $("source-status").hidden = !status;
  if (status) $("source-status").textContent =
    `默认 GitHub 仓库：${github?.repository || status.default_repository}${availability} · 最近成功拉取：${lastOk}`;
  const warnings = { ...state.catalog_errors };
  for (const source of status?.sources || []) {
    if (source.degraded) warnings[source.id] =
      `${source.name} 已降级，目录可能不是最新：${source.error}`;
  }
  $("catalog-warning").textContent = Object.values(warnings).join("；");
  $("catalog-warning").hidden = !$("catalog-warning").textContent;
  $("pending").replaceChildren(
    ...state.pending.map((item) => {
      const row = node("div", undefined, "pending-row");
      row.append(
        node("span", `${item.title} → ${item.version}：${item.reason}`),
      );
      const actions = node("div", undefined, "pending-actions");
      if (item.paused) actions.append(button("重试更新", () =>
        startInstallation({ id: item.id, source: item.source, version: item.version, sha256: item.sha256, action: "install" }),
      ));
      actions.append(
        button("取消更新", () =>
          api("updates", { action: "cancel", id: item.id }),
        ),
      );
      row.append(actions);
      return row;
    }),
  );
  if (!state.pending.length) $("pending").textContent = "暂无延迟更新";
  $("pending-section").hidden = !state.pending.length;
}
function renderEvents(target, events) {
  $(target).replaceChildren(
    ...events.map((item) => {
      const row = node("div", undefined, "event");
      const date = new Date(item.at * 1000);
      const stamp = node("time", date.toLocaleString("zh-CN", { hour12: false }));
      stamp.dateTime = date.toISOString();
      const body = node("div", undefined, "event-body");
      const plugin = state.installed.find(module => module.id === item.module) ||
        state.catalog.find(module => module.id === item.module);
      const name = node("strong", item.module === "framework" ? "TaskDock" : plugin?.title || item.module, "event-module");
      name.title = item.module;
      const message = node("span", undefined, "event-message");
      const action = node("span", item.detail, "event-action");
      const result = node("span", item.status, "event-result" +
        (item.status === "失败" ? " failure" : item.status === "成功" ? " success" : ""));
      message.append(action);
      body.append(name, message);
      row.append(stamp, body, result);
      return row;
    }),
  );
  if (!events.length) $(target).textContent = "暂无运行记录";
}
function renderSources() {
  $("sources").replaceChildren(
    ...sourceRows.map((source) => {
      const row = node("div", undefined, "source-row"),
        text = node("div");
      text.append(
        node("strong", source.name),
        node(
          "p",
          `${source.repository} · ${source.branch} · ${source.enabled ? "已启用" : "已停用"} · ${source.has_token ? "已保存凭据" : "无凭据"}`,
        ),
      );
      const actions = node("div", undefined, "actions");
      const edit = node("button", "编辑");
      edit.type = "button";
      edit.prepend(icon("pencil"));
      edit.onclick = () => openSource(source);
      const remove = button("", async () => {
          if (await confirmAction("删除来源", source.name)) {
            await api("sources", { id: source.id }, "DELETE");
            sourcesLoaded = false;
            void loadSources({ force: true }).catch(error => notice(error.message, true));
            return { message: "插件源已删除" };
          }
          return false;
        });
      remove.className = "icon-button";
      remove.title = "删除插件源";
      remove.setAttribute("aria-label", "删除" + source.name);
      remove.append(icon("trash-2"));
      actions.append(edit, remove);
      row.append(text, actions);
      return row;
    }),
  );
  if (!sourceRows.length) $("sources").append(node("p", "暂无插件源"));
  icons();
}
function syncDependencyControls() {
  const ready = dependenciesLoaded && Boolean(dependencyRegistries);
  const submit = $("dependencies-form")?.querySelector('button[type="submit"]');
  if (submit) submit.disabled = !ready;
  if ($("reset-dependencies")) $("reset-dependencies").disabled = !ready;
}
async function loadSources({ force = false, timeoutMs = 8000 } = {}) {
  if (!force && sourcesInFlight) return sourcesInFlight.promise;
  const seq = ++sourcesSeq;
  const promise = (async () => {
    try {
      const data = await api("sources", undefined, "GET", {
        timeoutMs, retries: 2, isCurrent: () => seq === sourcesSeq,
      });
      if (seq !== sourcesSeq) return;
      sourceRows = data.sources;
      sourcesLoaded = true;
      renderSources();
      if (modulesLoaded) {
        renderInstalled();
        renderCatalog();
      }
    } finally {
      if (sourcesInFlight?.seq === seq) sourcesInFlight = null;
    }
  })();
  sourcesInFlight = { seq, promise };
  return promise;
}
async function loadDependencies({ force = false, timeoutMs = 8000 } = {}) {
  if (!force && dependenciesInFlight) return dependenciesInFlight.promise;
  const seq = ++dependenciesSeq;
  const promise = (async () => {
    try {
      const dependencies = await api("dependencies", undefined, "GET", {
        timeoutMs, retries: 2, isCurrent: () => seq === dependenciesSeq,
      });
      if (seq !== dependenciesSeq) return;
      dependencySettings = dependencies.settings;
      dependencyRegistries = dependencies.registries;
      $("dependency-warning").textContent = dependencies.warning || "";
      $("dependency-warning").hidden = !dependencies.warning;
      dependenciesLoaded = true;
      renderDependencies();
      syncDependencyControls();
    } finally {
      if (dependenciesInFlight?.seq === seq) dependenciesInFlight = null;
    }
  })();
  dependenciesInFlight = { seq, promise };
  return promise;
}
function settingsSnapshot() {
  return { seq: ++settingsSeq, edits: new Map(settingsEdits) };
}
function markSetting({ target }) {
  if (!target.name) return;
  settingsEdits.set(target.name, (settingsEdits.get(target.name) || 0) + 1);
  dirtySettings.add(target.name);
}
$("settings").addEventListener("input", markSetting);
$("settings").addEventListener("change", markSetting);
function fillSettings(data, snapshot, saved = false) {
  if (snapshot.seq !== settingsSeq) return;
  settings = data;
  settingsLoaded = true;
  for (const [key, value] of Object.entries(settings)) {
    if (snapshot.edits.get(key) !== settingsEdits.get(key)) continue;
    if (saved) dirtySettings.delete(key);
    if (dirtySettings.has(key)) continue;
    const field = $("settings").elements[key];
    if (field) {
      if (typeof value === "boolean") field.checked = value;
      else field.value = value;
    }
  }
  applyTheme();
}
function readDependency(kind) {
  const form = $("dependencies-form").elements;
  const source = form[kind + "_source"].value;
  return { source, custom: source === "custom" ? form[kind + "_custom"].value.trim() : "", fallback: form[kind + "_fallback"].checked };
}
function renderDependencies() {
  $("dependency-fields").replaceChildren();
  for (const [kind, title] of [["python", "Python / pip"], ["npm", "Node.js / npm"]]) {
    const group = node("div", undefined, "dependency-group");
    const label = node("label", title + " 镜像源", "setting-row");
    const select = node("select");
    select.name = kind + "_source";
    for (const option of dependencyRegistries[kind]) select.add(new Option(option.name, option.id));
    select.add(new Option("自定义", "custom"));
    select.value = dependencySettings[kind].source;
    label.append(select);
    const customLabel = node("label", "自定义 HTTPS 地址", "setting-row");
    const custom = node("input");
    custom.name = kind + "_custom";
    custom.type = "url";
    custom.maxLength = 1024;
    custom.placeholder = kind === "python" ? "https://example.com/simple/" : "https://registry.example.com/";
    custom.value = dependencySettings[kind].custom;
    customLabel.append(custom);
    const address = node("p", undefined, "muted");
    const sync = () => {
      customLabel.hidden = select.value !== "custom";
      custom.required = select.value === "custom";
      custom.disabled = select.value !== "custom";
      address.textContent = dependencyRegistries[kind].find(item => item.id === select.value)?.url || "";
    };
    select.onchange = sync;
    sync();
    const fallbackLabel = node("label", "安装失败时回退官方源", "setting-row");
    const fallback = node("input");
    fallback.type = "checkbox";
    fallback.name = kind + "_fallback";
    fallback.checked = dependencySettings[kind].fallback;
    fallbackLabel.append(fallback);
    const check = button("测试连接", () => api("dependencies/check", {kind, settings: readDependency(kind)}));
    check.setAttribute("aria-label", "测试" + title + "连接");
    check.prepend(icon("wifi"));
    group.append(label, customLabel, address, fallbackLabel, check);
    $("dependency-fields").append(group);
  }
  icons();
}
$("dependencies-form").addEventListener("input", () => {
  dependencyEdit++;
  dependencyDirty = true;
});
async function saveDependencies(payload) {
  const edit = dependencyEdit;
  const result = await api("dependencies", payload);
  dependenciesSeq++;
  dependencySettings = result.settings;
  dependenciesLoaded = true;
  $("dependency-warning").hidden = true;
  if (edit === dependencyEdit) {
    dependencyDirty = false;
    renderDependencies();
  }
  syncDependencyControls();
}
$("dependencies-form").onsubmit = event => {
  event.preventDefault();
  run(event.submitter, async () => {
    if (!dependenciesLoaded || !dependencyRegistries) {
      throw new Error("依赖配置尚未加载完成，请稍后重试");
    }
    await saveDependencies(Object.fromEntries(["python", "npm"].map(kind => [kind, readDependency(kind)])));
    return {message: "依赖设置已保存，后续插件环境安装生效"};
  });
};
$("reset-dependencies").onclick = event => run(event.currentTarget, async () => {
  if (!dependenciesLoaded || !dependencyRegistries) {
    throw new Error("依赖配置尚未加载完成，请稍后重试");
  }
  if (!await confirmAction("恢复依赖默认设置", "Python 与 npm 将使用官方源，清除自定义地址；已有插件环境不受影响。")) return false;
  await saveDependencies(Object.fromEntries(["python", "npm"].map(kind => [kind, {source:"official", custom:"", fallback:true}])));
  return {message: "依赖下载已恢复官方源"};
});
function formatSchedulerTime(iso) {
  if (!iso || typeof iso !== "string") return "";
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return "";
  return parsed.toLocaleTimeString("zh-CN", { hour12: false });
}

function buildSchedulerHealthNode(entry, { inline = false } = {}) {
  if (!entry || typeof entry !== "object") return null;
  const stateName = entry.scheduler_state;
  const outcome = entry.last_outcome;
  const consecutiveErrors = Number.isFinite(entry.consecutive_errors) ? entry.consecutive_errors : 0;
  let visualState = "unknown";
  let label = "调度：未知";
  if (stateName === "running") {
    visualState = "running";
    label = "调度：运行中";
  } else if (stateName === "degraded") {
    visualState = "degraded";
    label = `调度：连续异常 ${Math.max(1, consecutiveErrors)} 次`;
  } else if (stateName === "stopped") {
    visualState = "stopped";
    label = "调度：已停止";
  } else if (stateName === "idle") {
    if (outcome === "deferred") {
      visualState = "deferred";
      label = "调度：延期等待";
    } else {
      visualState = "ok";
      label = "调度：正常";
    }
  }

  const wrap = node(
    inline ? "span" : "div",
    undefined,
    inline ? "scheduler-health scheduler-health-inline" : "scheduler-health",
  );
  wrap.dataset.schedulerState = visualState;
  const badge = node("span", label, "scheduler-health-badge");
  wrap.append(badge);

  if (visualState === "degraded") {
    if (typeof entry.last_error_type === "string" && entry.last_error_type) {
      wrap.append(node("span", entry.last_error_type, "scheduler-error-type"));
    }
    const lastSuccess = formatSchedulerTime(entry.last_success_at);
    wrap.append(node("span", lastSuccess ? "上次成功 " + lastSuccess : "尚无成功记录", "scheduler-meta"));
  } else if (visualState === "running" && consecutiveErrors > 0) {
    wrap.append(node("span", `此前异常 ${consecutiveErrors} 次`, "scheduler-meta"));
  } else {
    const lastSuccess = formatSchedulerTime(entry.last_success_at);
    if (lastSuccess) {
      wrap.title = "上次调度成功：" + lastSuccess;
    }
  }
  return wrap;
}

function syncSchedulerHealthHost(host, entry, options = {}) {
  const existing = host.querySelector(":scope > .scheduler-health");
  const next = buildSchedulerHealthNode(entry, options);
  if (!next) {
    existing?.remove();
    return false;
  }
  if (existing) existing.replaceWith(next);
  else host.append(next);
  return true;
}

function renderSchedulerHealth({ force = false } = {}) {
  const signature = JSON.stringify(schedulerHealth);
  if (!force && signature === lastSchedulerSignature) return;
  for (const row of $("installed").querySelectorAll("article[data-plugin]")) {
    const host = row.querySelector(".plugin-identity > div");
    if (host) syncSchedulerHealthHost(host, schedulerHealth[row.dataset.plugin]);
  }
  const overview = $("overview-modules");
  for (const tile of overview.querySelectorAll(":scope > article[data-plugin]")) {
    const entry = schedulerHealth[tile.dataset.plugin];
    const metaHost = tile.querySelector(".module-meta");
    const hasEntry = metaHost ? syncSchedulerHealthHost(metaHost, entry, { inline: true }) : false;
    tile.dataset.hasScheduler = hasEntry ? "true" : "false";
  }
  lastSchedulerSignature = signature;
}

function hideDegradedStatus(elementId) {
  const el = $(elementId);
  if (!el) return;
  el.hidden = true;
  el.replaceChildren();
}
function showDegradedStatus(elementId, label, error, meta, partitionId) {
  const el = $(elementId);
  if (!el) return;
  const retrySeconds = Math.max(1, Math.round((meta?.nextDelayMs ?? 5000) / 1000));
  const lastOk = meta?.lastSuccessAt
    ? " · 上次成功 " + new Date(meta.lastSuccessAt).toLocaleTimeString("zh-CN", { hour12: false })
    : "";
  const message = `${label}暂不可用（连续失败 ${meta?.consecutiveFailures ?? 1} 次，${retrySeconds} 秒后重试${lastOk}）：${error?.message || "请求失败"}`;
  const retry = node("button", "重试", "section-retry");
  retry.type = "button";
  retry.onclick = () => {
    retry.disabled = true;
    void resilience.retryPartition(partitionId).finally(() => {
      if (retry.isConnected) retry.disabled = false;
    });
  };
  el.replaceChildren(node("span", message), retry);
  el.hidden = false;
}
function renderAbout(about) {
  $("last-check").textContent = about.last_check
    ? "最近检查：" + new Date(about.last_check * 1000).toLocaleString("zh-CN")
    : "尚未检查";
  renderEvents("overview-events", about.events.slice(0, 8));
  $("about-events").replaceChildren(
    ...(about.releases || []).map((release) => {
      const row = node("article", undefined, "framework-release");
      row.append(
        node(
          "h3",
          "v" + release.version + (release.version === about.version ? " · 当前版本" : ""),
        ),
      );
      const changes = node("ul");
      for (const change of release.changes) changes.append(node("li", change));
      row.append(changes);
      return row;
    }),
  );
  $("about-api").textContent = about.api;
  $("about-last-check").textContent = about.last_check
    ? new Date(about.last_check * 1000).toLocaleString("zh-CN")
    : "尚未检查";
  const repository = $("about-repository");
  const value = String(about.repository ?? "");
  if (repository.textContent !== value) {
    if (/^[A-Za-z0-9][A-Za-z0-9-]*\/(?!\.{1,2}$)[A-Za-z0-9_.-]+$/.test(value)) {
      const link = repository.querySelector("a") || node("a");
      link.textContent = value;
      link.href = `https://github.com/${value}`;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      if (link.parentElement !== repository) repository.replaceChildren(link);
    } else {
      repository.textContent = value;
    }
  }
}
function applyCoreState({ fetchedSettings, snapshot, job, installReqSeq, data, nextETag }) {
  if (fetchedSettings) {
    fillSettings(fetchedSettings, snapshot);
    lastSignature = null;
  }
  state = data;
  commitInstallation(job, installReqSeq, false);
  modulesLoaded = true;
  const signature = JSON.stringify(data);
  if (signature !== lastSignature) {
    renderNavigation();
    renderInstalled();
    renderCatalog();
    renderMetrics();
    lastSignature = signature;
  } else if (deferredRoute && !frameHasDraft()) route();
  setHealth(data.degraded ? "degraded" : "ok");
  $("connection-banner").hidden = true;
  $("connection-message").textContent = "";
  moduleETag = nextETag;
}
function renderMetrics() {
  const statuses = state.installed.map(pluginStatus);
  const attention = statuses.filter(status => status === "attention").length;
  $("batch-update").hidden = !state.updates.length;
  for (const [id, value] of Object.entries({
    installed: state.installed.length,
    active: statuses.filter(status => status === "running").length,
    updates: state.updates.length,
    errors: attention + state.pending.length,
  }))
    $("metric-" + id).textContent = value;
  $("update-count").textContent = state.updates.length || "";
  $("update-notice").hidden = !state.updates.length && !attention;
  $("update-notice").textContent =
    [
      state.updates.length ? `${state.updates.length} 个插件有可用更新` : "",
      attention ? `${attention} 个插件需处理，请查看插件状态` : "",
    ]
      .filter(Boolean)
      .join("；") + "。查看插件管理";
}

// Partitioned recovery controller (D-1 health endpoints can attach via resilience.registerPartition).
const resilience = createPartitionController({ isHidden: () => document.hidden });

resilience.registerPartition({
  id: "core",
  critical: true,
  timeoutMs: 8000,
  baseIntervalMs: () => (installationBusy ? 2000 : 5000),
  async run({ signal, timeoutMs, isCurrent }) {
    let fetchedSettings = null;
    let snapshot;
    if (!settingsLoaded) {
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
  isActive: () => navigationRoute === "overview",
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
  isActive: () => navigationRoute === "overview" || navigationRoute === "plugins",
  critical: false,
  timeoutMs: 8000,
  baseIntervalMs: 5000,
  run: ({ signal, timeoutMs }) =>
    api("scheduler-health", undefined, "GET", { timeoutMs, signal }),
  onSuccess(data) {
    hideDegradedStatus("overview-scheduler-status");
    hideDegradedStatus("plugins-scheduler-status");
    schedulerHealth = data && typeof data === "object" && !Array.isArray(data) ? data : {};
    renderSchedulerHealth();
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
function checkUpdates(trigger) {
  return run(trigger, async () => {
    const result = await api("updates", { action: "check" });
    if (Object.keys(result.errors).length)
      throw new Error(Object.values(result.errors).join("；"));
    return { message: result.updates.length ? `检查完成，发现 ${result.updates.length} 个插件可更新` : "检查完成，暂无可用更新" };
  });
}
for (const id of ["check-updates", "plugins-check-updates"]) {
  $(id).onclick = event => checkUpdates(event.currentTarget);
}
$("refresh-local").onclick = (event) =>
  run(event.currentTarget, () => api("modules", { action: "refresh-local" }));
function showSetting(key) {
  if (key === "sources" && !sourcesLoaded && !sourcesInFlight)
    void loadSources().catch(error => { if (!error.stale) notice(error.message, true); });
  if (key === "dependencies" && !dependenciesLoaded && !dependenciesInFlight)
    void loadDependencies().catch(error => { if (!error.stale) notice(error.message, true); });
  document.querySelectorAll("[data-setting]").forEach((tab) =>
    tab.setAttribute("aria-selected", String(tab.dataset.setting === key)));
  document.querySelectorAll("[data-setting-page]").forEach((page) => {
    page.hidden = page.dataset.settingPage !== key;
  });
  $("settings").hidden = !["general", "updates"].includes(key);
  $("save-settings").hidden = !["general", "updates"].includes(key);
}
document.querySelectorAll("[data-setting]").forEach((el) => {
  el.onclick = () => {
    settingTab = el.dataset.setting;
    location.hash = "settings/" + settingTab;
  };
});
$("settings").onsubmit = (event) => {
  event.preventDefault();
  run(event.submitter, async () => {
    const form = event.currentTarget.elements;
    const payload = {};
    for (const key of ["restore", "startup_check", "check", "auto"])
      payload[key] = form[key].checked;
    payload.theme = form.theme.value;
    payload.interval = Number(form.interval.value);
    payload.guard = Number(form.guard.value);
    const snapshot = settingsSnapshot();
    fillSettings(await api("settings", payload), snapshot, true);
  });
};
if ($("password-form")) $("password-form").onsubmit = async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = event.submitter;
  const message = $("password-message");
  button.disabled = true;
  message.textContent = "";
  try {
    await api("access/password", Object.fromEntries(new FormData(form)));
    form.reset();
    message.className = "";
    message.textContent = "管理员密码已修改，下次登录请使用新密码";
  } catch (error) {
    message.className = "error";
    message.textContent = error.message;
  } finally {
    button.disabled = false;
  }
};
if ($("revoke-sessions")) $("revoke-sessions").onclick = event => run(event.currentTarget, async () => {
  if (!await confirmAction("退出所有其他设备", "其他设备需要重新登录。当前设备继续登录。")) return false;
  await api("access/revoke", {});
  return {message: "其他设备已退出"};
});
$("settings").elements.theme.onchange = (event) => {
  applyTheme(event.target.value);
};
function resetSource() {
  $("source-dialog").querySelector(".dialog-status")?.remove();
  $("source-form").reset();
  $("source-form").elements.id.value = "";
  $("source-form").elements.token.value = "";
  $("source-message").textContent = "";
  sourceOriginal = "";
}
function sourceValues() {
  const form = $("source-form").elements;
  return JSON.stringify({
    id: form.id.value,
    name: form.name.value,
    repository: form.repository.value,
    branch: form.branch.value,
    enabled: form.enabled.checked,
    clear_token: form.clear_token.checked,
  });
}
function sourceChanged() {
  return sourceOriginal !== sourceValues() || $("source-form").elements.token.value.length > 0;
}
async function closeSource() {
  if (sourceSaving || sourceClosing) return;
  sourceClosing = true;
  try {
    if (sourceChanged() && !(await confirmAction("放弃修改？", "插件源有未保存的修改，关闭后将丢弃这些内容。", [],
      { confirm: "放弃修改", cancel: "继续编辑" })))
      return;
    $("source-dialog").close();
  } finally {
    sourceClosing = false;
  }
}
function openSource(source) {
  if (sourceSaving || actionBusy || installationBusy) {
    notice("正在执行其他操作，请稍后再编辑插件源");
    return;
  }
  resetSource();
  const form = $("source-form");
  if (source) {
    for (const key of ["id", "name", "repository", "branch"])
      form.elements[key].value = source[key];
    form.elements.enabled.checked = source.enabled;
  }
  $("source-heading").textContent = source ? "编辑插件源" : "新增插件源";
  $("source-clear-token").hidden = !source?.has_token;
  sourceOriginal = sourceValues();
  $("source-dialog").showModal();
}
$("add-source").onclick = () => openSource();
$("cancel-source").onclick = closeSource;
$("source-dialog").addEventListener("cancel", (event) => {
  event.preventDefault();
  closeSource();
});
$("source-dialog").addEventListener("close", resetSource);
addEventListener("beforeunload", (event) => {
  if (consoleHasDraft()) {
    event.preventDefault();
    event.returnValue = "";
  }
});
$("source-form").onsubmit = async (event) => {
  event.preventDefault();
  if (sourceSaving || actionBusy || installationBusy) return;
  const form = event.currentTarget.elements;
  const payload = Object.fromEntries(
    ["id", "name", "repository", "branch", "token"].map((key) => [
      key,
      form[key].value,
    ]),
  );
  payload.enabled = form.enabled.checked;
  payload.clear_token = form.clear_token.checked;
  form.token.value = "";
  sourceSaving = true;
  actionBusy = true;
  $("source-fields").disabled = true;
  $("save-source").textContent = "保存中…";
  $("source-message").textContent = "";
  try {
    await api("sources", payload);
    sourcesLoaded = false;
    $("source-dialog").close();
    notice("插件源已保存");
    lastSignature = null;
  } catch (error) {
    if ($("source-dialog").open) $("source-message").textContent = error.message;
    else notice("插件源已保存，但刷新失败：" + error.message, true);
  } finally {
    $("source-fields").disabled = false;
    $("save-source").textContent = "保存来源";
    sourceSaving = false;
    actionBusy = false;
  }
  void loadSources({ force: true }).catch(error => { if (!error.stale) notice(error.message, true); });
  void refresh().catch(() => {});
};
async function init() {
  icons();
  syncDependencyControls();
  const returnRoute = sessionStorage.getItem(returnRouteKey);
  sessionStorage.removeItem(returnRouteKey);
  if (!location.hash && returnRoute?.startsWith("#")) history.replaceState(null, "", returnRoute);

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
init().catch((error) => notice(error.message, true));

function setHealth(status) {
  $("runtime-status").dataset.health = status;
  const message = { ok: "运行中", degraded: "需检查", offline: "重连中" }[status];
  if ($("runtime-health").textContent !== message) $("runtime-health").textContent = message;
}
