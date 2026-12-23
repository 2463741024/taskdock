"use strict";

const get = (id) => document.getElementById(id);
const localToken = document.querySelector('meta[name="local-token"]').content;
const modes = ["qr", "sms", "cookie"];
const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
let flow = 0;
let settingsLoaded = false;
let accountSignature;
let accountSnapshot = [];
let accountRevision = 0;
let statusSequence = 0;
let saveSequence = 0;
let editVersion = 0;
const noteEdits = new Map();
const noteSaves = new Map();
const drafts = new Map();
let activitySignature;
let savedCodesSignature;
let savedCodeCards = new Map();
let verification;
let currentTab = "accounts";
let statsTab = "today";
const workbenchTabs = {sign: "daily", redeem: "daily"};
const GAME_ORDER = ["原神", "崩坏：星穹铁道", "绝区零", "崩坏3", "崩坏学园2", "未定事件簿"];
let featureState = {};
function gameRank(name) {
  const rank = GAME_ORDER.indexOf(name);
  return rank < 0 ? GAME_ORDER.length : rank;
}
function showPage() {
  const main = document.querySelector("main");
  main.classList.toggle("platform-layout", ["accounts", "sign", "redeem"].includes(currentTab));
  main.classList.toggle("stats-layout", currentTab === "stats");
  main.classList.toggle("mail-layout", currentTab === "mail");
  main.querySelectorAll("[data-page]").forEach(element => {
    const {page, workbenchView, statsView, feature} = element.dataset;
    element.hidden = !page.split(" ").includes(currentTab) ||
      Boolean(workbenchView && workbenchView !== workbenchTabs[currentTab]) ||
      Boolean(statsView && statsView !== statsTab) ||
      Boolean(feature && !featureState[feature]);
  });
}
function filterLogs() {
  const query = get("log-search").value.trim().toLowerCase();
  let visible = 0;
  for (const row of get("activity").children) {
    row.hidden = !row.textContent.toLowerCase().includes(query);
    if (!row.hidden) visible++;
  }
  get("activity-count").textContent = `${visible} 条`;
  get("activity-empty").hidden = visible > 0;
  get("activity-empty").textContent = query ? "没有匹配的日志" : "暂无运行日志";
}
get("log-search").addEventListener("input", filterLogs);
document.querySelectorAll("[data-stats-tab]").forEach(button => {
  button.addEventListener("click", () => {
    statsTab = button.dataset.statsTab;
    document.querySelectorAll("[data-stats-tab]").forEach(tab => tab.setAttribute("aria-pressed", String(tab === button)));
    showPage();
  });
});
document.querySelectorAll("[data-workbench-tab]").forEach(button => {
  button.addEventListener("click", () => {
    const nav = button.parentElement;
    workbenchTabs[nav.dataset.page] = button.dataset.workbenchTab;
    nav.querySelectorAll("[data-workbench-tab]").forEach(tab => tab.setAttribute("aria-pressed", String(tab === button)));
    showPage();
  });
});
if (window.parent !== window) document.documentElement.classList.add("embedded");
window.addEventListener("message", event => {
  if (event.source !== window.parent || event.origin !== location.origin || event.data?.type !== "taskdock-view") return;
  if (["light", "dark"].includes(event.data.theme)) document.documentElement.dataset.theme = event.data.theme;
  const tab = event.data.tab === "game" ? "accounts" : event.data.tab;
  if (["accounts", "sign", "redeem", "ai", "stats", "mail"].includes(tab)) {
    if (currentTab !== tab) document.querySelector(`[data-tab="${tab}"]`)?.click();
  }
});

function api(path, input, controls = {}) {
  const options = {headers: {"X-Local-Token": localToken}, cache: "no-store", ...controls};
  if (input !== undefined) {
    if (!path.startsWith("credit/") && path !== "login/qr/status")
      options.validate = data => typeof data.message === "string" && data.message;
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(input);
  }
  return window.TaskDockRequest.request("api/" + path, options);
}

let loginEdited = false;
window.TaskDockRequest.setDirtyCheck(() => drafts.size > 0 || loginEdited || Boolean(verification) ||
  Array.from(noteEdits.values()).some(edit => edit.dirty));

function notice(message, isError = false) {
  get("status").textContent = message;
  get("status").dataset.error = isError;
}

async function run(button, action, readBack = refresh) {
  if (button.disabled) return;
  button.disabled = true;
  try {
    await action();
  } catch (error) {
    if (!error.stale) notice(error.message, true);
  } finally {
    button.disabled = false;
    readBack();
  }
}

function clearVerification() {
  verification = null;
  get("human").replaceChildren();
  get("human").hidden = true;
}

