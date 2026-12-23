"use strict";

const form = document.querySelector("#settings");
const fields = form.elements;
const checkButton = document.querySelector("#check-now");
const message = document.querySelector("#message");
const summaryCard = document.querySelector("#summary-card");
const statusBadge = document.querySelector("#status-badge");
const summaryTitle = document.querySelector("#summary-title");
const summaryDetail = document.querySelector("#summary-detail");
const summaryLinkWrap = document.querySelector("#summary-link-wrap");
const summaryLink = document.querySelector("#summary-link");
const token = document.querySelector('meta[name="local-token"]').content;

const mailLabels = new Map([
  ["sent", "已发送"],
  ["failed", "发送失败"],
  ["disabled", "邮件未启用"],
  ["unavailable", "邮件服务不可用"],
  ["uncertain", "结果待确认"],
  ["skipped", "已跳过"],
]);

let snapshot;
let submitting = false;
let dirty = false;
let revision = 0;

window.TaskDockRequest.setDirtyCheck(() => dirty || submitting);

function safeUrl(value) {
  if (typeof value !== "string" || !value) return "";
  try {
    const parsed = new URL(value);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.href : "";
  } catch {
    return "";
  }
}

function formatCountdown(targetTs) {
  if (!targetTs) return "待官方进一步公布";
  const diffSec = Math.max(0, targetTs - Math.floor(Date.now() / 1000));
  if (diffSec === 0) return "已到达预计时间";
  const days = Math.floor(diffSec / 86400);
  const hours = Math.floor((diffSec % 86400) / 3600);
  const minutes = Math.floor((diffSec % 3600) / 60);
  return days > 0 ? `约 ${days} 天 ${hours} 小时 ${minutes} 分后` : `约 ${hours} 小时 ${minutes} 分后`;
}

