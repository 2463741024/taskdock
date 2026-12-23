"use strict";

const creditFieldNames = {
  token: "访问令牌", uid: "账号 UID", name: "备注名称", deviceId: "设备 ID",
  oauthToken: "OAuth Token", deviceMid: "Device MID", version: "客户端版本",
  domain: "账号域", enterpriseId: "企业 ID", refreshToken: "刷新令牌",
  accessKey: "AccessKey", secretKey: "SecretKey", securityToken: "安全令牌",
};
const creditFields = {
  qoder: ["token!", "uid"], zcode: ["token!", "oauthToken!", "deviceMid!", "version!", "uid"],
  minimax: ["token!", "uid", "refreshToken"], trae: ["token!", "deviceId!", "uid"],
  workbuddy: ["token!", "uid", "domain", "enterpriseId", "refreshToken"],
  codearts: ["accessKey!", "secretKey!", "uid!", "securityToken"],
};
const creditStatuses = {
  confirmed: "签到成功", already: "已领取", pending: "待确认", failed: "失败", retryable: "失败",
  idle: "未领取", expired: "凭据失效", suspended: "已暂停", active: "可用",
  success: "签到成功", "needs-action": "需人工处理", "no-activity": "暂无活动",
};
const privateFields = new Set(["token", "oauthToken", "refreshToken", "accessKey", "secretKey", "securityToken"]);
let creditVariants = new Map();
let creditAccountsSignature;
let creditAccountsSnapshot = null;
let aiSettingsLoaded = false;
let aiAuth = 0;
let creditSequence = 0;
let creditRefreshNeeded = false;

function selectedVariant() {
  return creditVariants.get(get("credit-import").elements.variant.value);
}

function renderCreditFields() {
  const selected = selectedVariant();
  if (!selected) return;
  const inputs = [...creditFields[selected.provider], "name"].map((fieldName) => {
    const key = fieldName.replace("!", "");
    const label = document.createElement("label");
    label.textContent = creditFieldNames[key] + (fieldName.endsWith("!") ? "" : "（可选）");
    const input = document.createElement("input");
    input.name = key;
    input.required = fieldName.endsWith("!");
    input.autocomplete = privateFields.has(key) ? "new-password" : "off";
    input.type = privateFields.has(key) ? "password" : "text";
    input.maxLength = 12000;
    label.append(input);
    return label;
  });
  get("credit-fields").replaceChildren(...inputs);
  get("credit-auth").hidden = !selected.onlineAuth;
}

function creditButton(label, command, account, args = {}) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "secondary";
  if (command === "remove") button.classList.add("danger");
  button.textContent = label;
  button.addEventListener("click", () => {
    if (command === "remove" && !window.confirm("移除该 AI 账号的本地登录凭据？")) return;
    run(button, async () => {
      const result = await api("credit/" + command, {id: account.id, ...args});
      notice(result?.message || "操作已完成");
    }, refreshCredit);
  });
  return button;
}

function setCreditBusy(busy) {
  get("credit-accounts").setAttribute("aria-busy", String(busy));
  get("retry-credit").disabled = busy;
}

function setCreditStatus(message, stale = false) {
  const status = get("credit-read-status");
  status.textContent = message;
  status.hidden = !message;
  status.dataset.stale = String(stale);
  get("retry-credit").hidden = !message;
}

function setCreditPlaceholder(message) {
  const placeholder = document.createElement("p");
  placeholder.className = "muted";
  placeholder.textContent = message;
  get("credit-accounts").replaceChildren(placeholder);
}

function showCreditReadError(error) {
  const detail = error?.message || "请稍后重试";
  if (creditAccountsSnapshot) {
    setCreditStatus(`AI 账号列表可能已过期，当前显示上次成功数据：${detail}`, true);
    return;
  }
  setCreditPlaceholder("AI 账号暂未加载");
  setCreditStatus(`AI 账号读取失败：${detail}`);
}