function showMode(mode) {
  flow++;
  loginEdited = false;
  for (const name of modes) get(name).hidden = name !== mode;
  get("qr-image").removeAttribute("src");
  get("qr-status").textContent = "";
  get("sms-send").reset();
  get("sms-send").hidden = false;
  get("sms-verify").reset();
  get("sms-verify").hidden = true;
  get("cookie").reset();
  clearVerification();
  return flow;
}

function finishNote(uid) {
  noteEdits.delete(uid);
  accountRevision++;
  accountSignature = undefined;
  renderAccounts(accountSnapshot);
}

async function saveNote(uid, input, save) {
  const draft = noteEdits.get(uid);
  if (!draft || noteSaves.has(uid)) return;
  const version = draft.version;
  const sequence = ++saveSequence;
  const note = input.value;
  noteSaves.set(uid, sequence);
  save.disabled = true;
  const isCurrent = () => noteSaves.get(uid) === sequence && noteEdits.get(uid)?.version === version;
  try {
    const result = await api("account/note", {uid, note});
    if (!isCurrent()) return;
    accountSnapshot = accountSnapshot.map(account => account.uid === uid ? {...account, note} : account);
    finishNote(uid);
    notice(result.message);
  } catch (error) {
    if (isCurrent() && !error.stale) notice(error.message, true);
  } finally {
    if (noteSaves.get(uid) === sequence) {
      noteSaves.delete(uid);
      save.disabled = false;
      const current = noteEdits.get(uid);
      if (current) current.save.disabled = false;
    }
    refresh();
  }
}

function renderAccounts(accounts) {
  accountSnapshot = accounts;
  const signature = JSON.stringify(accounts);
  if (signature === accountSignature) return;
  accountSignature = signature;
  const select = get("redeem").elements.uid;
  const previous = select.value;
  const list = get("accounts");
  select.replaceChildren();
  // Never detach a live editor, even if its account disappears from a snapshot.
  for (const row of Array.from(list.children)) {
    if (!noteEdits.has(row.dataset.uid)) row.remove();
  }
  let anchor = list.firstElementChild;
  if (!accounts.length && !noteEdits.size) {
    const item = document.createElement("li");
    item.textContent = "尚未添加账号";
    list.append(item);
    select.add(new Option("请先登录", ""));
  }
  const methods = {qr: "扫码", sms: "短信", cookie: "Cookie"};
  for (const account of accounts) {
    const uid = account.uid;
    select.add(new Option(account.note ? `${account.note} · ${uid}` : uid, uid));
    const active = noteEdits.get(uid);
    if (active) {
      anchor = active.item.nextElementSibling;
      continue;
    }
    const item = document.createElement("li");
    item.dataset.uid = uid;
    const name = document.createElement("span");
    name.className = "account-name";
    const title = document.createElement("strong");
    title.textContent = account.note || `账号 ${account.uid}`;
    const detail = document.createElement("small");
    detail.textContent = `${account.note ? `账号 ${account.uid} · ` : ""}${methods[account.source] || account.source}`;
    name.append(title, detail);
    const actions = document.createElement("div");
    actions.className = "actions";
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "secondary";
    edit.textContent = account.note ? "修改备注" : "添加备注";
    const form = document.createElement("form");
    form.className = "account-note-form";
    form.hidden = true;
    const label = document.createElement("label");
    label.textContent = "账号备注";
    const input = document.createElement("input");
    input.type = "text";
    input.maxLength = 40;
    input.value = account.note || "";
    input.autocomplete = "off";
    label.append(input);
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = "保存";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "secondary";
    cancel.textContent = "取消";
    const formActions = document.createElement("div");
    formActions.className = "actions";
    formActions.append(save, cancel);
    form.append(label, formActions);
    edit.addEventListener("click", () => {
      noteEdits.set(uid, {item, save, version: ++editVersion, dirty: false});
      save.disabled = noteSaves.has(uid);
      remove.disabled = true;
      form.hidden = false;
      edit.hidden = true;
      input.focus();
    });
    input.addEventListener("input", () => {
      const draft = noteEdits.get(uid);
      draft.version = ++editVersion;
      const saved = accountSnapshot.find(row => row.uid === uid);
      draft.dirty = noteSaves.has(uid) || !saved || input.value !== (saved.note || "");
    });
    cancel.addEventListener("click", () => {
      if (noteEdits.get(uid).dirty && !window.confirm("放弃未保存的账号备注？")) return;
      finishNote(uid);
      Array.from(list.children).find(row => row.dataset.uid === uid)?.querySelector("button")?.focus();
    });
    form.addEventListener("submit", event => {
      event.preventDefault();
      saveNote(uid, input, save);
    });
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "secondary";
    remove.textContent = "移除";
    remove.addEventListener("click", () => {
      if (!window.confirm(`移除账号 ${account.uid} 的本地登录凭据？`)) return;
      run(remove, async () => {
        const result = await api("account/remove", {uid: account.uid});
        notice(result.message);
      });
    });
    actions.append(edit, remove);
    item.append(name, actions, form);
    list.insertBefore(item, anchor);
  }
  if (accounts.some((account) => account.uid === previous)) select.value = previous;
  else get("redeem").elements.retry_uncertain.checked = false;
}

