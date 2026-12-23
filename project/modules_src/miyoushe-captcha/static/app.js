"use strict";

const message = document.getElementById("message");
const events = document.getElementById("events");
const circuit = document.getElementById("circuit");
const form = document.getElementById("settings");
let editVersion = 0;
let statusSequence = 0;
let dirty = false;
let saving = false;
let statusWarning = message.textContent;

form.addEventListener("input", () => {
  editVersion++;
  dirty = true;
});
window.TaskDockRequest.setDirtyCheck(() => dirty || saving);

function setMessage(text, error = false) {
  message.textContent = text;
  message.className = error ? "error" : "";
}

function formatDuration(milliseconds) {
  return (Math.max(0, milliseconds) / 1000).toFixed(1) + " 秒";
}

function fillSettings(settings) {
  form.elements.enabled.checked = settings.enabled;
  form.elements.timeout_seconds.value = settings.timeout_seconds;
  form.elements.min_pass_time.value = settings.min_pass_time;
  form.elements.failure_threshold.value = settings.failure_threshold;
  form.elements.cooldown_seconds.value = settings.cooldown_seconds;
}

function renderStats({settings, state, circuit: breaker}) {
  document.getElementById("enabled-state").textContent = settings.enabled ? "自动验证已启用" : "自动验证已关闭";
  const health = state.health;
  const healthState = document.getElementById("health-state");
  healthState.textContent = health ? (health.ok ? "连接正常" : health.reason || "连接异常") : "尚未检查";
  healthState.className = health ? (health.ok ? "success" : "failure") : "";
  document.getElementById("total-state").textContent = String(state.total);
  document.getElementById("average-state").textContent =
    state.total ? formatDuration(state.total_ms / state.total) : "0 秒";

  circuit.hidden = !breaker.open;
  circuit.textContent = breaker.open
    ? "连续失败已触发熔断，约 " + breaker.remaining_seconds + " 秒后恢复。"
    : "";

  events.replaceChildren();
  if (!state.events.length) {
    const empty = document.createElement("li");
    empty.className = "empty";
    empty.textContent = "暂无识别记录";
    events.append(empty);
    return;
  }
  for (const event of state.events.slice().reverse()) {
    const item = document.createElement("li");
    item.className = "event";
    const time = document.createElement("time");
    time.textContent = new Date(event.time).toLocaleString();
    const kind = document.createElement("strong");
    kind.textContent = event.kind === "community" ? "社区打卡" : event.kind === "game" ? "角色签到" : "未知类型";
    const result = document.createElement("span");
    result.textContent = event.success ? "成功" : "失败";
    result.className = event.success ? "success" : "failure";
    const detail = document.createElement("span");
    detail.textContent = event.success ? formatDuration(event.elapsed_ms) : (event.reason || "未知错误");
    item.append(time, kind, result, detail);
    events.append(item);
  }
}

async function refresh() {
  const sequence = ++statusSequence;
  const version = editVersion;
  const isCurrent = () => sequence === statusSequence;
  const data = await window.TaskDockRequest.request("api/status", {isCurrent});
  if (!isCurrent()) return;
  renderStats(data);
  if (!dirty && !saving && version === editVersion) fillSettings(data.settings);
  if (message.textContent === statusWarning) setMessage("");
  statusWarning = null;
}

async function write(button, path, body) {
  if (button.disabled) return;
  const config = path === "api/config";
  const version = editVersion;
  if (config) saving = true;
  button.disabled = true;
  try {
    const data = await window.TaskDockRequest.request(path, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
      ...(config ? {timeoutMs: 120000} : {}),
    });
    if (config && version === editVersion) {
      fillSettings(data.settings);
      dirty = false;
    }
    if (path === "api/test") setMessage(data.ok ? "验证码引擎连接正常" : data.reason, !data.ok);
    else setMessage(data.message);
  } catch (error) {
    setMessage(error.message, true);
  } finally {
    button.disabled = false;
    if (config) saving = false;
    statusSequence++;
    statusPoll.refresh();
  }
}

form.onsubmit = event => {
  event.preventDefault();
  write(form.querySelector('button[type="submit"]'), "api/config", {
    enabled: form.elements.enabled.checked,
    timeout_seconds: Number(form.elements.timeout_seconds.value),
    min_pass_time: Number(form.elements.min_pass_time.value),
    failure_threshold: Number(form.elements.failure_threshold.value),
    cooldown_seconds: Number(form.elements.cooldown_seconds.value),
  });
};

document.getElementById("test").onclick = event => write(event.currentTarget, "api/test", {});
document.getElementById("reset").onclick = event => {
  if (!confirm("清除验证码识别统计和熔断状态？")) return;
  write(event.currentTarget, "api/reset", {});
};

const statusPoll = window.TaskDockRequest.poll(refresh, 5000, {
  immediate: true,
  onError(error) {
    statusWarning = error.message;
    setMessage(statusWarning, true);
  },
});
