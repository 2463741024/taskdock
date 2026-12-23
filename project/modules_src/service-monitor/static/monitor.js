"use strict";

const form = document.querySelector("#settings");
const fields = form.elements;
const picker = fields.namedItem("url");
const message = document.querySelector("#message");
const token = document.querySelector('meta[name="local-token"]').content;
const date = value => value == null ? "-" : new Date(value * 1000).toLocaleString(document.documentElement.lang);
const states = new Map([
  ["unchecked", "未检查"],
  ["healthy", "正常"],
  ["tls_error", "TLS 错误"],
  ["timeout", "检查超时"],
  ["unreachable", "无法连接"],
  ["invalid_response", "响应无效"],
  ["http_error", "HTTP 错误"],
  ["tls_expiring", "TLS 证书即将到期"],
]);
const mailResults = new Map([
  ["sent", "已发送"],
  ["failed", "发送失败"],
  ["disabled", "未启用"],
  ["unavailable", "不可用"],
  ["uncertain", "发送结果不确定"],
  ["skipped", "已跳过"],
]);
const apiErrors = new Map([
  ["Unknown operation", "未知操作"],
  ["Invalid request", "请求无效"],
  ["Select a target", "请选择监控目标"],
  ["A check is running", "正在执行检查"],
  ["The monitor is busy", "服务监控正忙，请稍后重试"],
  ["Target is not deployment-approved", "该目标未获准监控"],
  ["Invalid monitor settings", "监控设置无效"],
  ["Save the target before checking", "请先保存监控目标再检查"],
  ["Background check failed", "后台检查失败"],
]);
const stateLabel = value => value == null ? "-" : (states.get(value) ?? "未知状态");
const mailLabel = value => value == null ? "-" : (mailResults.get(value) ?? "未知邮件通知结果");
const requestErrorLabel = error => {
  if (error.timedOut || error.code === "plugin_unavailable" || error.expired || error.invalid)
    return error.message;
  return apiErrors.get(error.data?.error || error.message) ?? "请求失败，请稍后重试";
};
let snapshot;
let submitting = false;
let revision = 0;
let dirty = false;
let writeWarning = "";
let readFailed = false;
window.TaskDockRequest.setDirtyCheck(() => dirty || submitting);

function api(action, data) {
  const options = {headers: {"X-Local-Token": token}, cache: "no-store"};
  if (data) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(data);
  } else {
    const version = revision;
    options.isCurrent = () => version === revision;
  }
  return window.TaskDockRequest.request(`api/${action}`, options);
}

function edit(url) {
  dirty = false;
  const settings = snapshot.monitors.find(item => item.url === url);
  picker.value = url;
  fields.interval.value = settings?.interval ?? 60;
  fields.warning_days.value = settings?.warning_days ?? 30;
  fields.enabled.checked = settings?.enabled ?? false;
  fields.email.checked = settings?.email ?? false;
}

function row(values) {
  const tr = document.createElement("tr");
  for (const value of values) tr.insertCell().textContent = value;
  return tr;
}

function button(text, handler, disabled) {
  const control = document.createElement("button");
  control.type = "button";
  control.textContent = text;
  control.disabled = disabled;
  control.addEventListener("click", handler);
  return control;
}

function render(data) {
  const serverError = data.error ? apiErrors.get(data.error) ?? "服务监控发生错误" : "";
  if (writeWarning || serverError || readFailed) {
    message.textContent = [writeWarning, serverError].filter(Boolean).join(" ");
  }
  readFailed = false;
  if (JSON.stringify(snapshot) === JSON.stringify(data)) return;
  const initial = !snapshot;
  const targetsChanged = initial || JSON.stringify(snapshot.approved) !== JSON.stringify(data.approved);
  snapshot = data;
  if (targetsChanged) {
    const previous = picker.value;
    picker.replaceChildren(...data.approved.map(url => new Option(url, url)));
    if (dirty && data.approved.includes(previous)) picker.value = previous;
    else edit(data.approved.includes(previous) ? previous : (data.approved[0] || ""));
  }
  form.querySelector("button").disabled = !data.approved.length || data.busy;
  document.querySelector("#targets").replaceChildren(...data.monitors.map(item => {
    const state = item.approved ? stateLabel(item.state ?? "unchecked") : "已取消监控许可";
    const tr = row([item.url, state, item.approved && item.enabled ? date(item.next_at) : "-"]);
    tr.insertCell().append(
      button("编辑", () => { edit(item.url); picker.focus(); }, !item.approved),
      button("检查", () => change("check", {url: item.url}), data.busy || !item.approved),
      button("删除", () => {
        if (window.confirm("确定删除此目标及其检查记录？")) change("remove", {url: item.url});
      }, data.busy)
    );
    return tr;
  }));
  document.querySelector("#history").replaceChildren(...data.history.map(item =>
    row([date(item.checked_at), item.url, stateLabel(item.state), item.http_status ?? "-",
      date(item.expires_at), mailLabel(item.mail)])
  ));
  if (initial && !data.approved.length && !serverError) message.textContent = "尚未配置允许监控的目标";
}

async function refresh() {
  if (submitting) return;
  render(await api("status"));
}

async function change(action, data) {
  if (submitting || snapshot?.busy) return;
  revision++;
  writeWarning = "";
  readFailed = false;
  submitting = true;
  form.inert = true;
  document.querySelector("#targets").inert = true;
  try {
    await api(action, data);
    if (action === "save") dirty = false;
    message.textContent = {save: "已保存", check: "检查已排队", remove: "已删除"}[action];
  } catch (error) {
    message.textContent = requestErrorLabel(error);
    if (error.timedOut || error.statusUnknown) writeWarning = message.textContent;
  } finally {
    submitting = false;
    form.inert = false;
    document.querySelector("#targets").inert = false;
    poller.refresh();
  }
}

picker.addEventListener("change", () => edit(picker.value));
form.addEventListener("input", () => { dirty = true; });
form.addEventListener("submit", event => {
  event.preventDefault();
  change("save", {url: picker.value, interval: fields.interval.valueAsNumber,
    warning_days: fields.warning_days.valueAsNumber, enabled: fields.enabled.checked, email: fields.email.checked});
});
const poller = window.TaskDockRequest.poll(refresh, 2500, {
  immediate: true,
  onError: error => {
    readFailed = true;
    message.textContent = [writeWarning, "状态读取失败：" + requestErrorLabel(error)].filter(Boolean).join(" ");
  },
});