function refresh() {
  // Supersede any pre-write status result; the poller queues a fresh GET.
  statusSequence++;
  statusPoll.refresh();
}

async function renderStatus() {
  const sequence = ++statusSequence;
  const revision = accountRevision;
  const state = await api("status", undefined, {isCurrent: () => sequence === statusSequence});
  if (sequence !== statusSequence) return;
  const hadCredit = featureState["ai-checkin"];
  featureState = state.features;
  const creditTab = currentTab === "stats" || currentTab === "ai";
  if (hadCredit && !featureState["ai-checkin"] && creditTab) invalidateCredit();
  if (!hadCredit && featureState["ai-checkin"] && creditTab)
    refreshCredit();
  if (revision === accountRevision) renderAccounts(state.accounts);
  document.querySelectorAll("[data-feature]:not([data-page])").forEach((element) => {
    element.hidden = !state.features[element.dataset.feature];
  });
  const retry = get("redeem").elements.retry_uncertain;
  retry.disabled = !state.can_retry_uncertain;
  get("redeem-retry").hidden = retry.disabled;
  if (retry.disabled) retry.checked = false;
  showPage();
  if (!settingsLoaded) {
    for (const [key, value] of Object.entries(state.settings)) {
      const fields = get("settings").elements[key] ? get("settings").elements : get("redeem-settings").elements;
      if (!fields[key] || drafts.has(fields[key].form)) continue;
      if (typeof value === "boolean") fields[key].checked = value;
      else fields[key].value = value;
    }
    const scanFields = get("redeem-settings").elements;
    if (!drafts.has(get("redeem-settings"))) {
      scanFields.scan_mode.value = state.settings.scan_at ? "daily" : "interval";
      if (!scanFields.scan_at.value) scanFields.scan_at.value = "09:00";
      updateScanMode();
    }
    settingsLoaded = true;
  }
  const signSchedule = get("scheduled-sign");
  const signZone = state.sign_timezone;
  const scanZone = state.scan_timezone;
  const retryTime = state.sign_retry_at ? new Date(state.sign_retry_at * 1000).toLocaleTimeString("zh-CN", {timeZone: signZone, hour12: false}) : "";
  signSchedule.hidden = !state.sign_scheduled_at && !retryTime;
  signSchedule.textContent = retryTime ? `失败重试 ${retryTime}（${signZone}）` : state.sign_scheduled_at ? `今日计划 ${state.sign_scheduled_at}（${signZone}）` : "";
  get("busy").textContent = state.busy ? "任务运行中" : "当前空闲";
  get("sign-busy").textContent = state.busy ? "任务运行中" : "当前空闲";
  renderSummary("account-summary", [
    ["已添加账号", state.accounts.length],
    ["已设置备注", state.accounts.filter(account => account.note).length],
    ["已绑定角色", state.accounts.reduce((count, account) => count + (account.roles?.length || 0), 0)],
  ]);
  const roles = state.accounts.flatMap(account =>
    [...(account.roles || [])]
      .sort((a, b) => gameRank(a.game) - gameRank(b.game) || a.game.localeCompare(b.game))
      .map(role => {
        const row = document.createElement("div");
        row.className = "report-row";
        const name = document.createElement("strong");
        name.textContent = `${account.note || `账号 ${account.uid}`} - ${role.game}`;
        const detail = document.createElement("span");
        detail.className = "report-detail";
        detail.textContent = `${role.region} · 角色尾号 ${role.tail}`;
        row.append(name, detail);
        return row;
      }),
  );
  get("account-roles").replaceChildren(...roles);
  if (!roles.length) get("account-roles").textContent = "暂无已保存的绑定角色";
  get("role-count").textContent = `${roles.length} 个角色`;
  renderSummary("code-summary", [
    ["已保存兑换码", state.saved_codes.length],
    ["未标记过期", state.saved_codes.filter(row => !row[4] || row[4] * 1000 > Date.now()).length],
    ["累计成功兑换", state.statistics.redeemed],
  ]);
  get("sign-accounts").textContent = `已添加 ${state.accounts.length} 个账号 · ${state.settings.auto_sign ? "自动签到已开启" : "自动签到未开启"}`;
  const nextScan = state.scan_scheduled_at
    ? new Date(state.scan_scheduled_at).toLocaleString("zh-CN", {
        timeZone: scanZone, month: "numeric", day: "numeric",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23",
      })
    : "";
  get("redeem-timezone").textContent = nextScan
    ? `下次计划：${nextScan}（${scanZone}）`
    : `检查时区：${scanZone}`;
  renderSavedCodes(state.saved_codes, scanZone, state);
  renderReport(state.report, state.statistics, state.report_items, signZone, state.accounts);
  const signature = JSON.stringify(state.activity);
  if (activitySignature !== signature) {
    activitySignature = signature;
    const items = state.activity.map(([timestamp, message]) => {
      const row = document.createElement("li");
      const date = new Date(timestamp * 1000);
      const stamp = document.createElement("time");
      stamp.dateTime = date.toISOString();
      stamp.textContent = date.toLocaleString("zh-CN", {timeZone: state.settings.timezone, hour12: false});
      row.append(stamp, document.createTextNode(message));
      return row;
    });
    get("activity").replaceChildren(...items);
    get("latest-activity").textContent = items.length ? "最近记录：" + items[0].querySelector("time").textContent : "";
    filterLogs();
  }
}

