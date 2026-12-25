"use strict";

function renderIcons() {
  if (window.lucide) window.lucide.createIcons();
}

const passwordButtons = [...document.querySelectorAll("[data-password]")];
passwordButtons.forEach(button => {
  const input = document.getElementById(button.dataset.password);
  button.hidden = false;
  button.addEventListener("click", () => {
    const visible = input.type === "password";
    input.type = visible ? "text" : "password";
    const label = (visible ? "隐藏" : "显示") +
      (button.dataset.passwordLabel || (input.name === "confirm" ? "确认密码" : "管理密码"));
    button.setAttribute("aria-label", label);
    button.setAttribute("title", label);
    button.setAttribute("aria-pressed", String(visible));
    const icon = document.createElement("i");
    icon.dataset.lucide = visible ? "eye-off" : "eye";
    icon.setAttribute("aria-hidden", "true");
    button.replaceChildren(icon);
    renderIcons();
  });
});

function hidePasswords() {
  for (const button of passwordButtons) {
    if (button.getAttribute("aria-pressed") === "true") button.click();
  }
}

document.addEventListener("submit", hidePasswords, {capture: true});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) hidePasswords();
});
window.addEventListener("pagehide", hidePasswords);

const form = document.getElementById("access-form");
if (form) {
  const submit = form.querySelector('[type="submit"]');
  const label = submit.querySelector("span");
  const status = document.getElementById("access-status");
  const original = label.textContent;
  form.addEventListener("submit", () => {
    submit.disabled = true;
    form.setAttribute("aria-busy", "true");
    label.textContent = original === "登录" ? "正在登录…" : "正在保存…";
    status.textContent = original === "登录" ? "正在验证管理密码" : "正在保存管理密码";
  });
  window.addEventListener("pageshow", () => {
    submit.disabled = false;
    form.removeAttribute("aria-busy");
    label.textContent = original;
    status.textContent = "";
  });
}
if (document.querySelector(".access-page [data-lucide]")) renderIcons();
