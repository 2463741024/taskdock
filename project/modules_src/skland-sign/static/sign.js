"use strict";
(() => {
  const $ = id => document.getElementById(id), el = window.TaskDockUI.element;
  const token = document.querySelector('meta[name="local-token"]').content;
  const games = { arknights: "明日方舟", endfield: "明日方舟：终末地" };
  const states = { success: "成功", already: "已完成", failed: "失败", uncertain: "待核实", running: "执行中" };
  let data, dirty = false, saving = false, submitting = false, pending = null;
  let version = 0, idleReads = 0;
  function toast(message) {
    const node = el("div", message, "toast"); $("notifications").append(node);
    while ($("notifications").children.length > 3) $("notifications").firstChild.remove();
    setTimeout(() => node.remove(), 8000);
  }
  const date = at => new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short", hour12: false }).format(new Date(at * 1000));
  function api(path, body, isCurrent) {
    return window.TaskDockRequest.request("api/" + path, { isCurrent, method: body ? "POST" : "GET",
      validate: body ? value => !!value.message :
        value => value.settings && Array.isArray(value.results) && Number.isFinite(value.revision),
      headers: { "X-Local-Token": token, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
  }
  function render() {
    $("run").disabled = data.busy || submitting || pending !== null; $("retry").disabled = $("run").disabled;
    $("next").textContent = data.busy ? "签到执行中…" : data.retry_at ? "失败重试 " + date(data.retry_at) : data.next_at ? "下次计划 " + date(data.next_at) : "自动签到未开启";
    $("delivery").textContent = data.error || data.delivery;
    if (!dirty && !saving) for (const [key, value] of Object.entries(data.settings)) {
      const input = $("settings").elements.namedItem(key);
      if (typeof value === "boolean") input.checked = value; else input.value = value;
    }
    $("results").replaceChildren(...data.results.map(row => {
      const node = el("article", undefined, "sign-row"), heading = el("div");
      heading.append(el("span", date(row.at) + " - " + row.label + " - " + games[row.game]),
        el("span", states[row.state], "sign-state " + (["success", "already"].includes(row.state) ? "success" : "error")));
      node.append(heading, el("p", row.detail));
      if (row.mail) node.append(el("p", { sent: "邮件已发送", disabled: "邮件未配置", sending: "邮件发送中", uncertain: "邮件结果待核实" }[row.mail]));
      return node;
    }));
    if (!data.results.length) $("results").append(el("p", "暂无签到记录", "empty"));
  }
  async function load() {
    if (submitting || saving) return;
    const current = version;
    const snapshot = await api("status", undefined, () => current === version);
    if (current !== version) return;
    data = snapshot;
    if (pending !== null) {
      if (data.busy) idleReads = 0;
      if (!data.busy && data.revision > pending) {
        pending = null;
        toast(data.error || "签到任务已结束，请查看逐项结果");
      } else if (data.revision < pending || (!data.busy && ++idleReads >= 3)) {
        pending = null;
        toast("签到结果待核实，请查看逐项记录");
      }
    }
    render();
  }
  async function run(retry) {
    if (!data || saving || submitting || pending !== null || data.busy) return;
    version++;
    submitting = true;
    try {
      render();
      toast((await api("run", { retry })).message);
      pending = data.revision; idleReads = 0;
    } catch (error) { toast(error.message); }
    finally { submitting = false; render(); poller.refresh(); }
  }
  $("run").onclick = () => run(false);
  $("retry").onclick = () => { $("retry-dialog").returnValue = "cancel"; $("retry-dialog").showModal(); };
  $("retry-dialog").onclose = () => { if ($("retry-dialog").returnValue === "confirm") run(true); };
  $("settings").oninput = () => { dirty = true; };
  $("settings").onsubmit = async event => {
    event.preventDefault(); if (!data || saving) return;
    if (submitting || pending !== null || data.busy) { toast("签到正在执行，请稍后保存"); return; }
    const value = {};
    for (const [key, old] of Object.entries(data.settings)) {
      const input = $("settings").elements.namedItem(key);
      value[key] = typeof old === "boolean" ? input.checked : typeof old === "number" ? input.valueAsNumber : input.value;
    }
    version++;
    saving = true; $("settings").inert = true;
    try { toast((await api("settings", value)).message); data.settings = value; dirty = false; }
    catch (error) { toast(error.message); }
    finally { saving = false; $("settings").inert = false; poller.refresh(); }
  };
  addEventListener("beforeunload", event => { if (dirty) { event.preventDefault(); event.returnValue = ""; } });
  window.TaskDockRequest.setDirtyCheck(() => dirty || saving);
  window.lucide?.createIcons();
  const poller = window.TaskDockRequest.poll(load, 2000, {
    immediate: true,
    onError(error, failures) {
      if (pending !== null && failures >= 3) {
        pending = null;
        render();
        toast("无法确认签到结果，请核对记录后再操作");
      }
      $("delivery").textContent = error.message;
    },
  });
})();