function renderSummary(id, values) {
  get(id).replaceChildren(...values.map(([label, value]) => {
    const item = document.createElement("div");
    const name = document.createElement("span");
    name.textContent = label;
    const text = document.createElement("strong");
    text.textContent = value;
    item.append(text, name);
    return item;
  }));
}

async function copyText(text) {
  if (window.isSecureContext && navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return;
    } catch {
      // The embedded frame may not have clipboard permission.
    }
  }
  const previousFocus = document.activeElement;
  const input = document.createElement("textarea");
  input.value = text;
  input.readOnly = true;
  input.tabIndex = -1;
  input.className = "clipboard-input";
  document.body.append(input);
  try {
    input.focus({preventScroll: true});
    input.select();
    if (!document.execCommand("copy")) throw new Error("Clipboard unavailable");
  } finally {
    input.remove();
    previousFocus?.focus({preventScroll: true});
  }
}

function filterSavedCodes() {
  const list = get("saved-codes");
  const empty = get("codes-empty");
  const hideExpired = get("hide-expired-codes").checked;
  let hasVisibleCodes = false;
  for (const entry of list.children) {
    entry.hidden = hideExpired && entry.hasAttribute("data-expired");
    if (!entry.hidden) hasVisibleCodes = true;
  }
  list.hidden = !hasVisibleCodes;
  empty.hidden = hasVisibleCodes;
  empty.textContent = list.childElementCount ? "没有未过期的兑换码" : "暂无保存记录";
}
get("hide-expired-codes").addEventListener("change", filterSavedCodes);

