"use strict";
const $ = id => document.getElementById(id);
const token = document.querySelector('meta[name="local-token"]').content;
const node = (tag,text,cls) => { const el=document.createElement(tag); if(text!==undefined)el.textContent=text; if(cls)el.className=cls; return el; };
let state, busy=false, editing=null, original="";
let revision = 0, exportVersion = 0;
const lines = value => value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
const stamp = at => at ? new Date(at*1000).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai"}) : "尚未同步";
function toast(text,error=false) {
  const el=node("div",text,"toast"+(error?" error":"")); $("notifications").append(el);
  setTimeout(()=>el.remove(),8000);
}
function api(action,data,isCurrent) {
  return window.TaskDockRequest.request("api/"+action,{isCurrent,method:data?"POST":"GET",cache:"no-store",
    headers:{"X-Local-Token":token,"Content-Type":"application/json"},body:data?JSON.stringify(data):undefined});
}
function button(text,iconName,action) {
  const b=node("button"); b.type="button"; const i=node("i"); i.dataset.lucide=iconName; b.append(i,document.createTextNode(text));
  b.disabled=busy||state.busy; b.onclick=()=>action(b); return b;
}
async function run(button,action) {
  if (busy) return;
  if (state?.busy) {
    const message = "订阅正在同步，请稍后再操作";
    if ($("editor").open) $("edit-status").textContent = message;
    else if ($("import-dialog").open) $("import-status").textContent = message;
    else toast(message, true);
    return;
  }
  revision++;
  busy=true; button.disabled=true; $("edit-status").textContent="";
  const form = button.form;
  if (form) form.inert = true;
  $("email").disabled = $("add").disabled = $("import").disabled = true;
  $("feeds").inert = true;
  try { const value=await action(); toast(value.message); }
  catch(error) { toast(error.message,true); $("edit-status").textContent=error.message; }
  finally {
    busy=false;
    if (form) form.inert = false;
    $("email").disabled = $("add").disabled = $("import").disabled = Boolean(state?.busy);
    $("feeds").inert = false;
    button.disabled = Boolean(state?.busy);
    poller.refresh();
  }
}
function payload() {
  const f=$("edit-form").elements;
  return {id:editing,name:f.name.value,url:f.url.value,words:lines(f.words.value),
    exclude:lines(f.exclude.value),pattern:f.pattern.value,
    enabled:f.enabled.checked,minutes:Number(f.minutes.value)};
}
function edit(row) {
  editing=row?.id||null; $("edit-form").reset(); $("edit-status").textContent="";
  const f=$("edit-form").elements;
  for(const key of ["name","url","minutes"]) if(row)f[key].value=row[key];
  f.words.value=row?row.words.join("\n"):""; f.enabled.checked=!!row?.enabled;
  f.exclude.value = row?.exclude.join("\n") || "";
  f.pattern.value = row?.pattern || "";
  $("editor-title").textContent=row?"编辑订阅":"新增订阅"; original=JSON.stringify(payload()); $("editor").showModal();
}
function ask(dialog) {
  dialog.returnValue = "cancel";
  return new Promise(resolve=>{dialog.addEventListener("close",()=>resolve(dialog.returnValue==="confirm"),{once:true});dialog.showModal();});
}
async function closeEdit() {
  if(busy)return;
  if(JSON.stringify(payload())===original||await ask($("discard")))$("editor").close();
}
async function load() {
  if (busy) return;
  const version = revision;
  const snapshot = await api("status", undefined, () => version === revision);
  if (version !== revision) return;
  state=snapshot; $("status").textContent=state.error||(state.busy?"正在同步…":"");
  $("email").checked=state.email; $("email").disabled=state.busy||busy; $("add").disabled=state.busy||busy;
  $("import").disabled = state.busy || busy;
  $("feeds").replaceChildren();
  for(const row of state.feeds) {
    const el=node("article",undefined,"feed-row"), info=node("div"),actions=node("div",undefined,"actions");
    info.append(node("h3",row.name),node("p",row.url),node("p",(row.words.length?row.words.join(" · "):"全部标题")+" · "+(row.enabled?"自动同步":"手动同步")),
      node("p",row.error||("最近检查："+stamp(row.checked))));
    actions.append(button("同步","refresh-cw",b=>run(b,()=>api("sync",{id:row.id}))),
      button("编辑","pencil",()=>edit(row)),button("删除","trash-2",async b=>{
        if(await ask($("remove-dialog")))run(b,()=>api("remove",{id:row.id}));
      }));
    el.append(info,actions); $("feeds").append(el);
  }
  if(!state.feeds.length)$("feeds").append(node("p","暂无订阅"));
  $("entries").replaceChildren();
  for(const row of state.entries) {
    const el=node("article",undefined,"feed-entry"); el.append(node("small",row.name+" · "+stamp(row.at)));
    if(row.link) { const a=node("a",row.title); a.href=row.link; a.target="_blank";a.rel="noopener noreferrer";el.append(a); }
    else el.append(node("p",row.title)); $("entries").append(el);
  }
  if(!state.entries.length)$("entries").append(node("p","暂无匹配的新条目"));
  $("digests").replaceChildren();
  for(const row of state.digests) {
    const el=node("details",undefined,"feed-digest");el.append(node("summary",row.day+" · "+row.mail),node("pre",row.body));$("digests").append(el);
  }
  if(!state.digests.length)$("digests").append(node("p","暂无每日摘要"));
  window.lucide?.createIcons();
}
$("add").onclick=()=>edit();
const importForm = $("import-form");
const importFormat = importForm.elements.format;
window.TaskDockRequest.setDirtyCheck(() => busy ||
  ($("editor").open && JSON.stringify(payload()) !== original) ||
  ($("import-dialog").open && Boolean(importForm.elements.opml.files.length || importForm.elements.urls.value)));
