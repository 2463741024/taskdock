export function createSettings({
  $, node, icon, icons, button, state, api, run, notice, confirmAction, refresh,
  syncFrame, onSourcesChanged, systemTheme, window, document,
}) {
  let settingsSeq = 0;
  const settingsEdits = new Map();
  const dirtySettings = new Set();
  let sourcesLoaded = false, sourcesSeq = 0, sourcesInFlight = null;
  let sourceSaving = false, sourceOriginal = "", sourceClosing = false;
  let dependenciesLoaded = false, dependenciesSeq = 0, dependenciesInFlight = null;
  let dependencyEdit = 0, dependencyDirty = false;
  let dependencySettings, dependencyRegistries;

  function applyTheme(themeOverride) {
    const theme = themeOverride ?? (dirtySettings.has("theme") ? $("settings").elements.theme.value : state.settings?.theme);
    document.documentElement.dataset.theme =
      theme === "system"
        ? systemTheme.matches
          ? "dark"
          : "light"
        : theme || "light";
    syncFrame();
  }
  systemTheme.addEventListener("change", () => { if (state.settings) applyTheme(); });
  $("settings").elements.theme.onchange = (event) => {
    applyTheme(event.target.value);
  };

  function consoleHasDraft() {
    return dirtySettings.size || dependencyDirty || ($("source-dialog").open && sourceChanged());
  }
  window.addEventListener("beforeunload", (event) => {
    if (consoleHasDraft()) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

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
      state.settingTab = el.dataset.setting;
      window.location.hash = "settings/" + state.settingTab;
    };
  });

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
    state.settings = data;
    state.settingsLoaded = true;
    for (const [key, value] of Object.entries(state.settings)) {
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
  async function savePolicy(id, value) {
    if (!state.settings) throw new Error("设置尚未加载完成，请稍后重试");
    settingsSeq++;
    state.settings = await api("settings", {
      policies: { ...(state.settings.policies || {}), [id]: value },
    });
    state.settingsLoaded = true;
  }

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

  function renderSources() {
    $("sources").replaceChildren(
      ...state.sourceRows.map((source) => {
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
    if (!state.sourceRows.length) $("sources").append(node("p", "暂无插件源"));
    icons();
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
        state.sourceRows = data.sources;
        sourcesLoaded = true;
        renderSources();
        if (state.modulesLoaded) onSourcesChanged();
      } finally {
        if (sourcesInFlight?.seq === seq) sourcesInFlight = null;
      }
    })();
    sourcesInFlight = { seq, promise };
    return promise;
  }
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
    if (sourceSaving || state.actionBusy || state.installationBusy) {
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
  $("source-form").onsubmit = async (event) => {
    event.preventDefault();
    if (sourceSaving || state.actionBusy || state.installationBusy) return;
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
    state.actionBusy = true;
    $("source-fields").disabled = true;
    $("save-source").textContent = "保存中…";
    $("source-message").textContent = "";
    try {
      await api("sources", payload);
      sourcesLoaded = false;
      $("source-dialog").close();
      notice("插件源已保存");
    } catch (error) {
      if ($("source-dialog").open) $("source-message").textContent = error.message;
      else notice("插件源已保存，但刷新失败：" + error.message, true);
    } finally {
      $("source-fields").disabled = false;
      $("save-source").textContent = "保存来源";
      sourceSaving = false;
      state.actionBusy = false;
    }
    void loadSources({ force: true }).catch(error => { if (!error.stale) notice(error.message, true); });
    void refresh().catch(() => {});
  };

  function syncDependencyControls() {
    const ready = dependenciesLoaded && Boolean(dependencyRegistries);
    const submit = $("dependencies-form")?.querySelector('button[type="submit"]');
    if (submit) submit.disabled = !ready;
    if ($("reset-dependencies")) $("reset-dependencies").disabled = !ready;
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
      for (const option of dependencyRegistries[kind]) select.add(new window.Option(option.name, option.id));
      select.add(new window.Option("自定义", "custom"));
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

  return {
    consoleHasDraft, settingsSnapshot, fillSettings, loadSources, loadDependencies,
    syncDependencyControls, showSetting, savePolicy,
  };
}
