export function createInstallations({ $, state, api, run, notice, confirmAction, resilience }) {
  let installation = null;
  let installationSeq = 0;
  let committedInstallationSeq = 0;
  let installationRead;
  let cancelPending = false;
  const installingIds = new Set();

  async function install(item, upload = {}) {
    const current = upload.installed_version === undefined
      ? state.modules.installed.find((row) => row.id === item.id)?.version
      : upload.installed_version;
    const comparison = current && item.version.localeCompare(current, "en", { numeric: true });
    const relation = upload.relation || (!current ? "install" : comparison > 0 ? "upgrade"
      : comparison < 0 ? "downgrade" : "reinstall");
    const titles = { install: "安装插件", upgrade: "升级插件", reinstall: "同版本重装插件", downgrade: "降级插件" };
    const versions = current && current !== item.version ? `${current} → ${item.version}` : item.version;
    if (
      !(await confirmAction(
        titles[relation],
        `${item.title} · ${versions}。` +
          (relation === "downgrade" ? "目标版本低于当前已安装版本，确认降级吗？" : "") +
          (item.source === "cache" ? "本机插件包未经来源认证，仅安装你信任的插件。" : "") +
          (current
            ? "受影响的运行中模块会暂时停止并恢复；任务保护期间将延迟执行。"
            : "请先安装所需依赖。"),
      ))
    )
      return false;
    return startInstallation({
      action: "install",
      id: item.id,
      source: item.source,
      version: item.version,
      sha256: item.sha256,
    });
  }

  $("upload-package").onclick = () => {
    if (state.actionBusy || state.installationBusy) { notice("正在执行其他操作，请稍后再上传"); return; }
    $("package-file").click();
  };
  $("package-file").onchange = async (event) => {
    const file = event.target.files[0];
    if (!file) return;
    event.target.value = "";
    const maxBytes = Number(event.target.dataset.maxBytes);
    if (!file.name.toLowerCase().endsWith(".zip") || file.size === 0 || file.size > maxBytes) {
      notice(`请选择非空且不超过 ${maxBytes} 字节的插件 ZIP 包`, true);
      return;
    }
    await run($("upload-package"), async () => {
      const form = new FormData();
      form.append("file", file);
      const result = await api("packages/upload", form);
      notice("插件包已校验，等待确认安装");
      const installed = await install(result.package, result);
      return installed === false ? { message: "插件包已保存到本机缓存，尚未安装" } : installed;
    });
  };

  function renderInstallation(job) {
    const previous = installation;
    const changed = previous?.id !== job?.id || previous?.state !== job?.state;
    installation = job;
    if (changed) {
      state.installationBusy = !!job && ["running", "cancelling"].includes(job.state);
      $("installation-progress").hidden = !job;
      $("installation-progress").setAttribute("aria-busy", String(state.installationBusy));
    }
    if (!job) return;
    const bar = $("installation-bar");
    const cancel = $("installation-cancel");
    if (changed) {
      $("installation-detail").open = state.installationBusy || job.state === "failed";
      bar.hidden = !state.installationBusy;
      cancel.hidden = !state.installationBusy;
      $("installation-retry").hidden = !["failed", "cancelled"].includes(job.state);
    }
    const disabled = cancelPending || job.state === "cancelling" || !job.cancellable;
    if (cancel.disabled !== disabled) cancel.disabled = disabled;
    const title = state.modules.installed.find(item => item.id === job.module)?.title || job.module;
    const heading = `${title} · ${job.version}`;
    if ($("installation-title").textContent !== heading) $("installation-title").textContent = heading;
    const phase = job.phase +
      (job.total ? ` · ${((job.completed ?? 0) / 1048576).toFixed(1)} / ${(job.total / 1048576).toFixed(1)} MB` : "");
    if ($("installation-phase").textContent !== phase) $("installation-phase").textContent = phase;
    if (changed || previous.total !== job.total || previous.completed !== job.completed) {
      if (job.total) {
        bar.max = job.total;
        bar.value = job.completed ?? 0;
      } else bar.removeAttribute("value");
    }
    const logs = $("installation-logs");
    const text = job.logs.map((line) =>
      `[${new Date(line.at * 1000).toLocaleTimeString("zh-CN")}] ${line.text}`).join("\n");
    if (logs.textContent === text) return;
    const following = logs.scrollHeight - logs.scrollTop - logs.clientHeight < 40;
    logs.textContent = text;
    if (following) logs.scrollTop = logs.scrollHeight;
  }

  function commitInstallation(job, reqSeq, isWrite = false) {
    if (isWrite) {
      committedInstallationSeq = ++installationSeq;
      renderInstallation(job);
      return true;
    }
    if (reqSeq < committedInstallationSeq) return false;
    committedInstallationSeq = reqSeq;
    renderInstallation(job);
    return true;
  }

  async function readInstallation() {
    // Share one GET between the core partition and foreground installer. Never
    // reuse a snapshot that predates an acknowledged submit or cancellation.
    while (installationRead && installationRead.seq < committedInstallationSeq)
      await installationRead.promise.catch(() => {});
    if (!installationRead) {
      const seq = ++installationSeq;
      const promise = api("installations").then(({ job }) => ({ job, seq }))
        .finally(() => { installationRead = null; });
      installationRead = { seq, promise };
    }
    return installationRead.promise;
  }

  async function startInstallation(payload) {
    if (installingIds.has(payload.id)) throw new Error("该插件正在更新，请稍后重试");
    installingIds.add(payload.id);
    try {
      const result = await submitInstallation(payload);
      if (payload.action === "install" && result?.delayed && result.reason_code === "missing_update_guard" &&
          result.can_stop_update === true && result.confirmation &&
          Array.isArray(result.affected) && result.affected.length &&
          result.affected.every(id => typeof id === "string" && id) &&
          await confirmAction(`停止并更新插件：${payload.id}`,
            `部分插件缺少定时任务保护接口。是否停止相关插件并立即更新？更新后将恢复：${result.affected.join("、")}`)) {
        return await submitInstallation({ ...payload, stop_update: true, confirmation: result.confirmation });
      }
      return result;
    } finally {
      installingIds.delete(payload.id);
    }
  }

  async function submitInstallation(payload) {
    const response = await api("modules", { ...payload, background: true });
    committedInstallationSeq = ++installationSeq;
    while (true) {
      let job, seq;
      try {
        ({ job, seq } = await readInstallation());
      } catch (error) {
        error.statusUnknown = true;
        error.message = `安装结果未知，请查看安装日志：${error.message}`;
        throw error;
      }
      if (!commitInstallation(job, seq, false)) continue;
      if (!job || job.id !== response.job) {
        const error = new Error("安装任务已变化，安装结果未知，请查看安装日志");
        error.statusUnknown = true;
        throw error;
      }
      if (job.state === "succeeded") return job.result;
      if (["failed", "cancelled"].includes(job.state)) {
        const error = new Error(job.error || job.phase);
        error.cancelled = job.state === "cancelled";
        throw error;
      }
      await new Promise((resolve) => setTimeout(resolve, 1000));
    }
  }

  $("batch-update").onclick = event => run(event.currentTarget, async () => {
    const candidates = [...state.modules.updates];
    if (!candidates.length || !await confirmAction("更新全部插件", `依次提交 ${candidates.length} 个可用更新，任务保护期间的更新会延迟。`)) return false;
    const status = $("batch-status");
    status.hidden = false;
    const results = { updated: 0, delayed: 0, failed: 0 };
    for (const [index, item] of candidates.entries()) {
      status.textContent = `更新 ${index + 1}/${candidates.length} · ${item.title}`;
      try {
        const result = await startInstallation({
          action: "install", id: item.id, source: item.source, version: item.version, sha256: item.sha256,
        });
        results[result?.delayed ? "delayed" : "updated"]++;
      } catch (error) {
        results.failed++;
        const message = error.statusUnknown
          ? `${item.title} · 安装结果未知，已暂停后续批量更新：${error.message}`
          : `${item.title} · ${error.message}`;
        notice(message, true);
        if (error.cancelled || error.statusUnknown || error.expired || state.returningToLogin) {
          results.failed += candidates.length - index - 1;
          break;
        }
      }
    }
    status.textContent = `已更新 ${results.updated} · 已延迟 ${results.delayed} · 未完成 ${results.failed}`;
    return results.failed ? false : { message: status.textContent };
  });
  $("installation-cancel").onclick = async () => {
    if (!installation || cancelPending) return;
    cancelPending = true;
    $("installation-cancel").disabled = true;
    try {
      const { job } = await api("installations", { action: "cancel", id: installation.id });
      commitInstallation(job, installationSeq, true);
    } catch (error) { notice(error.message, true); }
    finally {
      cancelPending = false;
      $("installation-cancel").disabled = !installation?.cancellable || installation.state === "cancelling";
    }
    void resilience.retryPartition("core");
  };
  $("installation-retry").onclick = (event) =>
    run(event.currentTarget, () => startInstallation(installation.request));

  return { install, startInstallation, readInstallation, commitInstallation, renderInstallation };
}