function importMode() {
  const opml = importFormat.value === "opml";
  $("opml-input").hidden = !opml;
  $("urls-input").hidden = opml;
  importForm.elements.opml.required = opml;
  importForm.elements.urls.required = !opml;
}
importFormat.onchange = importMode;
$("import").onclick = () => {
  importForm.reset();
  $("import-status").textContent = "";
  importMode();
  $("import-dialog").showModal();
};
$("cancel-import").onclick = () => { if (!busy) $("import-dialog").close(); };
$("import-dialog").oncancel = event => { if (busy) event.preventDefault(); };
importForm.onsubmit = event => {
  event.preventDefault();
  const format = importFormat.value;
  const file = importForm.elements.opml.files[0];
  if (format === "opml" && (!file || file.size > 65536)) {
    $("import-status").textContent = "请选择不超过 64 KB 的 OPML 文件";
    return;
  }
  run(event.submitter || importForm.querySelector('[type="submit"]'), async () => {
    try {
      const text = format === "opml" ? await file.text() : importForm.elements.urls.value;
      const result = await api("import", {format, text});
      $("import-dialog").close();
      return result;
    } catch (error) {
      $("import-status").textContent = error.message;
      throw error;
    }
  });
};
const exportDialog = $("export-dialog");
const exportForm = $("export-form");
const download = exportForm.querySelector('[type="submit"]');
addEventListener("pagehide", () => { exportVersion++; download.disabled = false; });
$("export").onclick = () => {
  exportVersion++;
  download.disabled = false;
  exportDialog.showModal();
};
$("cancel-export").onclick = () => $("export-dialog").close();
exportForm.elements.format.onchange = () => { exportVersion++; download.disabled = false; };
exportForm.onsubmit = async event => {
  event.preventDefault();
  if (download.disabled) return;
  const format = exportForm.elements.format.value;
  const version = ++exportVersion;
  const isCurrent = () => exportDialog.open && version === exportVersion;
  download.disabled = true;
  try {
    const blob = await window.TaskDockRequest.request("api/export/" + format, {
      headers: {"X-Local-Token": token}, cache: "no-store",
      retries: 2, isCurrent, blobTypes: format === "opml" ? ["text/x-opml"] : ["text/plain"],
    });
    if (!isCurrent()) return;
    const text = await blob.text();
    if (!isCurrent()) return;
    const valid = format === "opml"
      ? new DOMParser().parseFromString(text, "application/xml").documentElement.localName === "opml"
      : lines(text).length && lines(text).every(line => /^https?:\/\/\S+$/i.test(line));
    if (!valid) throw new Error("导出文件内容无效");
    const url = URL.createObjectURL(blob);
    const link = node("a");
    link.href = url;
    link.download = format === "opml" ? "taskdock-feeds.opml" : "taskdock-feeds.txt";
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    exportDialog.close();
    toast("已导出订阅");
  } catch (error) {
    if (isCurrent()) {
      exportDialog.close();
      toast(error.message, true);
    }
  } finally {
    if (version === exportVersion) download.disabled = false;
  }
};
$("cancel").onclick=closeEdit;
$("editor").addEventListener("cancel",event=>{event.preventDefault();closeEdit();});
$("email").onchange=event=>run(event.currentTarget,()=>api("email",{enabled:event.currentTarget.checked}));
$("edit-form").onsubmit=event=>{
  event.preventDefault();const data=payload();if(data.id===null)delete data.id;
  run(event.submitter || event.currentTarget.querySelector('[type="submit"]'),async()=>{const result=await api("save",data);$("editor").close();return result;});
};
const poller = window.TaskDockRequest.poll(load, 5000, {
  immediate: true, onError: error => { $("status").textContent = error.message; },
});