function renderSavedCodes(codes, zone, state) {
  const now = Date.now();
  const isExpired = (expiry) => Boolean(expiry && expiry * 1000 <= now);
  const canRedeem = !state.busy && state.accounts.length > 0 &&
    Boolean(state.features["genshin-redeem"] && state.features["miyoushe-account"]);
  const signature = JSON.stringify([codes, zone, canRedeem, codes.map(row => isExpired(row[4]))]);
  if (signature === savedCodesSignature) return;
  savedCodesSignature = signature;
  const format = (value) => new Date(value * 1000).toLocaleString("zh-CN", {
    timeZone: zone, hour12: false, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit"
  });
  const sources = {miyoushe: "米游社", github: "GitHub 公开码表"};
  const groups = new Map();
  for (const row of codes) {
    const [game, code, source, collected, expiry, title, content, published] = row;
    const key = JSON.stringify([game, title || code, source, expiry, content, published]);
    if (!groups.has(key)) groups.set(key, {game, source, collected, expiry, title, content, published, codes: []});
    groups.get(key).codes.push(code);
  }
  const list = get("saved-codes");
  const activeButton = document.activeElement;
  const focusedCard = activeButton?.closest(".code-entry");
  const nextCards = new Map();
  let nextFocus;
  list.replaceChildren(...Array.from(groups, ([key, group]) => {
    const previous = savedCodeCards.get(key);
    const card = document.createElement("article");
    card.className = "code-entry";
    nextCards.set(key, card);
    const restoreFocus = focusedCard && previous === focusedCard;
    const expired = isExpired(group.expiry);
    card.toggleAttribute("data-expired", expired);
    const title = document.createElement("h3");
    const titleText = document.createElement("span");
    titleText.textContent = group.title || group.game + "兑换码";
    title.append(titleText);
    if (expired) {
      const badge = document.createElement("span");
      badge.className = "code-expired";
      badge.textContent = "已过期";
      title.append(badge);
    }
    const meta = document.createElement("p");
    meta.className = "code-meta";
    meta.textContent = `${group.published ? "发布 " + format(group.published) : "采集 " + (group.collected ? format(group.collected) : "时间未知")} · ${group.expiry ? "有效至 " + format(group.expiry) : "有效期未提供"} · ${sources[group.source] || "历史记录"}`;
    card.append(title, meta);
    if (group.content) {
      const rewards = document.createElement("p");
      rewards.className = "code-rewards";
      rewards.textContent = group.content;
      card.append(rewards);
    }
    const feedback = previous?.querySelector(".code-copy-status") || document.createElement("span");
    feedback.className = "code-copy-status";
    feedback.setAttribute("role", "status");
    async function copyWithFeedback(text) {
      feedback.textContent = "";
      try {
        await copyText(text);
        feedback.classList.remove("error");
        feedback.textContent = "兑换码已复制";
      } catch {
        feedback.classList.add("error");
        feedback.textContent = "复制失败，请手动选择兑换码复制";
      }
    }
    const values = document.createElement("div");
    values.className = "code-values";
    for (const code of group.codes) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "code-copy";
      button.textContent = code;
      button.title = "复制";
      button.setAttribute("aria-label", `复制 ${code}`);
      button.addEventListener("click", () => copyWithFeedback(code));
      values.append(button);
      if (restoreFocus && activeButton.matches(".code-copy") && activeButton.textContent === code)
        nextFocus = button;
    }
    const actions = document.createElement("div");
    actions.className = "actions";
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "secondary";
    copy.textContent = "复制整组";
    copy.addEventListener("click", () => copyWithFeedback(group.codes.join("\n")));
    actions.append(copy);
    if (restoreFocus && (activeButton.matches(".actions button") || !nextFocus)) nextFocus = copy;
    if (!expired) {
      const redeem = document.createElement("button");
      redeem.type = "button";
      redeem.textContent = "兑换";
      redeem.disabled = !canRedeem || group.game !== "原神";
      redeem.title = "为当前账号兑换";
      redeem.addEventListener("click", () => run(redeem, async () => {
        const fields = get("redeem").elements;
        fields.retry_uncertain.checked = false;
        const uid = fields.uid.value;
        if (!uid) throw new Error("请先选择兑换账号");
        const result = await api("redeem", {uid, codes: group.codes.join("\n")});
        notice(result.message);
      }));
      actions.append(redeem);
      if (restoreFocus && activeButton.matches(".actions button:not(.secondary)"))
        nextFocus = redeem.disabled ? copy : redeem;
    }
    actions.append(feedback);
    card.append(values, actions);
    return card;
  }));
  savedCodeCards = nextCards;
  filterSavedCodes();
  if (nextFocus && !nextFocus.closest(".code-entry").hidden)
    nextFocus.focus({preventScroll: true});
  else if (focusedCard)
    get("hide-expired-codes").focus({preventScroll: true});
}

function renderReport(report, stats, items, zone, accounts = []) {
  const counts = {"成功 / 已完成": 0, "失败": 0, "跳过": 0, "未执行": 0};
  for (const [, , , status] of report) {
    const key = ["成功", "已完成"].includes(status) ? "成功 / 已完成" : status;
    if (key in counts) counts[key]++;
  }
  get("stats-summary").replaceChildren(...Object.entries(counts).map(([label, count]) => {
    const item = document.createElement("div");
    const value = document.createElement("strong");
    value.textContent = count;
    if (label === "失败" && count) value.className = "failure";
    const name = document.createElement("span");
    name.textContent = label;
    item.append(value, name);
    return item;
  }));
  get("report-count").textContent = `${report.length} 项`;
  renderSummary("sign-summary", Object.entries(counts));
  const accountNames = new Map(accounts.map(account => [account.uid, account.note || `账号 ${account.uid}`]));
  const entries = items || report.map(([uid, target, label, status, detail]) => ({
    account_name: accountNames.get(uid) || `账号 ${uid}`,
    game: target === "community" ? "米游社" : label.split(" · ")[1] || "游戏角色",
    at: null, status, detail,
  }));
  const pendingLabels = new Set(["待执行", "等待执行", "未执行"]);
  const lines = entries.map(({account_name, game, at, status, detail}) => {
    const row = document.createElement("div");
    row.className = "report-row";
    const badge = document.createElement("span");
    badge.className = "result-badge" + (status === "失败" ? " failure" : ["成功", "已完成"].includes(status) ? " success" : "");
    badge.textContent = status;
    const name = document.createElement("strong");
    name.className = "report-heading";
    const pending = pendingLabels.has(status);
    if (at || !pending) {
      const stamp = document.createElement("time");
      if (at) {
        const date = new Date(at * 1000);
        stamp.dateTime = date.toISOString();
        stamp.textContent = date.toLocaleTimeString("zh-CN", {timeZone: zone, hour12: false});
      } else {
        stamp.textContent = "时间未知";
      }
      name.append(stamp, " - ");
    }
    name.append(`${account_name} - ${game}`);
    const showDetail = detail && !(pending && pendingLabels.has(detail.trim()));
    if (showDetail) name.title = detail;
    row.append(name, badge);
    if (!["成功", "已完成"].includes(status) && showDetail) {
      const reason = document.createElement("span");
      reason.className = "report-detail";
      reason.textContent = detail;
      row.append(reason);
    }
    return row;
  });
  const target = get("today-report");
  target.replaceChildren(...lines);
  if (!lines.length) target.textContent = "还没有签到记录";
  get("sign-report").replaceChildren(...Array.from(target.childNodes, row => row.cloneNode(true)));
  const days = new Map();
  for (const [day, status, count] of stats.checkins) {
    if (!days.has(day)) days.set(day, {});
    days.get(day)[status] = count;
  }
  get("mi-stats").replaceChildren(...Array.from(days).reverse().map(([day, values]) =>
    tableRow([day, ...["成功", "已完成", "失败", "跳过"].map((key) => values[key] || 0)])));
  if (!days.size) get("mi-stats").append(tableRow(["暂无历史记录", "—", "—", "—", "—"]));
  get("redeem-count").textContent = `累计成功兑换 ${stats.redeemed} 次`;
}

