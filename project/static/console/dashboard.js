export function createDashboard({ $, node, state, notice, resilience }) {
  let lastTimelineSignature, lastSchedulerSignature;
  let schedulerHealth = {};
  const missedTasks = new Set();
  function formatTimelineTime(timestamp) {
    if (typeof timestamp !== "number" || !Number.isFinite(timestamp)) return "";
    return new Date(timestamp * 1000).toLocaleString("zh-CN", {
      timeZone: "Asia/Shanghai",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    });
  }

  function renderTimeline(data) {
    // The response timestamp changes on every poll, even when the schedule does not.
    const signature = JSON.stringify([data.overdue, data.items, data.errors]);
    if (signature === lastTimelineSignature) return;
    const container = $("task-timeline");
    container.replaceChildren();
    $("timeline-summary").textContent = data.overdue ? `${data.overdue} 项逾期` : "";
    for (const task of data.items) {
      const row = node("div", undefined, "timeline-row");
      const plannedStamp = formatTimelineTime(task.planned_at);
      const nextStamp = formatTimelineTime(task.next_at);
      const stamp = plannedStamp || (nextStamp ? `下次 ${nextStamp}` : "待排期");
      const main = node("div", undefined, "timeline-main");
      main.append(node("span", task.title, "timeline-title"));
      const metaItems = [];
      if (plannedStamp && nextStamp && task.next_at !== task.planned_at) {
        metaItems.push(node("span", `下次 ${nextStamp}`, "timeline-next"));
      }
      const isUncertain = task.state === "uncertain" || task.uncertain === true;
      if (isUncertain) {
        metaItems.push(node("span", "结果待核实，不自动重试", "timeline-note"));
      }
      if (metaItems.length) {
        const meta = node("div", undefined, "timeline-meta");
        meta.append(...metaItems);
        main.append(meta);
      }
      const visualState = isUncertain ? "uncertain" : task.state;
      const label = isUncertain
        ? (task.state === "uncertain" && task.label ? task.label : "待核实")
        : task.label;
      row.append(node("time", stamp), main, node("span", label, "timeline-state " + visualState));
      container.append(row);
      const key = task.key + ":" + task.planned_at;
      if (visualState === "overdue" && !missedTasks.has(key)) {
        missedTasks.add(key);
        notice(task.title + " 已超过计划时间，请检查插件运行状态", true);
      }
    }
    for (const error of data.errors) container.append(node("p", error.message, "muted"));
    if (!data.items.length && !data.errors.length) container.append(node("p", "暂无已启用的任务计划", "muted"));
    lastTimelineSignature = signature;
  }

  function renderEvents(target, events) {
    $(target).replaceChildren(
      ...events.map((item) => {
        const row = node("div", undefined, "event");
        const date = new Date(item.at * 1000);
        const stamp = node("time", date.toLocaleString("zh-CN", { hour12: false }));
        stamp.dateTime = date.toISOString();
        const body = node("div", undefined, "event-body");
        const plugin = state.modules.installed.find(module => module.id === item.module) ||
          state.modules.catalog.find(module => module.id === item.module);
        const name = node("strong", item.module === "framework" ? "TaskDock" : plugin?.title || item.module, "event-module");
        name.title = item.module;
        const message = node("span", undefined, "event-message");
        const action = node("span", item.detail, "event-action");
        const result = node("span", item.status, "event-result" +
          (item.status === "失败" ? " failure" : item.status === "成功" ? " success" : ""));
        message.append(action);
        body.append(name, message);
        row.append(stamp, body, result);
        return row;
      }),
    );
    if (!events.length) $(target).textContent = "暂无运行记录";
  }

  function formatSchedulerTime(iso) {
    if (!iso || typeof iso !== "string") return "";
    const parsed = new Date(iso);
    if (Number.isNaN(parsed.getTime())) return "";
    return parsed.toLocaleTimeString("zh-CN", { hour12: false });
  }

  function buildSchedulerHealthNode(entry, { inline = false } = {}) {
    if (!entry || typeof entry !== "object") return null;
    const stateName = entry.scheduler_state;
    const outcome = entry.last_outcome;
    const consecutiveErrors = Number.isFinite(entry.consecutive_errors) ? entry.consecutive_errors : 0;
    let visualState = "unknown";
    let label = "调度：未知";
    if (stateName === "running") {
      visualState = "running";
      label = "调度：运行中";
    } else if (stateName === "degraded") {
      visualState = "degraded";
      label = `调度：连续异常 ${Math.max(1, consecutiveErrors)} 次`;
    } else if (stateName === "stopped") {
      visualState = "stopped";
      label = "调度：已停止";
    } else if (stateName === "idle") {
      if (outcome === "deferred") {
        visualState = "deferred";
        label = "调度：延期等待";
      } else {
        visualState = "ok";
        label = "调度：正常";
      }
    }

    const wrap = node(
      inline ? "span" : "div",
      undefined,
      inline ? "scheduler-health scheduler-health-inline" : "scheduler-health",
    );
    wrap.dataset.schedulerState = visualState;
    const badge = node("span", label, "scheduler-health-badge");
    wrap.append(badge);

    if (visualState === "degraded") {
      if (typeof entry.last_error_type === "string" && entry.last_error_type) {
        wrap.append(node("span", entry.last_error_type, "scheduler-error-type"));
      }
      const lastSuccess = formatSchedulerTime(entry.last_success_at);
      wrap.append(node("span", lastSuccess ? "上次成功 " + lastSuccess : "尚无成功记录", "scheduler-meta"));
    } else if (visualState === "running" && consecutiveErrors > 0) {
      wrap.append(node("span", `此前异常 ${consecutiveErrors} 次`, "scheduler-meta"));
    } else {
      const lastSuccess = formatSchedulerTime(entry.last_success_at);
      if (lastSuccess) {
        wrap.title = "上次调度成功：" + lastSuccess;
      }
    }
    return wrap;
  }

  function syncSchedulerHealthHost(host, entry, options = {}) {
    const existing = host.querySelector(":scope > .scheduler-health");
    const next = buildSchedulerHealthNode(entry, options);
    if (!next) {
      existing?.remove();
      return false;
    }
    if (existing) existing.replaceWith(next);
    else host.append(next);
    return true;
  }

  function renderSchedulerHealth({ data = schedulerHealth, force = false } = {}) {
    schedulerHealth = data;
    const signature = JSON.stringify(schedulerHealth);
    if (!force && signature === lastSchedulerSignature) return;
    for (const row of $("installed").querySelectorAll("article[data-plugin]")) {
      const host = row.querySelector(".plugin-identity > div");
      if (host) syncSchedulerHealthHost(host, schedulerHealth[row.dataset.plugin]);
    }
    const overview = $("overview-modules");
    for (const tile of overview.querySelectorAll(":scope > article[data-plugin]")) {
      const entry = schedulerHealth[tile.dataset.plugin];
      const metaHost = tile.querySelector(".module-meta");
      const hasEntry = metaHost ? syncSchedulerHealthHost(metaHost, entry, { inline: true }) : false;
      tile.dataset.hasScheduler = hasEntry ? "true" : "false";
    }
    lastSchedulerSignature = signature;
  }

  function hideDegradedStatus(elementId) {
    const el = $(elementId);
    if (!el) return;
    el.hidden = true;
    el.replaceChildren();
  }
  function showDegradedStatus(elementId, label, error, meta, partitionId) {
    const el = $(elementId);
    if (!el) return;
    const retrySeconds = Math.max(1, Math.round((meta?.nextDelayMs ?? 5000) / 1000));
    const lastOk = meta?.lastSuccessAt
      ? " · 上次成功 " + new Date(meta.lastSuccessAt).toLocaleTimeString("zh-CN", { hour12: false })
      : "";
    const message = `${label}暂不可用（连续失败 ${meta?.consecutiveFailures ?? 1} 次，${retrySeconds} 秒后重试${lastOk}）：${error?.message || "请求失败"}`;
    const retry = node("button", "重试", "section-retry");
    retry.type = "button";
    retry.onclick = () => {
      retry.disabled = true;
      void resilience.retryPartition(partitionId).finally(() => {
        if (retry.isConnected) retry.disabled = false;
      });
    };
    el.replaceChildren(node("span", message), retry);
    el.hidden = false;
  }
  function renderAbout(about) {
    $("last-check").textContent = about.last_check
      ? "最近检查：" + new Date(about.last_check * 1000).toLocaleString("zh-CN")
      : "尚未检查";
    renderEvents("overview-events", about.events.slice(0, 8));
    $("about-events").replaceChildren(
      ...(about.releases || []).map((release) => {
        const row = node("article", undefined, "framework-release");
        row.append(
          node(
            "h3",
            "v" + release.version + (release.version === about.version ? " · 当前版本" : ""),
          ),
        );
        const changes = node("ul");
        for (const change of release.changes) changes.append(node("li", change));
        row.append(changes);
        return row;
      }),
    );
    $("about-api").textContent = about.api;
    $("about-last-check").textContent = about.last_check
      ? new Date(about.last_check * 1000).toLocaleString("zh-CN")
      : "尚未检查";
    const repository = $("about-repository");
    const value = String(about.repository ?? "");
    if (repository.textContent !== value) {
      if (/^[A-Za-z0-9][A-Za-z0-9-]*\/(?!\.{1,2}$)[A-Za-z0-9_.-]+$/.test(value)) {
        const link = repository.querySelector("a") || node("a");
        link.textContent = value;
        link.href = `https://github.com/${value}`;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        if (link.parentElement !== repository) repository.replaceChildren(link);
      } else {
        repository.textContent = value;
      }
    }
  }

  function setHealth(status) {
    $("runtime-status").dataset.health = status;
    const message = { ok: "运行中", degraded: "需检查", offline: "重连中" }[status];
    if ($("runtime-health").textContent !== message) $("runtime-health").textContent = message;
  }

  return {
    renderTimeline, renderSchedulerHealth, renderAbout, showDegradedStatus, hideDegradedStatus, setHealth,
  };
}
