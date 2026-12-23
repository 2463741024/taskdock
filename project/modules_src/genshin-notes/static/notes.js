"use strict";
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="local-token"]').content;
let busy = false, serverBusy = false, dirty = false, revision = 0;
const node = (tag, text) => { const el = document.createElement(tag); el.textContent = text; return el; };
function api(action, data, isCurrent) {
  return window.TaskDockRequest.request("api/" + action, {isCurrent, method:data ? "POST" : "GET", cache:"no-store",
    validate: value => data ? !!value.message : value.settings && Array.isArray(value.notes),
    headers:{"X-Local-Token":token,"Content-Type":"application/json"}, body:data ? JSON.stringify(data) : undefined});
}
function toast(text, error=false) {
  const el = node("div",text); el.className = "toast" + (error ? " error" : "");
  $("notifications").append(el); setTimeout(() => el.remove(),8000);
}
async function load() {
  if (busy) return;
  const version = revision;
  const value = await api("status", undefined, () => version === revision);
  if (version !== revision) return;
  serverBusy = value.busy;
  if (!dirty) {
    for (const [key, val] of Object.entries(value.settings)) {
      const field = $("settings").elements[key];
      if (field.type === "checkbox") field.checked = val; else field.value = val;
    }
  }
  $("status").textContent = value.error || (value.busy ? "正在读取…" : "");
  $("refresh").disabled = value.busy || busy;
  $("settings").querySelector('[type="submit"]').disabled = value.busy || busy;
  $("notes").replaceChildren();
  for (const row of value.notes) {
    const article = document.createElement("article"); article.className = "resin-row";
    article.append(node("h3",`${row.game_name} · ${row.label} · ${row.region} · ${row.uid}`));
    if (row.current !== null) {
      article.append(node("strong",`${row.resource} ${row.current} / ${row.maximum}`));
      const bar = document.createElement("progress"); bar.max=row.maximum; bar.value=row.current;
      bar.setAttribute("aria-label",row.resource); article.append(bar);
      const time = new Date(row.full_at * 1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai"});
      article.append(node("p", row.current === row.maximum ? `${row.resource}已满` : "预计回满：" + time + "（UTC+8）"));
    }
    article.append(node("p",row.error || (row.stale ? "数据已过期，请刷新" : "更新：" + new Date(row.at*1000).toLocaleString("zh-CN"))));
    if (row.mail === "uncertain") article.append(node("p","邮件发送结果待核实，本轮不重复发送"));
    $("notes").append(article);
  }
  if (!value.notes.length) $("notes").append(node("p","暂无便笺记录"));
  window.lucide?.createIcons();
}
async function run(button, action) {
  const saving = button !== $("refresh");
  if (busy || serverBusy) return;
  revision++;
  busy=true; button.disabled=true;
  if (saving) $("settings").inert = true;
  try {
    const result=await action();
    if (saving) dirty = false;
    toast(result.message);
  }
  catch(error) { toast(error.message,true); }
  finally {
    busy=false;
    if (saving) $("settings").inert = false;
    button.disabled = serverBusy;
    poller.refresh();
  }
}
$("refresh").onclick = event => run(event.currentTarget,()=>api("refresh",{}));
$("settings").oninput = () => { dirty = true; };
window.TaskDockRequest.setDirtyCheck(() => dirty || busy);
$("settings").onsubmit = event => {
  event.preventDefault(); const f=event.currentTarget.elements;
  run(event.submitter || $("settings").querySelector('[type="submit"]'),()=>api("settings",{auto:f.auto.checked,email:f.email.checked,
    interval:Number(f.interval.value),before_minutes:Number(f.before_minutes.value)}));
};
const poller = window.TaskDockRequest.poll(load, 5000, {
  immediate: true, onError: error => { $("status").textContent = error.message; },
});