function tableRow(values) {
  const row = document.createElement("tr");
  for (const value of values) {
    const cell = document.createElement("td");
    cell.textContent = value;
    row.append(cell);
  }
  return row;
}

function loggedIn(result) {
  showMode();
  notice(result.message);
}

document.querySelectorAll("[data-open]").forEach((button) => {
  button.addEventListener("click", () => showMode(button.dataset.open));
});
document.querySelectorAll("[data-close]").forEach((button) => {
  button.addEventListener("click", () => showMode());
});

get("start-qr").addEventListener("click", (event) => {
  const ticketFlow = showMode("qr");
  const isCurrent = () => ticketFlow === flow;
  run(event.currentTarget, async () => {
    get("qr-status").textContent = "正在生成二维码…";
    try {
      const result = await api("login/qr", {}, {isCurrent});
      if (!isCurrent()) return;
      if (typeof result.qr !== "string" || !result.qr.startsWith("data:image/png;base64,"))
        throw new Error("二维码响应格式无效，请重新开始");
      get("qr-image").src = result.qr;
      get("qr-status").textContent = result.message;
      while (isCurrent()) {
        await pause(2800);
        if (!isCurrent()) return;
        const state = await api("login/qr/status", {}, {isCurrent});
        if (!isCurrent()) return;
        if (state.message && !state.status) return loggedIn(state);
        if (!["waiting", "Init", "Created", "Scanned"].includes(state.status))
          throw new Error("扫码状态无法确认，请核对账号列表");
        if (state.status === "Scanned") get("qr-status").textContent = "已扫码，请在手机确认";
      }
    } catch (error) {
      if (isCurrent()) get("qr-status").textContent = error.message;
    }
  });
});

function humanCheck(challenge) {
  clearVerification();
  const frame = document.createElement("iframe");
  frame.setAttribute("sandbox", "allow-scripts");
  frame.title = "极验人机验证";
  frame.src = "verify";
  frame.referrerPolicy = "no-referrer";
  verification = {frame, challenge, submitted: false};
  get("human").append(frame);
  get("human").hidden = false;
}

function handleSms(result, expectedFlow) {
  if (expectedFlow !== flow) return;
  if (result.challenge) {
    humanCheck(result.challenge);
    notice(result.message);
  } else if (result.code_sent) {
    clearVerification();
    get("sms-send").hidden = true;
    get("sms-verify").hidden = false;
    get("sms-verify").elements.code.focus();
    notice(result.message);
  } else {
    loggedIn(result);
  }
}

window.addEventListener("message", async (event) => {
  const active = verification;
  if (!active || event.origin !== "null" || event.source !== active.frame.contentWindow) return;
  if (event.data?.type === "ready") {
    active.frame.contentWindow.postMessage({type: "configure", challenge: active.challenge}, "*");
  } else if (event.data?.type === "proof" && !active.submitted) {
    active.submitted = true;
    const expectedFlow = flow;
    try {
      handleSms(await api("login/sms/human", {proof: event.data.proof},
        {isCurrent: () => expectedFlow === flow}), expectedFlow);
    } catch (error) {
      if (expectedFlow === flow) notice(error.message, true);
      if (verification === active) clearVerification();
    } finally {
      refresh();
    }
  }
});

