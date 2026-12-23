"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const token = document.querySelector('meta[name="local-token"]').content;
  const platform = document.documentElement.dataset.platform;
  const scope = platform ? "?" + new URLSearchParams({platform}) : "";
  const form = $("settings");
  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };
  const date = stamp => stamp == null ? "时间待确认" : new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", year: "numeric",
    hour: "2-digit", minute: "2-digit", hour12: false,
  }).format(new Date(stamp * 1000));
  const states = {waiting:"等待提醒", unknown:"时间待确认", baseline:"首次同步不补发",
    cancelled:"已取消", expired:"更新已开始", notified:"已提醒", withdrawn:"官方公告已移除", duplicate:"已合并同次提醒"};
  let data, dirty = false, submitting = false, saving = false, syncAt = 0, settingsRevision = 0;
  let idleReads = 0;
  const fields = () => [...Object.keys(data.games), "email", "lead_hours", "recipients"];
  const fieldValue = field => field.type === "checkbox" ? field.checked :
    field.type === "number" ? field.valueAsNumber : field.value.trim();
  const changed = field => field.type === "checkbox" ? field.checked !== field.defaultChecked :
    field.value !== field.defaultValue;
  const toast = (text, error = false) => {
    const node = el("div", text, "update-toast" + (error ? " error" : ""));
    node.setAttribute("role", error ? "alert" : "status");
    $("notifications").append(node);
    while ($("notifications").children.length > 3) $("notifications").firstElementChild.remove();
    setTimeout(() => node.remove(), error ? 15000 : 7000);
  };
  function api(path, body, readOptions) {
    const options = {...readOptions, headers: {"X-Local-Token":token}, cache:"no-store"};
    if (body !== undefined) Object.assign(options, {method:"POST", body:JSON.stringify(body),
      headers:{"X-Local-Token":token, "Content-Type":"application/json"}});
    if (path === "sync") options.validate = value => Number.isInteger(value.generation) && value.generation > 0;
    if (path === "status") options.validate = value => value.games && value.settings && value.sources &&
      Array.isArray(value.releases) && Number.isFinite(value.sync_generation) && Number.isFinite(value.sync_completed);
    return window.TaskDockRequest.request("api/" + path + scope, options);
  }
  function announcement(item) {
    $("announcement-title").textContent = item.title;
    $("announcement-body").textContent = item.body || item.evidence || "官方正文暂不可用，可前往官方来源核实维护时间。";
    $("official-link").href = item.url;
    $("announcement").showModal();
  }
  function render() {
    if (!$("games").children.length) {
      for (const [key, name] of Object.entries(data.games)) {
        const row = el("label", undefined, "game-row");
        const input = el("input"); input.type = "checkbox"; input.name = key;
        input.setAttribute("aria-label", name + "更新通知");
        const meta = el("div", undefined, "game-meta muted"); meta.id = "source-" + key;
        row.append(el("strong", name), input, meta); $("games").append(row);
        const option = el("option", name); option.value = key; $("filter").append(option);
      }
    }
    if (!dirty && !saving) {
      for (const [key, enabled] of Object.entries(data.settings)) {
        const field = form.elements[key];
        field.checked = field.defaultChecked = enabled;
      }
      const lead = form.elements.lead_hours;
      lead.value = lead.defaultValue = String(data.lead_hours);
      const recipients = form.elements.recipients;
      recipients.value = recipients.defaultValue = (data.recipients || []).join("\n");
    }
    for (const key of fields()) form.elements[key].disabled = saving;
    for (const key of Object.keys(data.games)) {
      const meta = data.sources[key], row = $("source-" + key);
      const enabled = data.settings[key];
      row.replaceChildren(el("p", !enabled ? "未启用" : meta.last_success ?
        "最近检查 " + date(meta.last_success) : "等待首次同步"));
      if (enabled) {
        row.append(el("p", "下次检查 " + (meta.next_at ? date(meta.next_at) : "即将执行")));
        if (meta.error || meta.warning) row.append(el("p", meta.error || meta.warning, meta.error ? "error" : ""));
      }
    }
    const filter = $("filter").value;
    const selected = data.releases.filter(r => (!filter || r.game === filter) && data.settings[r.game]);
    $("releases").replaceChildren();
    for (const item of selected) {
      const row = el("article", undefined, "update-row"), game = el("div");
      game.append(el("strong", data.games[item.game]), el("small", item.version ? item.version + " 版本" : "版本维护", "muted"));
      const content = el("div"), title = el("button", item.title, "update-title");
      title.type = "button"; title.onclick = () => announcement(item);
      content.append(title, el("small", "更新：" + date(item.start), "muted"));
      if (item.start && item.state === "waiting")
        content.append(el("small", "提醒：" + date(item.start - data.lead_hours * 3600), "muted"));
      row.append(game, content, el("span", states[item.state], "update-state"));
      $("releases").append(row);
    }
    if (!selected.length) $("releases").append(el("p", "暂无版本排期", "muted"));
    $("history").replaceChildren();
    const history = data.releases.filter(r => r.notified_at && (!filter || r.game === filter))
      .sort((a,b) => b.notified_at - a.notified_at);
    for (const item of history) {
      const row = el("div", undefined, "update-row");
      row.append(el("time", date(item.notified_at)), el("span", data.games[item.game] + " · " + item.title),
        el("span", item.mail === "pending" ? "邮件待发送" : item.mail, "update-state"));
      if (item.late) row.children[1].append(el("small",
        `已不足设定的提前时间（${item.lead_hours ?? 48} 小时），已补充提醒`, "muted"));
      $("history").append(row);
    }
    if (!history.length) $("history").append(el("p", "暂无提醒记录", "muted"));
    $("sync").disabled = data.busy || submitting || saving || Boolean(syncAt);
    $("save").disabled = data.busy || submitting || saving || Boolean(syncAt);
    $("status").textContent = data.error || (data.busy || submitting || syncAt ? "正在检查官方公告…" :
      dirty ? "有未保存的修改" : data.mail_warning || "");
    window.lucide?.createIcons();
  }
  async function load() {
    if (saving || submitting) return;
    const revision = settingsRevision;
    const snapshot = await api("status", undefined, { isCurrent: () => revision === settingsRevision });
    if (revision !== settingsRevision) return;
    data = snapshot;
    if (syncAt) {
      if (data.busy) idleReads = 0;
      if (data.sync_generation < syncAt) {
        syncAt = 0;
        toast("公告检查批次已重置，请核对各游戏状态", true);
      } else if (data.sync_completed >= syncAt) {
        const enabled = Object.keys(data.games).filter(key => data.settings[key]);
        const errors = enabled.filter(key => data.sources[key].error);
        syncAt = 0;
        toast(errors.length ? "检查完成，" + errors.length + " 个来源失败，请查看对应游戏状态" : "公告检查完成", Boolean(errors.length));
      } else if (!data.busy && ++idleReads >= 3) {
        syncAt = 0;
        toast("公告检查结果待核实，请查看各游戏状态", true);
      }
    }
    render();
  }
  form.oninput = () => {
    dirty = fields().some(key => changed(form.elements[key]));
    $("status").textContent = dirty ? "有未保存的修改" : "";
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (saving || submitting || syncAt || !data || data.busy) return;
    const payload = Object.fromEntries(fields().filter(key =>
      (!platform && key !== "recipients") || changed(form.elements[key]))
      .map(key => [key, fieldValue(form.elements[key])]));
    if (!Object.keys(payload).length) { toast("没有需要保存的修改"); return; }
    settingsRevision++;
    saving = true;
    render();
    try {
      const reply = await api("settings", payload);
      const {lead_hours, recipients, ...switches} = payload;
      Object.assign(data.settings, switches);
      if (lead_hours !== undefined) data.lead_hours = lead_hours;
      if (recipients !== undefined) data.recipients = reply.recipients;
      dirty = false;
      toast(reply.message);
    } catch (error) { toast(error.message, true); }
    finally { saving = false; render(); poller.refresh(); }
  };
  $("sync").onclick = async () => {
    if (!data || data.busy || saving || submitting || syncAt) return;
    if (dirty) { toast("请先保存游戏通知设置", true); return; }
    if (!Object.keys(data.games).some(key => data.settings[key])) { toast("请先启用至少一款游戏", true); return; }
    settingsRevision++;
    submitting = true; render();
    try {
      const reply = await api("sync", {});
      syncAt = reply.generation; idleReads = 0; toast(reply.message);
    } catch (error) { toast(error.message, true); }
    finally { submitting = false; render(); poller.refresh(); }
  };
  $("filter").onchange = render;
  $("close-announcement").onclick = () => $("announcement").close();
  document.addEventListener("taskdock:before-navigate", event => {
    if (saving) {
      event.preventDefault();
      toast("正在保存设置，请稍候");
    } else if (dirty) {
      if (confirm("游戏通知有未保存的修改，确定离开？")) dirty = false;
      else event.preventDefault();
    }
  });
  addEventListener("beforeunload", event => {
    if (dirty || saving) { event.preventDefault(); event.returnValue = ""; }
  });
  window.TaskDockRequest.setDirtyCheck(() => dirty || saving);
  const poller = window.TaskDockRequest.poll(load, 3000, {
    immediate: true,
    onError(error, failures) {
      if (syncAt && failures >= 3) {
        syncAt = 0;
        render();
        toast("无法确认公告检查结果，请核对各游戏状态", true);
      }
      $("status").textContent = error.message;
    },
  });
})();
