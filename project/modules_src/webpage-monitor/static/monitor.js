"use strict";
(() => {
  const $ = id => document.getElementById(id), el = window.TaskDockUI.element;
  const token = document.querySelector('meta[name="local-token"]').content;
  const states = { baseline: "基线已建立", unchanged: "无变化", changed: "有变化", failed: "失败" };
  const mails = { sent: "邮件已发送", disabled: "SMTP 尚未配置", unavailable: "邮件通道未启用", sending: "邮件发送中", uncertain: "邮件结果待核实，不自动重发" };
  let data, current = null, deleting = null, dirty = false, saving = false, pending = null, acting = false;
  let version = 0, idleReads = 0;
  const lines = value => value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
  const date = at => at ? new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short", hour12: false }).format(new Date(at * 1000)) : "尚未检查";
  function toast(message) {
    const node = el("div", message, "toast"); $("notifications").append(node);
    while ($("notifications").children.length > 3) $("notifications").firstChild.remove();
    setTimeout(() => node.remove(), 8000);
  }
  function api(path, body, isCurrent) {
    return window.TaskDockRequest.request("api/" + path, { isCurrent, method: body ? "POST" : "GET",
      validate: value => body ? !!value.message : Number.isFinite(value.revision) &&
        Array.isArray(value.monitors) && Array.isArray(value.history),
      headers: { "X-Local-Token": token, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
  }
  function render() {
    $("add").disabled = data.busy || pending !== null || acting;
    $("status").textContent = data.error || (data.busy || pending !== null ? "正在检查…" : `${data.monitors.length} 个监控`);
    $("monitors").replaceChildren(...data.monitors.map(row => {
      const node = el("article", undefined, "monitor-row"), heading = el("div");
      heading.append(el("h3", row.name), el("span", row.enabled ? "自动检查" : "已暂停", "monitor-meta"));
      node.append(heading, el("p", row.url, "monitor-meta"),
        el("p", { text: "网页全文", css: "CSS 区域", json: "JSON 字段" }[row.mode] + (row.selector ? " · " + row.selector : "") + " · 每 " + row.interval + " 分钟", "monitor-meta"),
        el("p", "上次 " + date(row.checked) + (row.enabled ? " · 下次 " + date(row.next_at) : ""), "monitor-meta"));
      if (row.error) node.append(el("p", row.error, "error"));
      const actions = el("div", undefined, "actions");
      for (const [action, text, icon] of [["check", "检查", "refresh-cw"], ["edit", "编辑", "pencil"], ["remove", "删除", "trash-2"]]) {
        const button = el("button"), symbol = el("i"); symbol.dataset.lucide = icon;
        button.append(symbol, document.createTextNode(text)); button.type = "button";
        button.disabled = data.busy || pending !== null || acting;
        button.onclick = async () => {
          if (action === "edit") open(row);
          else if (action === "remove") {
            deleting = row.id; $("remove-dialog").returnValue = "cancel"; $("remove-dialog").showModal();
          } else {
            if (data.busy || pending !== null || acting) return;
            version++;
            acting = true; render();
            try {
              toast((await api("check", { id: row.id })).message);
              pending = data.revision; idleReads = 0;
            } catch (error) { toast(error.message); }
            finally { acting = false; render(); poller.refresh(); }
          }
        };
        actions.append(button);
      }
      node.append(actions); return node;
    }));
    if (!data.monitors.length) $("monitors").append(el("p", "暂无监控", "empty"));
    const names = new Map(data.monitors.map(row => [row.id, row.name]));
    $("history").replaceChildren(...data.history.map(row => {
      const node = el("article", undefined, "monitor-row"), heading = el("div");
      heading.append(el("p", date(row.at) + " - " + (names.get(row.monitor) || "已删除监控")),
        el("span", states[row.state], row.state === "failed" ? "error" : "success"));
      node.append(heading, el("p", row.detail, "monitor-meta"));
      if (row.diff?.note) node.append(el("p", row.diff.note, "monitor-meta"));
      else if (row.diff) node.append(el("p", "变更前：" + row.diff.before), el("p", "变更后：" + row.diff.after));
      if (row.mail) node.append(el("p", mails[row.mail] || "", "monitor-meta"));
      return node;
    }));
    if (!data.history.length) $("history").append(el("p", "暂无检查记录", "empty"));
    window.lucide?.createIcons();
  }
  async function load() {
    if (acting || saving) return;
    const readVersion = version;
    const snapshot = await api("status", undefined, () => readVersion === version);
    if (readVersion !== version) return;
    data = snapshot;
    if (pending !== null) {
      if (data.busy) idleReads = 0;
      if (!data.busy && data.revision > pending) {
        pending = null;
        toast(data.history[0]?.state === "failed" ? "检查失败，请查看记录" : "检查完成，请查看记录");
      } else if (data.revision < pending || (!data.busy && ++idleReads >= 3)) {
        pending = null;
        toast("检查结果待核实，请查看记录");
      }
    }
    render();
  }
  function open(row) {
    current = row?.id || null;
    const form = $("edit-form");
    form.reset();
    const value = row || { name: "", url: "", mode: "text", selector: "", interval: 60, enabled: false, email: false, save_text: false, email_diff: false };
    for (const [key, val] of Object.entries(value)) {
      const input = form.elements.namedItem(key);
      if (!input) continue;
      if (typeof val === "boolean") input.checked = val;
      else input.value = Array.isArray(val) ? val.join("\n") : val;
    }
    form.elements.threshold_op.value = row?.threshold?.op || "";
    form.elements.threshold_value.value = row?.threshold?.value ?? "";
    dirty = false; $("edit-result").textContent = "";
    $("editor-title").textContent = current ? "编辑监控" : "新增监控";
    mode(); $("editor").showModal();
  }
  function mode() {
    const form = $("edit-form"), input = form.elements.selector, selected = form.elements.mode.value;
    input.disabled = selected === "text"; input.required = selected === "css";
    input.placeholder = selected === "css" ? "#news .title" : selected === "json" ? "data.items.0.title" : "";
    const numeric = selected === "json" && Boolean(input.value.trim());
    const threshold = numeric && Boolean(form.elements.threshold_op.value);
    $("threshold-mode").hidden = !numeric;
    $("threshold-number").hidden = !threshold;
    form.elements.threshold_value.required = threshold;
    form.elements.threshold_value.disabled = !threshold;
    form.elements.ignore.disabled = selected === "json";
    for (const field of ["include", "exclude", "pattern"]) form.elements[field].disabled = threshold;
    const snapshot = form.elements.save_text, mail = form.elements.email_diff;
    snapshot.disabled = selected === "text" || !input.value.trim();
    if (snapshot.disabled) snapshot.checked = false;
    mail.disabled = !snapshot.checked || !form.elements.email.checked;
    if (mail.disabled) mail.checked = false;
  }
  function close() {
    if (saving) return;
    if (!dirty) $("editor").close();
    else { $("discard").returnValue = "cancel"; $("discard").showModal(); }
  }
  $("add").onclick = () => open();
  $("cancel-edit").onclick = close;
  $("editor").oncancel = event => { event.preventDefault(); close(); };
  $("discard").onclose = () => { if ($("discard").returnValue === "confirm") { dirty = false; $("editor").close(); } };
  $("edit-form").oninput = () => { dirty = true; mode(); };
  $("edit-form").elements.mode.onchange = mode;
  $("edit-form").onsubmit = async event => {
    event.preventDefault(); if (saving) return;
    if (data?.busy || pending !== null || acting) {
      $("edit-result").textContent = "正在检查网页，请完成后再保存";
      return;
    }
    const form = event.currentTarget, config = {};
    for (const key of ["name", "url", "mode", "selector", "interval", "enabled", "email", "save_text", "email_diff"]) {
      const input = form.elements.namedItem(key);
      config[key] = input.type === "checkbox" ? input.checked : key === "interval" ? Number(input.value) : input.value;
    }
    if (config.mode === "text") config.selector = "";
    const controls = form.elements;
    config.threshold = !controls.threshold_value.disabled ? {
      op: controls.threshold_op.value, value: controls.threshold_value.valueAsNumber,
    } : null;
    for (const key of ["include", "exclude", "ignore"]) {
      config[key] = controls[key].disabled ? [] : lines(controls[key].value);
    }
    config.pattern = controls.pattern.disabled ? "" : controls.pattern.value;
    version++;
    saving = true; form.inert = true;
    $("edit-result").textContent = "正在保存…";
    try {
      toast((await api("save", { id: current, config })).message);
      dirty = false; $("editor").close();
    } catch (error) { $("edit-result").textContent = error.message; }
    finally { saving = false; form.inert = false; poller.refresh(); }
  };
  $("remove-dialog").onclose = async () => {
    if ($("remove-dialog").returnValue !== "confirm" || acting || data.busy || pending !== null) return;
    version++;
    acting = true; render();
    try { toast((await api("remove", { id: deleting })).message); }
    catch (error) { toast(error.message); }
    finally { acting = false; render(); poller.refresh(); }
  };
  addEventListener("beforeunload", event => { if (dirty) { event.preventDefault(); event.returnValue = ""; } });
  window.TaskDockRequest.setDirtyCheck(() => dirty || saving);
  const poller = window.TaskDockRequest.poll(load, 2500, {
    immediate: true,
    onError(error, failures) {
      if (pending !== null && failures >= 3) {
        pending = null;
        render();
        toast("无法确认检查结果，请核对记录后再操作");
      }
      $("status").textContent = error.message;
    },
  });
})();
