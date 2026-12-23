"use strict";
(() => {
  if (window.TaskDockUI) return;
  const root = document.documentElement;
  root.classList.add("taskdock-plugin");
  if (parent !== window) root.classList.add("embedded");
  const setTheme = (theme) => {
    if (["light", "dark"].includes(theme)) root.dataset.theme = theme;
  };
  addEventListener("message", (event) => {
    if (event.source === parent && event.origin === location.origin && event.data?.type === "taskdock-view")
      setTheme(event.data.theme);
  });
  for (const layout of document.querySelectorAll("main[data-plugin-views]")) {
    const buttons = layout.querySelectorAll(".plugin-view-switch button[data-plugin-view]");
    const panels = layout.querySelectorAll(":scope > [data-plugin-panel]");
    for (const button of buttons) {
      button.addEventListener("click", () => {
        for (const item of buttons) item.setAttribute("aria-pressed", String(item === button));
        for (const panel of panels) panel.hidden = panel.dataset.pluginPanel !== button.dataset.pluginView;
      });
    }
  }
  // Plugins can reuse the framework's safe text-only DOM helpers without a UI dependency.
  window.TaskDockUI = Object.freeze({
    version: 1,
    setTheme,
    element(tag, text, className) {
      const el = document.createElement(tag);
      if (text !== undefined) el.textContent = String(text);
      if (className) el.className = className;
      return el;
    },
  });
})();