function onSubmit(id, action, readBack = refresh) {
  const form = get(id);
  const login = ["sms-send", "sms-verify", "cookie"].includes(id);
  if (login) form.addEventListener("input", () => { loginEdited = true; });
  else form.addEventListener("input", () => drafts.set(form, ++editVersion));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (form.inert) return;
    const version = drafts.get(form);
    run(event.submitter || form.querySelector("[type=submit]"), async () => {
      await action(form.elements, () => drafts.get(form) === version);
      if (drafts.get(form) === version) drafts.delete(form);
    }, readBack);
  });
}

onSubmit("sms-send", async (fields) => {
  const expectedFlow = flow;
  handleSms(await api("login/sms", {phone: fields.phone.value}, {isCurrent: () => flow === expectedFlow}), expectedFlow);
});
onSubmit("sms-verify", async (fields) => {
  const expectedFlow = flow;
  handleSms(await api("login/sms/verify", {code: fields.code.value}, {isCurrent: () => flow === expectedFlow}), expectedFlow);
});
onSubmit("cookie", async (fields) => {
  const expectedFlow = flow;
  const cookie = fields.cookie.value;
  fields.cookie.value = "";
  const result = await api("login/cookie", {cookie}, {isCurrent: () => flow === expectedFlow});
  if (expectedFlow === flow) loggedIn(result);
});
onSubmit("settings", async (fields) => {
  const result = await api("settings", {
    auto_sign: fields.auto_sign.checked,
    sign_at: fields.sign_at.value,
    sign_jitter_minutes: fields.sign_jitter_minutes.valueAsNumber,
    timezone: fields.timezone.value.trim(),
  });
  notice(result.message);
  activitySignature = undefined;
});
function updateScanMode() {
  const fields = get("redeem-settings").elements;
  const daily = fields.scan_mode.value === "daily";
  get("scan-daily").hidden = !daily;
  get("scan-interval").hidden = daily;
  fields.scan_at.disabled = !daily;
  fields.scan_at.required = daily;
  fields.scan_minutes.disabled = daily;
}
get("redeem-settings").elements.scan_mode.addEventListener("change", updateScanMode);
onSubmit("redeem-settings", async (fields) => {
  const daily = fields.scan_mode.value === "daily";
  const result = await api("settings", {
    auto_redeem: fields.auto_redeem.checked,
    github_codes: fields.github_codes.checked,
    scan_at: daily ? fields.scan_at.value : "",
    ...(daily ? {} : {scan_minutes: fields.scan_minutes.valueAsNumber}),
  });
  notice(result.message);
});
onSubmit("redeem", async (fields, isCurrent) => {
  const input = {uid: fields.uid.value, codes: fields.codes.value};
  if (fields.retry_uncertain.checked && !fields.retry_uncertain.disabled) {
    input.retry_uncertain = true;
    fields.retry_uncertain.checked = false;
  }
  const result = await api("redeem", input);
  if (isCurrent()) fields.codes.value = "";
  notice(result.message);
});
const redeemFields = get("redeem").elements;
redeemFields.uid.addEventListener("change", () => { redeemFields.retry_uncertain.checked = false; });
redeemFields.codes.addEventListener("input", () => { redeemFields.retry_uncertain.checked = false; });
document.querySelectorAll("[data-job]").forEach((button) => {
  button.addEventListener("click", () => run(button, async () => {
    const result = await api("tasks", {job: button.dataset.job});
    notice(result.message);
  }));
});

