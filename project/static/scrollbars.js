"use strict";
(() => {
  const root = document.documentElement;
  const areas = "#page-content, #sidebar, #installation-logs, dialog, #announcement-body";
  document.querySelectorAll(areas).forEach(area => area.classList.add("taskdock-scrollbar"));
  root.classList.add("taskdock-scrollbar");

  const timers = new WeakMap();
  function reveal(area) {
    area.classList.add("scroll-active");
    clearTimeout(timers.get(area));
    timers.set(area, setTimeout(() => {
      area.classList.remove("scroll-active");
      timers.delete(area);
    }, 1500));
  }

  document.addEventListener("scroll", (event) => {
    const area = event.target === document ? root : event.target;
    if (area.classList?.contains("taskdock-scrollbar")) reveal(area);
  }, { capture: true, passive: true });

  document.addEventListener("pointermove", (event) => {
    if (event.pointerType !== "mouse") return;
    const area = event.target.closest(".taskdock-scrollbar");
    if (!area || area.scrollHeight <= area.clientHeight) return;
    if (area !== root && !["auto", "scroll"].includes(getComputedStyle(area).overflowY)) return;
    const right = area === root ? innerWidth : area.getBoundingClientRect().right;
    if (event.clientX >= right - 20 && event.clientX <= right) reveal(area);
  }, { passive: true });
})();