function renderCreditAccounts(accounts, daily) {
  const signature = JSON.stringify([accounts, daily]);
  if (signature === creditAccountsSignature) return;
  const fragment = document.createDocumentFragment();
  if (!accounts.length) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = "尚未添加 AI 账号";
    fragment.append(empty);
  }
  const outcomes = new Map(daily.items.map((row) => [row.id, row]));
  for (const account of accounts) {
    const row = document.createElement("article");
    row.className = "credit-account";
    const title = document.createElement("strong");
    const variant = creditVariants.get(`${account.provider}/${account.variant}`);
    const supported = account.supported !== false && !!variant;
    title.textContent = `${variant?.label ?? `${account.provider}/${account.variant}`} · ${account.name || account.uid}`;
    const detail = document.createElement("p");
    const outcome = outcomes.get(account.id);
    const state = !supported ? "当前版本不支持此平台档位" : account.canClaim
      ? creditStatuses[outcome?.journalStatus || account.status] : "仅查询额度";
    const amount = outcome?.amount == null ? "" : ` · 奖励 ${outcome.amount}`;
    const remaining = account.lastQuota?.remaining;
    const quota = remaining == null ? "" : ` · 当前额度 ${remaining}`;
    const reason = outcome?.message ? ` · ${outcome.message}` : "";
    detail.textContent = state + amount + quota + reason;
    const parts = account.lastQuota?.parts || [];
    const actions = document.createElement("div");
    actions.className = "actions";
    if (supported) actions.append(creditButton("查询额度", "quota", account));
    if (supported && account.canClaim) {
      actions.append(creditButton("签到", "check", account));
      actions.append(creditButton(account.autoEnabled ? "关闭自动签到" : "开启自动签到", "auto", account,
                                  {enabled: !account.autoEnabled}));
    }
    if (supported && account.status === "suspended") actions.append(creditButton("恢复账号", "resume", account));
    actions.append(creditButton("移除", "remove", account));
    row.append(title, detail);
    if (parts.length) {
      const list = document.createElement("details");
      const summary = document.createElement("summary");
      summary.textContent = "额度明细";
      list.append(summary);
      for (const part of parts) {
        const entry = document.createElement("p");
        entry.textContent = `${part.name} · 剩余 ${part.remaining}`;
        list.append(entry);
      }
      row.append(list);
    }
    if (supported && account.autoEnabled && account.nextRunAt) {
      const plan = document.createElement("p");
      plan.className = "muted";
      const next = new Date(account.nextRunAt);
      const day = next.toLocaleDateString("en-CA", {timeZone: "Asia/Shanghai"});
      const today = new Date().toLocaleDateString("en-CA", {timeZone: "Asia/Shanghai"});
      const label = outcome?.journalStatus === "retryable" && day === today ? "失败重试" : "下次计划";
      plan.textContent = label + " " + next.toLocaleString("zh-CN", {timeZone: "Asia/Shanghai", hour12: false});
      row.append(plan);
    }
    row.append(actions);
    fragment.append(row);
  }
  get("credit-accounts").replaceChildren(fragment);
  creditAccountsSignature = signature;
}

function invalidateCredit() {
  creditSequence++;
  creditRefreshNeeded = true;
}

function refreshCredit() {
  invalidateCredit();
  if (!creditVisible()) return;
  creditRefreshNeeded = false;
  creditPoll.refresh();
}

function creditVisible() {
  return !document.hidden && Boolean(featureState["ai-checkin"]) &&
    (currentTab === "stats" || currentTab === "ai");
}

