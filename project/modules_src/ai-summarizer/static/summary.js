const form = document.querySelector("#summary-form");
const source = document.querySelector("#source");
const optIn = document.querySelector("#opt-in");
const model = document.querySelector("#model");
const modelField = document.querySelector("#model-field");
const submit = document.querySelector("#submit");
const status = document.querySelector("#status");
const result = document.querySelector("#result");
const output = document.querySelector("#output");
let pending;
window.TaskDockRequest.setDirtyCheck(() => Boolean(source.value || pending));

function syncMode() {
  modelField.hidden = !optIn.checked;
  model.required = optIn.checked;
  model.disabled = !optIn.checked;
  submit.textContent = optIn.checked ? "生成 AI 摘要" : "生成摘录";
}

function clearResult() {
  result.hidden = true;
  output.textContent = "";
  status.textContent = "";
}

optIn.addEventListener("change", syncMode);
form.addEventListener("reset", () => {
  pending?.abort();
  pending = undefined;
  submit.disabled = false;
  clearResult();
  queueMicrotask(syncMode);
});
window.addEventListener("pageshow", () => form.reset());

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (pending) return;
  clearResult();
  const useOllama = !optIn.disabled && optIn.checked;
  const body = {text: source.value, use_ollama: useOllama};
  if (useOllama) body.model = model.value.trim();
  optIn.checked = false;
  syncMode();
  submit.disabled = true;
  status.textContent = "正在生成…";
  const controller = new AbortController();
  pending = controller;
  try {
    const data = await window.TaskDockRequest.request(new URL("api/summarize", document.baseURI), {
      method: "POST",
      cache: "no-store",
      signal: controller.signal,
      headers: {
        "Content-Type": "application/json",
        "X-Local-Token": document.querySelector('meta[name="local-token"]').content
      },
      body: JSON.stringify(body)
    });
    if (pending !== controller) return;
    status.textContent = data.method === "ollama" ? "Ollama 摘要"
      : data.reason ? "Ollama 未返回可用摘要，已显示原文摘录。" : "原文摘录";
    output.textContent = data.summary;
    result.hidden = false;
  } catch (error) {
    if (pending === controller && error.name !== "AbortError")
      status.textContent = error.data?.error || error.message || "请求失败。";
  } finally {
    if (pending === controller) {
      pending = undefined;
      submit.disabled = false;
    }
  }
});
