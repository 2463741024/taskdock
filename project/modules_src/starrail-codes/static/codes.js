"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const token = document.querySelector('meta[name="local-token"]').content;
  const form = $("settings-form");
  const copiedTimers = new Map();
  let data = null;
  let dirty = false;
  let checking = false;
  let saving = false;
  let claimingCode = "";
  let revision = 0;
  let lastListSignature = "";

  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  };

  const formatTime = (value, emptyText) => {
    if (value == null || value <= 0) return emptyText;
    return new Intl.DateTimeFormat("zh-CN", {
      timeZone: "Asia/Shanghai",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(new Date(value * 1000));
  };

  function toast(text, error = false) {
    const container = $("toasts");
    const node = el("div", text, "codes-toast" + (error ? " error" : ""));
    node.setAttribute("role", error ? "alert" : "status");
    container.append(node);
    while (container.children.length > 3) container.firstElementChild.remove();
    setTimeout(() => node.remove(), error ? 12000 : 4500);
  }

  function api(path, body, timeoutMs = 12000, isCurrent) {
    const options = {
      headers: { "X-Local-Token": token },
      cache: "no-store",
      timeoutMs,
      isCurrent,
      validate: value => body !== undefined ? !!value.message :
        value.settings && value.summary && Array.isArray(value.codes),
    };
    if (body !== undefined) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    return window.TaskDockRequest.request("api/" + path, options);
  }

  function legacyCopy(text) {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.top = "-9999px";
    area.style.left = "-9999px";
    document.body.append(area);
    area.focus();
    area.select();
    if (typeof area.setSelectionRange === "function") {
      area.setSelectionRange(0, text.length);
    }
    let copied = false;
    try {
      copied = document.execCommand("copy");
    } catch {
      copied = false;
    } finally {
      area.remove();
    }
    return copied;
  }

  async function copyCode(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch {
        // Fallback to textarea copy below.
      }
    }
    return legacyCopy(text);
  }

  function mailBadge(item) {
    if (item.notify_state === "failed") return el("span", "邮件发送失败", "badge uncertain");
    if (item.notify_state === "sent") return el("span", "已邮件提醒", "badge sent");
    if (item.notify_state === "uncertain") return el("span", "投递待核实", "badge uncertain");
    if (item.notify_state === "sending") return el("span", "发送中", "badge");
    if (item.expired) return el("span", "未通知（已过期）", "badge");
    return el("span", "待通知", "badge");
  }

  function applyCopiedStyle(copyBtn, key) {
    const until = copiedTimers.get(key) || 0;
    const active = until > Date.now();
    copyBtn.textContent = active ? "已复制" : "复制";
    copyBtn.classList.toggle("copied", active);
  }

  function renderCard(item, archived) {
    const card = el("article", null, "code-card" + (archived ? " archived" : ""));
    const main = el("div", null, "code-main");
    const top = el("div", null, "code-top");
    top.append(
      el("code", item.code, "code-value"),
      el("span", item.title || "前瞻兑换码", "code-title"),
    );
    if (item.claimed) top.append(el("span", "已领取", "badge sent"));
    if (item.expired) top.append(el("span", "已过期", "badge expired"));
    top.append(mailBadge(item));

    const meta = el("div", null, "code-meta");
    meta.append(
      el("span", "预计过期：" + formatTime(item.expire_at, "未标注有效期")),
      el("span", "发现于 " + formatTime(item.discovered_at, "未知")),
    );
    main.append(top, meta);

    const actions = el("div", null, "code-actions");
    const key = item.code_key || item.code.toUpperCase();
    const copyBtn = el("button", "复制", "secondary");
    copyBtn.type = "button";
    applyCopiedStyle(copyBtn, key);
    copyBtn.addEventListener("click", async () => {
      const ok = await copyCode(item.code);
      if (ok) {
        copiedTimers.set(key, Date.now() + 2000);
        applyCopiedStyle(copyBtn, key);
        toast("已复制：" + item.code);
        setTimeout(() => {
          if (Date.now() >= (copiedTimers.get(key) || 0)) {
            copiedTimers.delete(key);
            if (copyBtn.isConnected) applyCopiedStyle(copyBtn, key);
          }
        }, 2050);
      } else {
        toast("复制失败，请手动选中兑换码复制", true);
      }
    });
    actions.append(copyBtn);

    if (!archived || item.claimed) {
      const targetClaimed = !item.claimed;
      const claimBtn = el(
        "button",
        targetClaimed ? "标记已领" : "撤销已领",
        targetClaimed ? "primary" : "secondary",
      );
      claimBtn.type = "button";
      claimBtn.disabled = Boolean(claimingCode);
      claimBtn.addEventListener("click", () => toggleClaim(item.code, targetClaimed));
      actions.append(claimBtn);
    }

    card.append(main, actions);
    return card;
  }

  function listSignature(codes) {
    return JSON.stringify(
      codes.map((c) => [
        c.code_key || c.code,
        c.title,
        c.expire_at,
        c.discovered_at,
        c.claimed,
        c.expired,
        c.notify_state,
      ]),
    ) + "|" + Boolean(claimingCode);
  }

  function render() {
    if (!data) return;
    const { settings, codes, summary, claim_hint, mail_available } = data;
    const active = codes.filter((item) => !item.expired && !item.claimed);
    const archived = codes.filter((item) => item.expired || item.claimed);

    $("available-count").textContent = String(summary.available ?? active.length);
    $("archive-count").textContent = String(archived.length);
    $("archive-badge").textContent = String(archived.length);
    $("last-checked").textContent = formatTime(settings.last_checked_at, "尚未检查");
    $("next-checked").textContent = settings.auto_check
      ? formatTime(settings.next_check_at, "等待首次检查")
      : "已关闭";
    if (claim_hint) $("claim-hint").textContent = "国服 · UTC+8 · " + claim_hint;

    const checkBtn = $("check-now");
    const isBusy = checking || data.busy;
    checkBtn.disabled = isBusy;
    checkBtn.querySelector("span").textContent = isBusy ? "检查中…" : "检查";

    const alerts = [];
    if (settings.last_error) {
      alerts.push(el("div", settings.last_error, "codes-alert" + (settings.last_status === "error" ? " error" : "")));
    }
    if (settings.last_warning && settings.last_warning !== settings.last_error) {
      alerts.push(el("div", settings.last_warning, "codes-alert"));
    }
    if (summary.uncertain > 0) {
      alerts.push(el("div", `有 ${summary.uncertain} 个兑换码的邮件投递结果待核实，为防重复发信不会自动重发。`, "codes-alert"));
    }
    $("status-alerts").replaceChildren(...alerts);

    const sig = listSignature(codes);
    if (sig !== lastListSignature) {
      lastListSignature = sig;
      if (active.length) {
        $("active-codes").replaceChildren(...active.map((item) => renderCard(item, false)));
      } else {
        $("active-codes").replaceChildren(
          el("p", "暂无可用兑换码", "codes-empty"),
        );
      }

      if (archived.length) {
        $("archive-codes").replaceChildren(...archived.map((item) => renderCard(item, true)));
      } else {
        $("archive-codes").replaceChildren(el("p", "暂无已领取或已过期兑换码。", "codes-empty"));
      }
    }

    $("mail-channel").textContent = mail_available
      ? "邮件通道已连接（mail-delivery），新码将自动合并为一封邮件提醒。"
      : "邮件插件未启用，当前仅在面板保存兑换码记录。";

    if (!dirty && !saving) {
      form.elements.namedItem("auto_check").checked = Boolean(settings.auto_check);
      form.elements.namedItem("email_enabled").checked = Boolean(settings.email_enabled);
      form.elements.namedItem("interval_hours").value = String(settings.interval_hours);
      form.inert = false;
      form.removeAttribute("aria-busy");
    }
  }

  async function refresh() {
    const version = revision;
    const snapshot = await api("status", undefined, 8000, () => version === revision);
    if (version !== revision) return;
    data = snapshot;
    render();
  }

  async function runCheck() {
    if (checking || data?.busy) return;
    checking = true;
    try {
      render();
      const response = await api("check", {}, 30000);
      toast(response.message || "检查完成");
    } catch (error) {
      toast(error.message, true);
    } finally {
      checking = false;
      revision++;
      render();
      poller.refresh();
    }
  }

  async function toggleClaim(code, claimed) {
    if (claimingCode) return;
    claimingCode = code;
    try {
      render();
      const response = await api("claim", { code, claimed }, 12000);
      toast(response.message || (claimed ? "已标记为领取" : "已取消领取标记"));
    } catch (error) {
      toast(error.message, true);
    } finally {
      claimingCode = "";
      revision++;
      render();
      poller.refresh();
    }
  }

  form.addEventListener("input", () => { dirty = true; });
  form.addEventListener("change", () => { dirty = true; });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (saving) return;
    const rawHours = form.elements.namedItem("interval_hours").value.trim();
    const intervalHours = Number(rawHours);
    if (!Number.isInteger(intervalHours) || intervalHours < 1 || intervalHours > 168) {
      $("settings-status").textContent = "检查间隔必须为 1 至 168 的整数";
      toast("检查间隔必须为 1 至 168 的整数", true);
      return;
    }
    saving = true;
    form.inert = true;
    $("settings-status").textContent = "正在保存…";
    try {
      const response = await api("settings", {
        auto_check: form.elements.namedItem("auto_check").checked,
        interval_hours: intervalHours,
        email_enabled: form.elements.namedItem("email_enabled").checked,
      }, 12000);
      dirty = false;
      $("settings-status").textContent = response.message || "设置已保存";
      toast(response.message || "设置已保存");
    } catch (error) {
      $("settings-status").textContent = error.message;
      toast(error.message, true);
    } finally {
      saving = false;
      form.inert = false;
      revision++;
      poller.refresh();
    }
  });

  $("check-now").addEventListener("click", runCheck);
  window.TaskDockRequest.setDirtyCheck(() => dirty || saving);
  if (window.lucide) window.lucide.createIcons();
  const poller = window.TaskDockRequest.poll(refresh, () => data?.busy || checking ? 1500 : 15000, {
    immediate: true, onError: error => toast(error.message, true),
  });
})();
