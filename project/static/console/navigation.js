const assetQuery = new URL(import.meta.url).search;
const {
  TITLES, LEGACY_PLATFORMS, PLATFORM_TITLES, GAME_NOTICE_ROUTES, DEFAULT_GAME_NOTICE,
  availableRoutes, compareModules, moduleRank, pluginIcon,
} = await import(`./metadata.js${assetQuery}`);

export function createNavigation({
  $, node, icon, icons, state, window, document, systemTheme, api, notice, resilience,
  showSetting, consoleHasDraft,
}) {
  const { location, history, sessionStorage } = window;
  let deferredRoute = false;

  const returnRouteKey = "taskdock.return-route";
  const frame = $("workspace");

  const navigationExpanded = new Map();
  let navigationHash = location.hash;

  function canLeaveFrame() {
    return frame.hidden || frame.contentDocument?.dispatchEvent(
      new Event("taskdock:before-navigate", { cancelable: true }),
    ) !== false;
  }
  function frameHasDraft() {
    return !frame.hidden && frame.contentDocument && frame.contentWindow?.TaskDockRequest?.isDirty();
  }

  let sessionNotice;
  function sessionWarning(message) {
    if (sessionNotice?.isConnected && sessionNotice.textContent === message) return;
    sessionNotice?.remove();
    sessionNotice = notice(message, true);
  }
  function returnToLogin() {
    if (state.returningToLogin) return;
    if (consoleHasDraft() || frameHasDraft() || !canLeaveFrame()) {
      sessionWarning("登录已失效，有未保存的修改。请保留草稿后刷新登录。");
      return;
    }
    state.returningToLogin = true;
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
        !state.modules.installed.some(item => item.id === plugin && item.active && !item.stopping)) return;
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
          tab: route.startsWith("settings") && state.settingTab === "mail" ? "mail" : route,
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

  function resumeRoute() {
    if (deferredRoute && !frameHasDraft()) route();
  }

  function route(manual = false) {
    if (!state.modulesLoaded) return;
    // A background catalog change must not navigate away from a live draft.
    if (!manual && frameHasDraft()) {
      deferredRoute = true;
      const current = new URL(frame.src);
      const active = state.modules.installed.find(item => current.pathname === `/m/${item.id}/` && item.active && !item.stopping);
      if (!active || current.searchParams.get("v") !== active.sha256)
        sessionWarning("插件状态已变化。请保留未保存的修改，再刷新页面。");
      return;
    }
    deferredRoute = false;
    let key =
      location.hash.slice(1) ||
      (location.pathname === "/plugins" ? "plugins" : "overview");
    const routes = availableRoutes(state.modules.installed);
    if (key === "game" && !routes.game) {
      key = ["accounts", "sign", "redeem"].find(name => routes[name]) || "overview";
      history.replaceState(null, "", "#" + key);
    }
    if (key === "mail") {
      key = "settings/mail";
      history.replaceState(null, "", "#settings/mail");
    }
    if (key === "settings/game-notices") {
      const active = state.modules.installed.some(item => item.id === "game-updates" && item.view && item.active && !item.stopping);
      key = routes[DEFAULT_GAME_NOTICE] ? DEFAULT_GAME_NOTICE : active ? "plugin:game-updates" : "settings/general";
      history.replaceState(null, "", "#" + key);
    }
    if (key === "plugin:game-updates" && routes[DEFAULT_GAME_NOTICE]) {
      key = DEFAULT_GAME_NOTICE;
      history.replaceState(null, "", "#" + key);
    }
    const settingsPage = key === "settings" || key.startsWith("settings/");
    if (settingsPage) {
      const requested = key.split("/")[1] || state.settingTab;
      state.settingTab = ["general", "updates", "sources", "dependencies", ...(routes.mail ? ["mail"] : [])].includes(requested)
        ? requested : "general";
      key = state.settingTab === "mail" ? "settings/mail" : "settings";
      if (location.hash.startsWith("#settings/") && !routes.mail && requested === "mail")
        history.replaceState(null, "", "#settings");
      showSetting(state.settingTab);
    }
    const plugin = key.startsWith("plugin:")
      ? state.modules.installed.find((item) => item.id === key.slice(7) && item.view)
      : null;
    if (!routes[key] && !plugin && !settingsPage) {
      key = "overview";
      history.replaceState(null, "", "#overview");
    }
    const platform = routes[key] && Object.hasOwn(GAME_NOTICE_ROUTES, key) ? GAME_NOTICE_ROUTES[key] : null;
    $("page-title").textContent = platform ? PLATFORM_TITLES[platform] + " · 游戏版本提醒" :
      plugin?.title || TITLES[settingsPage ? "settings" : key];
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
      if (current && state.navigationRoute !== key) setNavigationExpanded(group, true);
    });
    state.navigationRoute = key;
    void resilience.syncActive("route");
    navigationHash = location.hash;
    const mail = settingsPage && state.settingTab === "mail";
    const container = mail ? $("settings-mail") : document.querySelector("main");
    if (frame.parentElement !== container) container.append(frame);
    frame.hidden =
      !mail && !platform && (Boolean(routes[key] && !["game", "accounts", "sign", "redeem", "ai", "stats"].includes(key)) ||
      (!plugin && !routes[key]));
    if (!frame.hidden) {
      const module =
        (platform ? state.modules.installed.find(item => item.id === "game-updates") : plugin) ||
        state.modules.installed.find((item) => item.id === "automation-workspace");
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

  const narrowNavigation = window.matchMedia("(max-width: 760px)");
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

  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && document.body.classList.contains("navigation-open")) {
      setMobileNavigation(false, true);
      return;
    }
    if (state.navigationRoute !== "plugins" || event.isComposing || document.querySelector("dialog[open]") ||
        document.body.classList.contains("navigation-open")) return;
    const search = $("installed-panel").hidden ? $("catalog-search") : $("plugin-search");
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

  window.addEventListener("hashchange", () => {
    if (location.hash !== navigationHash && (!canLeaveFrame() ||
        (frameHasDraft() && !window.confirm("插件有未保存的修改，确定离开？")))) {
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
    const routes = availableRoutes(state.modules.installed);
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
    for (const item of [...state.modules.installed].sort(compareModules)) {
      if (!item.view || !item.active || item.stopping || item.id === "automation-workspace") continue;
      if (item.id === "game-updates" && routes[DEFAULT_GAME_NOTICE]) continue;
      const group = item.navigation?.group || (Object.hasOwn(LEGACY_PLATFORMS, item.id) ? LEGACY_PLATFORMS[item.id] : undefined);
      const entry = {
        route: "plugin:" + item.id, title: item.title, icon: pluginIcon(item), module: item.id,
      };
      const groupTitle = group
        ? (Object.hasOwn(PLATFORM_TITLES, group) ? PLATFORM_TITLES[group] : item.navigation?.group_title)
        : undefined;
      if (group && groupTitle) add(group, groupTitle, entry);
      else standalone.push(entry);
    }
    for (const [route, platform] of Object.entries(GAME_NOTICE_ROUTES))
      if (routes[route]) add(platform, PLATFORM_TITLES[platform], {
        route, title: "游戏版本提醒", icon: "bell",
        module: platform === "miyoushe" ? "game-updates" : null,
      });
    const installed = new Map(state.modules.installed.map(item => [item.id, item]));
    const rankTarget = entry => installed.get(entry.module) || entry.module || entry.route;
    const byModule = (a, b) =>
      compareModules(rankTarget(a), rankTarget(b)) || a.route.localeCompare(b.route);
    for (const data of groups.values()) data.entries.sort(byModule);
    standalone.sort(byModule);
    const groupRank = entries => Math.min(...entries.map(entry => moduleRank(rankTarget(entry))));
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

  const returnRoute = sessionStorage.getItem(returnRouteKey);
  sessionStorage.removeItem(returnRouteKey);
  if (!location.hash && returnRoute?.startsWith("#")) history.replaceState(null, "", returnRoute);

  return { returnToLogin, syncFrame, renderNavigation, resumeRoute };
}