function api(action, data) {
  const options = { headers: { "X-Local-Token": token }, cache: "no-store" };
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

function makeCell(text) {
  const td = document.createElement("td");
  td.textContent = text;
  return td;
}

function renderSummary(data) {
  const snap = data.snapshot;
  const upcoming = snap?.upcoming || null;
  summaryCard.classList.toggle("is-alert", Boolean(upcoming));

  if (upcoming) {
    statusBadge.className = "badge alert";
    statusBadge.textContent = `${upcoming.kind_label} · ${upcoming.reset_type_label}`;
    summaryTitle.textContent = "即将普通全局重置，请尽快消耗剩余额度";
    summaryDetail.textContent = upcoming.text || "检测到新的普通全局重置预告。";
    const href = safeUrl(upcoming.source_url);
    summaryLinkWrap.hidden = !href;
    if (href) summaryLink.href = href;
    document.querySelector("#metric-expected").textContent = upcoming.expected_at_utc8 || "待公布";
    document.querySelector("#metric-countdown").textContent = formatCountdown(upcoming.expected_at_ts);
  } else if (data.last_error) {
    statusBadge.className = "badge muted";
    statusBadge.textContent = "最近检查异常";
    summaryTitle.textContent = snap ? "静默监控中（保留上次快照）" : "等待首次成功拉取";
    summaryDetail.textContent = data.last_error;
    summaryLinkWrap.hidden = true;
    document.querySelector("#metric-expected").textContent = "暂无预告";
    document.querySelector("#metric-countdown").textContent = "当前未检测到重置预告";
  } else {
    statusBadge.className = "badge ok";
    statusBadge.textContent = "静默监控中";
    summaryTitle.textContent = snap ? "当前无即将到来的普通全局重置预告" : "等待首次拉取";
    summaryDetail.textContent = snap
      ? "仅在检测到新的普通全局重置预告时发送邮件提醒（排除备用重置）。"
      : "正在初始化公共 API 轮询。";
    summaryLinkWrap.hidden = true;
    document.querySelector("#metric-expected").textContent = "暂无预告";
    document.querySelector("#metric-countdown").textContent = "静默态";
  }

  document.querySelector("#metric-elapsed").textContent = snap?.elapsed_text || "-";
  document.querySelector("#metric-avg").textContent =
    snap?.avg_interval_days != null
      ? `历史平均间隔：${Number(snap.avg_interval_days).toFixed(1)} 天`
      : "历史平均间隔：-";
  document.querySelector("#metric-last-reset").textContent = snap?.last_regular_at_utc8 || "-";
  document.querySelector("#metric-total").textContent =
    snap?.total_resets != null ? `累计记录：${snap.total_resets} 次` : "累计记录：-";
  document.querySelector("#metric-last-check").textContent = data.last_checked_at_utc8 || "尚未检查";
  document.querySelector("#metric-next-check").textContent = data.settings.enabled
    ? `下次检查：${data.next_at_utc8 || "即将执行"}`
    : "自动轮询已关闭";
}

function renderResets(items) {
  const tbody = document.querySelector("#recent-resets");
  if (!items || !items.length) {
    const tr = document.createElement("tr");
    const td = makeCell("暂无重置记录");
    td.colSpan = 4;
    td.className = "muted";
    tr.append(td);
    tbody.replaceChildren(tr);
    return;
  }
  tbody.replaceChildren(
    ...items.map(item => {
      const tr = document.createElement("tr");
      tr.append(makeCell(item.announced_at_utc8 || "-"));
      const typeTd = document.createElement("td");
      const badge = document.createElement("span");
      badge.className = item.reset_type === "regular" ? "badge ok" : "badge banked";
      badge.textContent = item.reset_type_label || "其他";
      typeTd.append(badge);
      tr.append(typeTd);
      tr.append(makeCell(item.text || "-"));
      const linkTd = document.createElement("td");
      const href = safeUrl(item.source_url);
      if (href) {
        const link = document.createElement("a");
        link.href = href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = item.source_author ? `@${item.source_author}` : "查看链接";
        linkTd.append(link);
      } else {
        linkTd.textContent = "-";
      }
      tr.append(linkTd);
      return tr;
    })
  );
}

function renderNotifications(items) {
  const tbody = document.querySelector("#notifications");
  if (!items || !items.length) {
    const tr = document.createElement("tr");
    const td = makeCell("暂无提醒记录");
    td.colSpan = 5;
    td.className = "muted";
    tr.append(td);
    tbody.replaceChildren(tr);
    return;
  }
  tbody.replaceChildren(
    ...items.map(item => {
      const tr = document.createElement("tr");
      tr.append(
        makeCell(item.created_at_utc8 || "-"),
        makeCell(item.kind_label || item.kind),
        makeCell(item.expected_at_utc8 || "待公布"),
        makeCell(mailLabels.get(item.mail) ?? item.mail),
        makeCell(item.dedup_key || "-")
      );
      return tr;
    })
  );
}

function render(data) {
  if (!dirty && (!snapshot || JSON.stringify(snapshot.settings) !== JSON.stringify(data.settings))) {
    fields.interval.value = data.settings.interval;
    fields.enabled.checked = data.settings.enabled;
    fields.email.checked = data.settings.email;
  }
  snapshot = data;
  checkButton.disabled = data.busy || submitting;
  form.querySelector("button").disabled = submitting;
  renderSummary(data);
  renderResets(data.snapshot?.recent_resets || []);
  renderNotifications(data.notifications || []);
}

async function refresh() {
  if (submitting) return;
  render(await api("status"));
}

async function submitAction(action, body) {
  if (submitting) return;
  revision++;
  submitting = true;
  form.inert = true;
  checkButton.disabled = true;
  try {
    await api(action, body);
    if (action === "save") dirty = false;
    message.textContent = action === "save" ? "设置已保存" : "检查已排队";
  } catch (error) {
    message.textContent = error.data?.error || error.message || "请求失败，请稍后重试";
  } finally {
    submitting = false;
    form.inert = false;
    poller.refresh();
  }
}

form.addEventListener("input", () => { dirty = true; });
form.addEventListener("submit", event => {
  event.preventDefault();
  submitAction("save", {
    interval: fields.interval.valueAsNumber,
    enabled: fields.enabled.checked,
    email: fields.email.checked,
  });
});
checkButton.addEventListener("click", () => submitAction("check", {}));

const poller = window.TaskDockRequest.poll(refresh, 5000, {
  immediate: true,
  onError: error => {
    message.textContent = "状态读取失败：" + (error.data?.error || error.message || "未知错误");
  },
});