const mailForm = get("mail");
let mailSequence = 0;
let loadingMail;
let savingMail = false;
let mailLoaded = false;
function blockMail(busy) {
  mailForm.inert = busy || !mailLoaded;
  if (busy) mailForm.setAttribute("aria-busy", "true");
  else mailForm.removeAttribute("aria-busy");
}
function mailReadError(error) {
  get("mail-read-error").textContent = error ? error.message : "";
  get("mail-read-error").hidden = !error;
  get("retry-mail").hidden = !error;
}
function fillMail(config) {
  const fields = mailForm.elements;
  for (const key of ["enabled", "redeem_enabled", "host", "port", "security", "username", "sender"]) {
    if (!(key in config)) continue;
    if (fields[key].type === "checkbox") fields[key].checked = config[key];
    else fields[key].value = config[key];
  }
  fields.recipient.value = Array.isArray(config.recipients) ? config.recipients.join("\n") : config.recipient ?? "";
  fields.password.value = "";
  fields.clear_password.checked = false;
  fields.password.placeholder = config.has_password ? "已保存，留空保留" : "";
  fields.daily_format.value = config.daily_format || "text";
  fields.daily_format.disabled = !config.daily_format_supported;
  get("mail-daily-format").hidden = fields.daily_format.disabled;
  const policy = get("mail-delivery-policy");
  policy.disabled = !config.delivery_policy_supported;
  get("mail-policy-details").hidden = policy.disabled;
  fields.quiet_start.value = config.delivery?.quiet_start || "";
  fields.quiet_end.value = config.delivery?.quiet_end || "";
  for (const select of policy.querySelectorAll("[data-mail-event]"))
    select.value = config.delivery?.events?.[select.dataset.mailEvent] || "all";
}
async function loadMail(background = false) {
  if (currentTab !== "mail" || document.hidden || savingMail || loadingMail) return;
  const version = drafts.get(mailForm);
  if (!background && version !== undefined) return;
  const sequence = ++mailSequence;
  const isCurrent = () => currentTab === "mail" && mailSequence === sequence &&
    !document.hidden && drafts.get(mailForm) === version;
  mailReadError();
  if (!background) {
    loadingMail = sequence;
    mailLoaded = false;
    blockMail(true);
  }
  try {
    const config = await api("mail", undefined, {isCurrent, retries: 1});
    if (!isCurrent()) return;
    if (drafts.has(mailForm)) {
      mailForm.elements.password.placeholder = config.has_password ? "已保存，留空保留" : "";
      return;
    }
    fillMail(config);
    mailLoaded = true;
  } catch (error) {
    if (isCurrent() && !error.stale) mailReadError(error);
  } finally {
    if (loadingMail === sequence) {
      loadingMail = null;
      blockMail(false);
    }
  }
}
get("retry-mail").addEventListener("click", () => loadMail(mailLoaded));
document.addEventListener("visibilitychange", () => {
  if (!mailLoaded && get("retry-mail").hidden) loadMail();
});
onSubmit("mail", async (fields, isCurrent) => {
  if (!mailLoaded || savingMail || loadingMail) return;
  const config = Object.fromEntries(
    ["host", "security", "username", "password", "sender"].map((key) => [key, fields[key].value])
  );
  config.recipient = config.recipients = fields.recipient.value.trim();
  if (!fields.daily_format.disabled) config.daily_format = fields.daily_format.value;
  const policy = get("mail-delivery-policy");
  if (!policy.disabled) {
    config.delivery = {
      quiet_start: fields.quiet_start.value,
      quiet_end: fields.quiet_end.value,
      events: Object.fromEntries(Array.from(policy.querySelectorAll("[data-mail-event]"),
        select => [select.dataset.mailEvent, select.value])),
    };
  }
  Object.assign(config, {port: fields.port.valueAsNumber, enabled: fields.enabled.checked,
                         redeem_enabled: fields.redeem_enabled.checked,
                         clear_password: fields.clear_password.checked});
  savingMail = true;
  mailSequence++;
  blockMail(true);
  try {
    const result = await api("mail", config);
    if (!isCurrent()) return;
    fields.password.value = "";
    fields.clear_password.checked = false;
    notice(result.message);
    mailLoaded = false;
  } finally {
    savingMail = false;
    blockMail(false);
  }
}, () => loadMail(mailLoaded));
get("test-mail").addEventListener("click", (event) => run(event.currentTarget, async () => {
  const result = await api("mail/test", {}, {timeoutMs: 15000});
  notice(result.message);
}));

for (const tab of document.querySelectorAll("[data-tab]")) {
  tab.addEventListener("click", () => {
    const wasCreditTab = currentTab === "stats" || currentTab === "ai";
    currentTab = tab.dataset.tab;
    const creditTab = currentTab === "stats" || currentTab === "ai";
    if (wasCreditTab && !creditTab) invalidateCredit();
    if (currentTab !== "mail") {
      mailSequence++;
      loadingMail = null;
    }
    if (currentTab !== "redeem") redeemFields.retry_uncertain.checked = false;
    document.querySelectorAll("[data-tab]").forEach((button) => button.removeAttribute("aria-current"));
    tab.setAttribute("aria-current", "page");
    get("page-title").textContent = tab.textContent;
    showPage();
    notice("");
    if (currentTab === "mail") loadMail();
    if (creditTab && featureState["ai-checkin"]) refreshCredit();
  });
}

showPage();
let statusWarning = get("status").textContent;
const statusPoll = window.TaskDockRequest.poll(async () => {
  await renderStatus();
  if (get("status").textContent === statusWarning) notice("");
  statusWarning = null;
}, 5000, {
  immediate: true,
  onError(error) {
    statusWarning = error.message;
    notice(statusWarning, true);
  },
});
