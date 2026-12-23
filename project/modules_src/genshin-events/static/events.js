"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const token = document.querySelector('meta[name="local-token"]').content;
  const form = $("settings");
  const categories = { game: "游戏内活动", web: "网页活动", gacha: "祈愿", community: "社区活动" };
  const kinds = { new: "新活动", start: "活动开始", end: "即将结束" };
  const states = { local: "站内记录", pending: "待发送", sending: "发送中", sent: "已发送", skipped: "已跳过", uncertain: "待核实", failed: "发送失败" };
  let data, dirty = false, syncing = false, submitting = false, saving = false, retrying = false;
  let settingsRevision = 0, syncBefore = 0, idleReads = 0, loadError = "";
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  const date = value => value == null ? "时间待确认" : new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hour12: false,
  }).format(new Date(value * 1000));
  function toast(text, error = false) {
    const node = el("div", text, "event-toast" + (error ? " error" : ""));
    node.setAttribute("role", error ? "alert" : "status");
    $("notifications").append(node);
    while ($("notifications").children.length > 3) $("notifications").firstElementChild.remove();
    setTimeout(() => node.remove(), error ? 15000 : 6000);
  }
  function api(path, body, readOptions) {
    const options = { ...readOptions, headers: { "X-Local-Token": token }, cache: "no-store" };
    if (body !== undefined) {
      options.validate = value => !!value.message;
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    if (path === "status") options.validate = value => value.settings && value.sources &&
      Number.isFinite(value.revision) && Array.isArray(value.events) && Array.isArray(value.notices);
    return window.TaskDockRequest.request("api/" + path, options);
  }
  function phase(event) {
    return event.end != null && event.end <= data.now ? "ended" : event.start == null ? event.timing?.phase || "unknown"
      : event.start > data.now ? "upcoming" : "active";
  }
  let announcementRequest = 0;
  addEventListener("pagehide", () => { announcementRequest++; });
  async function openAnnouncement(event) {
    const version = ++announcementRequest;
    const dialog = $("announcement-dialog"), link = $("announcement-official");
    $("announcement-title").textContent = event.title;
    $("announcement-body").textContent = "正在读取公告正文…";
    link.href = event.url;
    link.textContent = new URL(event.url).hostname === "www.miyoushe.com" ? "米游社官方帖子" : "原神官网新闻";
    dialog.showModal();
    const isCurrent = () => version === announcementRequest && dialog.open;
    try {
      const item = await api("announcement?id=" + encodeURIComponent(event.id), undefined, { retries: 2, isCurrent });
      if (isCurrent())
        $("announcement-body").textContent = item.announcement || "暂无已保存的正文，可前往官方来源查看。";
    } catch (error) {
      if (isCurrent()) $("announcement-body").textContent = error.message;
    }
  }
  function renderEvents() {
    const names = { ended: "已结束", unknown: "时间待确认", upcoming: "即将开始", active: "进行中",
      version: "按版本开放", permanent: "永久开放" };
    const chosen = $("phase").value, category = $("category").value, query = $("search").value.trim().toLowerCase();
    const events = data.events.filter(event => {
      const value = phase(event);
      return (!category || event.category === category) && event.title.toLowerCase().includes(query)
        && (chosen === "all" || chosen === value || chosen === "open" && value !== "ended");
    });
    $("events").replaceChildren(...events.map(event => {
      const row = el("article", undefined, "event-entry");
      const heading = el("div", undefined, "event-heading");
      const link = el(event.source === "game" ? "button" : "a", event.title);
      if (event.source === "game") {
        link.type = "button"; link.className = "event-title";
        link.onclick = () => openAnnouncement(event);
      } else {
        link.href = event.url; link.target = "_blank"; link.rel = "noopener noreferrer";
      }
      heading.append(link, el("span", names[phase(event)], "event-phase " + phase(event)));
      const meta = el("div", undefined, "event-meta");
      meta.append(el("span", categories[event.category]), el("span", event.timing?.text ||
        (event.start == null ? "活动时间尚未确认" : date(event.start) + " — " + date(event.end))));
      if (event.stale) meta.append(el("span", "数据已过期", "error"));
      row.append(heading, meta);
      return row;
    }));
    if (!events.length) $("events").append(el("p", "暂无符合条件的活动", "empty"));
  }
  function render() {
    for (const name of ["active", "upcoming", "unknown"])
      $(name + "-count").textContent = data.events.filter(event => phase(event) === name).length;
    $("notice-count").textContent = data.notices.length;
    $("sources").replaceChildren(...Object.entries(data.sources).map(([key, source]) => {
      const stale = !source.last_success || source.stale;
      const node = el("div", undefined, "event-source " + (source.error || source.warning || stale ? "warning" : "good"));
      node.append(el("strong", key === "game" ? "官方游戏公告" : "米游社官方活动"));
      node.append(el("span", source.last_success ? "同步于 " + date(source.last_success) : "尚未成功同步"));
      if (source.next_at && data.settings.auto_sync) node.append(el("span", "下次检查 " + date(source.next_at)));
      if (source.error || source.warning) node.append(el("span", source.error || source.warning));
      else if (stale && source.last_success) node.append(el("span", "数据已过期"));
      return node;
    }));
    $("sync").disabled = data.busy || submitting || syncing || retrying || saving;
    $("sync").querySelector("span").textContent = data.busy || submitting || syncing ? "同步中…" : "同步";
    $("delivery").textContent = data.error || data.delivery;
    if (!dirty && !saving) {
      for (const [key, value] of Object.entries(data.settings)) {
        const input = form.elements.namedItem(key);
        if (typeof value === "boolean") input.checked = value;
        else input.value = value;
      }
      const recipients = form.elements.recipients;
      recipients.value = recipients.defaultValue = (data.recipients || []).join("\n");
      form.inert = false;
      form.removeAttribute("aria-busy");
    }
    const events = new Map(data.events.map(event => [event.id, event]));
    $("notices").replaceChildren(...data.notices.slice(0, 100).map(notice => {
      const node = el("article", undefined, "event-notice");
      const row = el("div");
      row.append(el("span", kinds[notice.kind] + " · " + (events.get(notice.event_id)?.title || "已隐藏的活动")),
        el("span", states[notice.state] || notice.state, "event-result" + (notice.state === "uncertain" ? " error" : "")));
      node.append(row, el("p", date(notice.at)));
      if (notice.detail) node.append(el("p", notice.detail));
      if (notice.state === "uncertain") {
        const retry = el("button", "重试发送"); retry.type = "button";
        retry.disabled = retrying || submitting || syncing || saving || data.busy;
        retry.onclick = async () => {
          const dialog = $("retry-dialog");
          dialog.returnValue = "cancel";
          dialog.showModal();
          dialog.onclose = async () => {
            if (dialog.returnValue !== "confirm" || retrying || submitting || syncing || saving || data.busy) return;
            settingsRevision++;
            retrying = true; render();
            try { toast((await api("retry", { ...notice, confirm: true })).message); }
            catch (error) { toast(error.message, true); }
            finally { retrying = false; render(); poller.refresh(); }
          };
        };
        node.append(retry);
      }
      return node;
    }));
    if (!data.notices.length) $("notices").append(el("p", "暂无通知记录", "empty"));
    renderEvents();
  }
  async function load() {
    if (saving || submitting || retrying) return;
    const revision = settingsRevision;
    const snapshot = await api("status", undefined, { isCurrent: () => revision === settingsRevision });
    if (revision !== settingsRevision) return;
    data = snapshot;
    loadError = "";
    if (syncing) {
      if (data.busy) idleReads = 0;
      if (!data.busy && data.revision > syncBefore) {
        syncing = false;
        const failures = Object.values(data.sources).filter(source => source.error).length;
        toast(failures ? `同步完成，${failures} 个数据源失败，请查看详情` : "活动同步完成", failures > 0);
      } else if (data.revision < syncBefore || (!data.busy && ++idleReads >= 3)) {
        syncing = false;
        toast("活动同步结果待核实，请查看数据源状态", true);
      }
    }
    render();
  }
  form.addEventListener("input", () => { dirty = true; $("settings-result").textContent = "有未保存的修改"; });
  form.onsubmit = async event => {
    event.preventDefault();
    if (saving || retrying || submitting || syncing || !data || data.busy) return;
    const settings = {};
    for (const [key, previous] of Object.entries(data.settings)) {
      const input = form.elements.namedItem(key);
      settings[key] = typeof previous === "boolean" ? input.checked : Number(input.value);
    }
    const value = { ...settings };
    const recipients = form.elements.recipients;
    if (recipients.value !== recipients.defaultValue) value.recipients = recipients.value.trim();
    const controls = [...form.elements];
    settingsRevision++;
    saving = true; controls.forEach(input => { input.disabled = true; });
    try {
      const result = await api("settings", value);
      data.settings = settings;
      data.recipients = result.recipients;
      dirty = false;
      $("settings-result").textContent = result.message;
      toast(result.message);
    } catch (error) { $("settings-result").textContent = error.message; toast(error.message, true); }
    finally { saving = false; controls.forEach(input => { input.disabled = false; }); render(); poller.refresh(); }
  };
  $("sync").onclick = async () => {
    if (submitting || syncing || retrying || saving || !data || data.busy) return;
    settingsRevision++;
    submitting = true; syncBefore = data.revision; render();
    try {
      toast((await api("sync", {})).message);
      syncing = true; idleReads = 0;
    } catch (error) { toast(error.message, true); }
    finally { submitting = false; render(); poller.refresh(); }
  };
  for (const id of ["category", "phase", "search"]) $(id).addEventListener("input", () => { if (data) renderEvents(); });
  addEventListener("beforeunload", event => { if (dirty) { event.preventDefault(); event.returnValue = ""; } });
  window.lucide?.createIcons();
  window.TaskDockRequest.setDirtyCheck(() => dirty || saving);
  const poller = window.TaskDockRequest.poll(load, 2500, {
    immediate: true,
    onError(error, failures) {
      if (syncing && failures >= 3) {
        syncing = false;
        render();
        toast("无法确认活动同步结果，请核对数据源状态", true);
      }
      if (error.message !== loadError) toast(error.message, true);
      loadError = error.message;
    },
  });
})();
