const assetQuery = new URL(import.meta.url).search;
const { compareModules, phase, pluginIcon, pluginStatus } = await import(`./metadata.js${assetQuery}`);

export function createPlugins({
  $, node, icon, icons, button, state, window, document, api, run, confirmAction, lifecycle,
  install, startInstallation, renderSchedulerHealth, savePolicy,
}) {
  const { location, Option } = window;
  const dialog = $("plugin-dialog");
  let openPluginId = null;
  let dialogSignature;

  function viewRoute(item) {
    return item.id === "automation-workspace" ? "stats" : "plugin:" + item.id;
  }

  function openPluginDialog(item) {
    openPluginId = item.id;
    renderPluginDialog(item);
    dialog.showModal();
    icons();
  }

  dialog.addEventListener("close", () => {
    if (!dialog.open) openPluginId = null;
  });

  function renderPluginDialog(item, { preserveStatus = false } = {}) {
    const currentPolicy = state.settings?.policies?.[item.id] || "inherit";
    const currentOrigin = state.modules.origins[item.id] || "";
    const signature = JSON.stringify([
      item.id, item.title, item.version, item.description, item.active, item.view,
      item.environment_ready, item.error, currentPolicy, currentOrigin,
      state.sourceRows.map(({ id, name }) => [id, name]),
    ]);
    if (preserveStatus && signature === dialogSignature) return;
    if (!preserveStatus) dialog.querySelector(".dialog-status")?.remove();
    $("plugin-heading").textContent = item.title + " · " + item.version;
    $("plugin-description").textContent = item.description || item.id;
    const controls = node("div", undefined, "actions");
    if (!item.active && (item.environment_ready === false || item.error))
      controls.append(button(item.error ? "修复插件" : "修复环境", () => startInstallation({ action: "prepare", id: item.id })));
    controls.append(button(item.active ? "停止" : "启用", () =>
      lifecycle(item, item.active ? "stop" : "start")));
    if (item.view)
      controls.append(
        button("打开", () => {
          dialog.close();
          location.hash = viewRoute(item);
          return false;
        }),
      );

    const policy = node("select", undefined, "policy");
    policy.setAttribute("aria-label", item.title + "更新策略");
    for (const [value, label] of Object.entries({
      inherit: "跟随全局",
      notify: "仅检查提醒",
      auto: "自动更新",
      fixed: "固定版本",
    }))
      policy.add(new Option(label, value));
    policy.value = currentPolicy;
    policy.onchange = () => run(policy, async () => {
      try {
        await savePolicy(item.id, policy.value);
      } catch (error) {
        policy.value = currentPolicy;
        throw error;
      }
    });

    const policyLabel = node("label", undefined, "setting-row");
    policyLabel.append(node("span", "更新策略"), policy);
    const origin = node("select");
    origin.setAttribute("aria-label", item.title + "更新来源");
    origin.add(new Option("选择更新来源", ""));
    for (const source of [{ id: "local", name: "本地目录" }, ...state.sourceRows])
      origin.add(new Option(source.name, source.id));
    origin.value = currentOrigin;
    origin.onchange = () =>
      run(origin, async () => {
        if (!await confirmAction("更换更新来源", "后续更新将使用所选来源，自动更新不会自行跨来源。")) {
          origin.value = currentOrigin;
          return false;
        }
        try {
          return await api("updates", { action: "origin", id: item.id, source: origin.value });
        } catch (error) {
          origin.value = currentOrigin;
          throw error;
        }
      });
    const originLabel = node("label", undefined, "setting-row");
    originLabel.append(node("span", "更新来源"), origin);
    controls.append(
      button("卸载", async () => {
        if (!await confirmAction("卸载 " + item.title, "插件数据保留供重装使用。控制台卸载后不会自动装回。"))
          return false;
        dialog.close();
        return api("modules", { id: item.id, action: "remove" });
      }),
    );
    $("plugin-controls").replaceChildren(policyLabel, originLabel, controls);
    dialogSignature = signature;
  }

  const catalogSelections = new Map();

  const pluginSearch = $("plugin-search");
  const updateFilter = $("update-filter");
  const statusFilter = $("plugin-status-filter");
  const catalogSearch = $("catalog-search");
  const catalogInstallFilter = $("catalog-install-filter");

  function filterPlugins(listId, search, matches) {
    if (!state.modulesLoaded) return;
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
    for (const item of [...state.modules.installed].sort(compareModules)) {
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
      const lifecycleButton = button(item.active ? "停止" : "启用", () =>
        lifecycle(item, item.active ? "stop" : "start"),
      );
      lifecycleButton.prepend(icon(item.active ? "square" : "play"));
      const rowActions = node("div", undefined, "actions");
      rowActions.append(lifecycleButton);
      const candidate = state.modules.updates.find((row) => row.id === item.id);
      if (candidate) {
        const upgrade = button("", () => install(candidate));
        upgrade.className = "icon-button";
        upgrade.title = "更新至 " + candidate.version;
        upgrade.setAttribute("aria-label", "更新" + item.title);
        upgrade.append(icon("arrow-up"));
        rowActions.prepend(upgrade);
      }
      const detail = node("button", undefined, "icon-button");
      detail.type = "button";
      detail.title = "插件详情与设置";
      detail.setAttribute("aria-label", item.title + "详情");
      detail.append(icon("ellipsis"));
      detail.onclick = () => openPluginDialog(item);
      rowActions.append(detail);
      const version = node("span", item.version, "version-cell");
      if (candidate) version.append(node("span", "可更新 " + candidate.version, "update-tag"));
      const sourceId = state.modules.origins[item.id];
      const sourceName = state.sourceRows.find(source => source.id === sourceId)?.name || ({local: "本地目录", bundled: "镜像随附", cache: "本机缓存"})[sourceId] || "未选择";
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
        open.onclick = () => { location.hash = viewRoute(item); };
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
    $("installed-count").textContent = state.modules.installed.length;
    if (dialog.open && openPluginId !== null) {
      const item = state.modules.installed.find(row => row.id === openPluginId);
      if (item) renderPluginDialog(item, { preserveStatus: true });
      else {
        openPluginId = null;
        dialog.close();
      }
    }
    icons();
  }

  pluginSearch.oninput = statusFilter.onchange = filterInstalled;
  catalogSearch.oninput = catalogInstallFilter.onchange = filterCatalog;
  updateFilter.onclick = () => {
    updateFilter.setAttribute("aria-pressed", String(updateFilter.getAttribute("aria-pressed") !== "true"));
    filterInstalled();
  };
  $("close-plugin").onclick = () => dialog.close();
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
    openPluginsWithFilter(state.modules.updates.length ? metricFilters.updates : metricFilters.attention);

  function renderCatalog() {
    const list = $("catalog");
    list.replaceChildren();
    const sourceNames = {
      local: "本地目录",
      bundled: "镜像随附",
      cache: "本机缓存",
      ...Object.fromEntries(state.sourceRows.map((row) => [row.id, row.name])),
    };
    const enabled = new Set(
      state.sourceRows.filter((row) => row.enabled).map((row) => row.id),
    );
    const versions = new Map();
    for (const item of state.modules.catalog.filter(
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
      const existing = state.modules.installed.find((row) => row.id === id);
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
        const preferred = source.value || saved?.source || state.modules.origins[id];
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
    const status = state.modules.source_status;
    const github = status?.sources.find(row => row.id === "github");
    const lastOk = github?.last_ok_at
      ? new Date(github.last_ok_at * 1000).toLocaleString("zh-CN") : "暂无成功记录";
    const availability = !github ? "（未配置）" : github.enabled ? "" : "（已停用）";
    $("source-status").hidden = !status;
    if (status) $("source-status").textContent =
      `默认 GitHub 仓库：${github?.repository || status.default_repository}${availability} · 最近成功拉取：${lastOk}`;
    const warnings = { ...state.modules.catalog_errors };
    for (const source of status?.sources || []) {
      if (source.degraded) warnings[source.id] =
        `${source.name} 已降级，目录可能不是最新：${source.error}`;
    }
    $("catalog-warning").textContent = Object.values(warnings).join("；");
    $("catalog-warning").hidden = !$("catalog-warning").textContent;
    $("pending").replaceChildren(
      ...state.modules.pending.map((item) => {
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
    if (!state.modules.pending.length) $("pending").textContent = "暂无延迟更新";
    $("pending-section").hidden = !state.modules.pending.length;
  }

  function renderMetrics() {
    const statuses = state.modules.installed.map(pluginStatus);
    const attention = statuses.filter(status => status === "attention").length;
    $("batch-update").hidden = !state.modules.updates.length;
    for (const [id, value] of Object.entries({
      installed: state.modules.installed.length,
      active: statuses.filter(status => status === "running").length,
      updates: state.modules.updates.length,
      errors: attention + state.modules.pending.length,
    }))
      $("metric-" + id).textContent = value;
    $("update-count").textContent = state.modules.updates.length || "";
    $("update-notice").hidden = !state.modules.updates.length && !attention;
    $("update-notice").textContent =
      [
        state.modules.updates.length ? `${state.modules.updates.length} 个插件有可用更新` : "",
        attention ? `${attention} 个插件需处理，请查看插件状态` : "",
      ]
        .filter(Boolean)
        .join("；") + "。查看插件管理";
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

  return { renderInstalled, renderCatalog, renderMetrics };
}