async function renderCredit() {
  if (!creditVisible()) {
    creditRefreshNeeded = true;
    return;
  }
  const sequence = ++creditSequence;
  const isCurrent = () => sequence === creditSequence && creditVisible();
  creditRefreshNeeded = false;
  setCreditBusy(true);
  if (!creditAccountsSnapshot) setCreditPlaceholder("正在读取 AI 账号…");
  try {
    const data = await api("credit", undefined, {isCurrent, retries: 2});
    if (!isCurrent()) return;
    if (!data || !Array.isArray(data.accounts) || !data.daily || !Array.isArray(data.daily.items)) {
      throw Object.assign(new Error("AI 账号响应格式无效"), {invalid: true});
    }
    if (!creditVariants.size) {
      const select = get("credit-import").elements.variant;
      for (const {id, variants} of data.catalog) {
        for (const variant of variants) {
          const key = `${id}/${variant.id}`;
          creditVariants.set(key, {...variant, provider: id});
          select.add(new Option(variant.label, key));
        }
      }
      renderCreditFields();
    }
    renderCreditAccounts(data.accounts, data.daily);
    creditAccountsSnapshot = {accounts: data.accounts, daily: data.daily};
    if (!aiSettingsLoaded && !drafts.has(get("credit-settings"))) {
      const fields = get("credit-settings").elements;
      for (const key of ["checkinTime", "jitterMinutes", "refreshMinutes"]) fields[key].value = data.settings[key];
      fields.catchup.checked = data.settings.catchup;
      aiSettingsLoaded = true;
    }
    get("ai-stats").replaceChildren(...data.stats.slice().reverse().map((row) => tableRow([row.day, row.count])));
    if (!data.stats.length) get("ai-stats").append(tableRow(["暂无历史记录", "—"]));
    get("ai-log").replaceChildren(...data.history.map((row) => {
      const item = document.createElement("li");
      const when = new Date(row.at).toLocaleString("zh-CN", {timeZone: "Asia/Shanghai", hour12: false});
      const status = creditStatuses[row.detail?.status] || row.detail?.status || "完成";
      item.textContent = `${when} · 账号 #${row.accountId} · ${status}${row.detail?.message ? " · " + row.detail.message : ""}`;
      return item;
    }));
    if (!data.history.length) get("ai-log").textContent = "暂无签到记录";
    setCreditStatus("");
  } catch (error) {
    if (!isCurrent() || error.stale) return;
    showCreditReadError(error);
    throw error;
  } finally {
    if (sequence === creditSequence || !creditVisible()) setCreditBusy(false);
  }
}

get("credit-import").elements.variant.addEventListener("change", renderCreditFields);
onSubmit("credit-import", async () => {
  const variant = selectedVariant();
  if (!variant) throw new Error("请先选择平台");
  const fields = {};
  for (const input of get("credit-fields").querySelectorAll("input")) {
    if (input.value.trim()) fields[input.name] = input.value.trim();
    if (privateFields.has(input.name)) input.value = "";
  }
  await api("credit/import", {provider: variant.provider, variant: variant.id, fields});
  notice("AI 账号已导入");
}, refreshCredit);
onSubmit("credit-settings", async (fields) => {
  await api("credit/settings", {
    checkinTime: fields.checkinTime.value, jitterMinutes: fields.jitterMinutes.valueAsNumber,
    refreshMinutes: fields.refreshMinutes.valueAsNumber, catchup: fields.catchup.checked,
  });
  notice("AI 设置已保存");
}, refreshCredit);
get("credit-close").addEventListener("click", () => {
  aiAuth++;
  get("credit-qr").hidden = true;
  get("credit-qr-image").removeAttribute("src");
  get("credit-link").removeAttribute("href");
});
get("credit-auth").addEventListener("click", (event) => run(event.currentTarget, async () => {
  const variant = selectedVariant();
  const attempt = ++aiAuth;
  const isCurrent = () => attempt === aiAuth;
  const result = await api("credit/authStart", {provider: variant.provider, variant: variant.id}, {isCurrent});
  if (!isCurrent()) return;
  if (typeof result.qr !== "string" || !result.qr.startsWith("data:image/png;base64,"))
    throw new Error("授权二维码响应格式无效，请重新开始");
  const url = new URL(result.url);
  if (url.protocol !== "https:") throw new Error("平台授权链接无效");
  get("credit-qr-image").src = result.qr;
  get("credit-link").href = url.href;
  get("credit-qr").hidden = false;
  notice("请在官方页面完成授权");
  try {
    while (isCurrent()) {
      await pause(3500);
      if (!isCurrent()) return;
      const state = await api("credit/authPoll", {}, {isCurrent});
      if (!isCurrent()) return;
      if (state.status === "pending") continue;
      if (state.status === "ready") notice("AI 账号已授权");
      else if (state.status === "expired") notice("授权已过期，请重新开始", true);
      else notice("授权状态无法确认，请核对账号列表", true);
      return;
    }
  } finally {
    if (isCurrent()) get("credit-close").click();
  }
}, refreshCredit));
get("retry-credit").addEventListener("click", refreshCredit);
document.addEventListener("visibilitychange", () => {
  if (document.hidden) invalidateCredit();
  else if (creditRefreshNeeded && creditVisible()) refreshCredit();
});
const creditPoll = window.TaskDockRequest.poll(renderCredit, 15000, {immediate: true});
