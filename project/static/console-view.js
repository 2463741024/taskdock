export const byId = (id) => document.getElementById(id);

export function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

export function icons() {
  window.lucide?.createIcons();
}

export function icon(name) {
  const element = node("i");
  element.dataset.lucide = name;
  element.setAttribute("aria-hidden", "true");
  return element;
}
