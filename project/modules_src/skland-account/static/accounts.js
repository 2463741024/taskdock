"use strict";
(() => {
  const $ = id => document.getElementById(id), el = window.TaskDockUI.element;
  const token = document.querySelector('meta[name="local-token"]').content;
  let busy = false, current, revision = 0, active = true;
  let importDirty = false, noteDirty = false;
  $("import").oninput = () => { importDirty = true; };
  $("note-form").oninput = () => { noteDirty = true; };
  window.TaskDockRequest.setDirtyCheck(() => busy || importDirty || ($("note-dialog").open && noteDirty));
  function toast(message) {
    const node = el("div", message, "toast"); $("notifications").append(node);
    while ($("notifications").children.length > 3) $("notifications").firstChild.remove();
    setTimeout(() => node.remove(), 8000);
  }
  function api(path, body, options) {
    return window.TaskDockRequest.request("api/" + path, { ...options, method: body ? "POST" : "GET",
      headers: { "X-Local-Token": token, "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined, cache: "no-store" });
  }
  async function act(path, body) {
    if (busy) return false;
    revision++;
    const form = path === "note" ? $("note-form") : path === "import" ? $("import") : null;
    if (form) form.inert = true;
    busy = true; document.querySelectorAll("button").forEach(button => { button.disabled = true; });
    $("result").textContent = "正在处理…";
    try {
      const value = await api(path, body);
      $("result").textContent = value.message;
      toast(value.message);
      return true;
    } catch (error) { $("result").textContent = error.message; toast(error.message); return false; }
    finally {
      if (form) form.inert = false;
      busy = false; document.querySelectorAll("button").forEach(button => { button.disabled = false; });
      if (active) void load();
    }
  }
  async function load() {
    const version = ++revision;
    const isCurrent = () => active && version === revision;
    let accounts;
    try { ({ accounts } = await api("accounts", undefined, { retries: 2, isCurrent })); }
    catch (error) {
      if (isCurrent()) toast("账号列表读取失败：" + error.message);
      return;
    }
    if (!isCurrent()) return;
    $("accounts").replaceChildren(...accounts.map(account => {
      const row = el("article"), heading = el("h3", account.note || account.name);
      row.append(heading, el("p", account.valid ? "认证有效" : "认证失效，请重新导入 Token"));
      for (const role of account.roles) row.append(el("p",
        (role.game === "arknights" ? "明日方舟" : "明日方舟：终末地") + " · " + (role.name || "角色") + " · 尾号 " + role.uid.slice(-4)));
      const buttons = el("div", undefined, "actions");
      for (const [action, text, icon] of [["note", "备注", "pencil"], ["refresh", "刷新角色", "refresh-cw"], ["remove", "移除", "trash-2"]]) {
        const button = el("button"), symbol = el("i");
        symbol.dataset.lucide = icon; button.append(symbol, document.createTextNode(text));
        button.type = "button"; button.disabled = busy;
        button.onclick = async () => {
          if (busy) return;
          current = account;
          if (action === "note") {
            noteDirty = false;
            $("note-form").elements.note.value = account.note;
            $("note-dialog").showModal();
          } else if (action === "remove") {
            $("remove-dialog").returnValue = "cancel"; $("remove-dialog").showModal();
          } else await act(action, { id: account.id });
        };
        buttons.append(button);
      }
      row.append(buttons); return row;
    }));
    if (!accounts.length) $("accounts").append(el("p", "暂无保存账号", "empty"));
    window.lucide?.createIcons();
  }
  $("import").onsubmit = async event => {
    event.preventDefault();
    const form = event.currentTarget;
    const value = { token: form.elements.token.value, note: form.elements.note.value };
    form.elements.token.value = "";
    if (await act("import", value)) { form.reset(); importDirty = false; }
  };
  $("note-form").onsubmit = async event => {
    event.preventDefault();
    if (await act("note", { id: current.id, note: event.currentTarget.elements.note.value })) $("note-dialog").close();
  };
  $("cancel-note").onclick = () => $("note-dialog").close();
  $("remove-dialog").onclose = async () => {
    if ($("remove-dialog").returnValue === "confirm") await act("remove", { id: current.id });
  };
  addEventListener("pagehide", () => { active = false; revision++; });
  addEventListener("pageshow", event => {
    active = true;
    if (event.persisted && !busy) void load();
  });
  void load();
})();
