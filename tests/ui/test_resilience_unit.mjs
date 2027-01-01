import test from "node:test";
import assert from "node:assert/strict";
import { copyFile, mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { registerHooks } from "node:module";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import {
  BACKOFF_STEPS_MS,
  backoffDelay,
  createPartitionController,
  createRequestSignal,
  request,
} from "../../project/static/resilience.js";
import { availableRoutes, compareModules, moduleRank, normalizeNavRank, pluginIcon } from "../../project/static/console/metadata.js";
import { createDashboard } from "../../project/static/console/dashboard.js";
import { createInstallations } from "../../project/static/console/installations.js";
import { createNavigation } from "../../project/static/console/navigation.js";
import { createPlugins } from "../../project/static/console/plugins.js";
import { createSettings } from "../../project/static/console/settings.js";

// Give classic scripts ESM URL semantics so each query runs in a fresh module.
async function esmFixture(t, names) {
  const tmp = new URL("../../.tmp/", import.meta.url);
  await mkdir(tmp, { recursive: true });
  const dir = await mkdtemp(new URL("resilience-", tmp));
  t.after(() => rm(dir, { recursive: true, force: true }));
  await writeFile(join(dir, "package.json"), '{"type":"module"}');
  for (const name of names) {
    await copyFile(new URL(`../../project/static/${name}`, import.meta.url), join(dir, name));
  }
  return name => pathToFileURL(join(dir, name));
}

test("access icons initialize only on access pages with lucide placeholders", async t => {
  const file = await esmFixture(t, ["access.js"]);
  t.after(() => { delete globalThis.document; delete globalThis.window; });
  for (const hasAccessIcon of [false, true]) {
    let calls = 0;
    globalThis.document = {
      querySelector: selector => hasAccessIcon && selector === ".access-page [data-lucide]" ? {} : null,
      querySelectorAll: () => [],
      getElementById: () => null,
      addEventListener() {},
    };
    globalThis.window = { addEventListener() {}, lucide: { createIcons() { calls++; } } };
    await import(`${file("access.js")}?icons=${hasAccessIcon}`);
    assert.equal(calls, hasAccessIcon ? 1 : 0);
  }
});

test("console entry imports without a browser and forwards its query through nested modules", async t => {
  const imports = [];
  const hook = registerHooks({
    resolve(specifier, context, nextResolve) {
      if (context.parentURL?.includes("/project/static/")) imports.push(specifier);
      return nextResolve(specifier, context);
    },
  });
  t.after(() => hook.deregister());
  await import("../../project/static/app.js?v=fixture");
  const expected = ["console-view", "console/dashboard", "console/installations", "console/navigation",
    "console/plugins", "console/settings", "metadata", "metadata"].map(name => `./${name}.js?v=fixture`);
  assert.deepEqual(imports.sort(), expected.sort());
});

test("versioned resilience initializes the matching request module before exporting", async t => {
  const file = await esmFixture(t, ["resilience.js", "request.js"]);
  const original = globalThis.TaskDockRequest;
  try {
    delete globalThis.TaskDockRequest;
    const versioned = await import(`${file("resilience.js")}?v=fixture`);
    const loaded = globalThis.TaskDockRequest;
    assert.equal(versioned.request, loaded.request);
    await import(`${file("request.js")}?v=fixture`);
    assert.equal(globalThis.TaskDockRequest, loaded);
  } finally {
    globalThis.TaskDockRequest = original;
  }
});

test("request bounds fetch and body; writes and DELETE are never replayed", async () => {
  for (const method of ["POST", "DELETE", "GET"]) {
    for (const hangBody of [false, true]) {
      let calls = 0;
      const pending = new Promise(() => {});
      const fetchFn = (_, init) => {
        calls++;
        assert.equal(init.redirect, "manual");
        return hangBody ? { status: 200, ok: true, text: () => pending } : pending;
      };
      const read = method === "GET";
      await assert.rejects(request("/mock", {
        method, timeoutMs: 10, retries: read ? 0 : 2, fetchFn,
      }), {
        timedOut: true, statusUnknown: !read,
        message: read ? "请求超时" : "请求超时，结果未知，请刷新核对",
      });
      assert.equal(calls, 1);
    }
  }
});

test("request separates caller cancellation, stale responses and transport errors", async () => {
  const controller = new AbortController();
  const task = request("/mock", {
    signal: controller.signal, fetchFn: () => new Promise(() => {}),
  });
  controller.abort();
  await assert.rejects(task, { name: "AbortError", aborted: true });
  let current = true;
  await assert.rejects(request("/mock", {
    isCurrent: () => current,
    fetchFn() { current = false; return Response.json({}); },
  }), { stale: true });
  await assert.rejects(request("/mock", {
    method: "POST", fetchFn() { throw new TypeError("offline"); },
  }), { statusUnknown: true });
});

test("invalid successes fail closed, HTTP errors retain status and structured details", async () => {
  for (const text of ["<html>login</html>", "{broken", "", "null", "false", '"oops"', "[]", "{}"]) {
    await assert.rejects(request("/mock", { fetchFn: () => new Response(text) }), { invalid: true });
    await assert.rejects(request("/mock", { method: "POST", fetchFn: () => new Response(text) }),
      { invalid: true, statusUnknown: true });
  }
  assert.deepEqual(await request("/mock", { allowEmpty: true, fetchFn: () => Response.json({}) }), {});
  await assert.rejects(request("/mock", { method: "POST", fetchFn: () => Response.json({ unknown: true }),
    validate: data => typeof data.message === "string" }), { invalid: true, statusUnknown: true });
  await assert.rejects(request("/mock", {
    fetchFn: () => new Response("<html>WAF</html>", { status: 403 }),
  }), { status: 403, message: "请求失败 (403)", expired: false });
  const state = { error: "业务失败", reason: "原因", message: "详情", revision: 2 };
  assert.deepEqual(await request("/mock", { fetchFn: () => Response.json(state) }), state);
  await assert.rejects(request("/mock", {
    fetchFn: () => Response.json(state, { status: 409 }),
  }), { status: 409, message: state.error, data: state });
});

test("only exact session status/code pairs notify; unavailable plugin is not login", async () => {
  const seen = [];
  for (const [status, code] of [[401, "login_required"], [403, "plugin_session_expired"],
    [403, "login_required"], [401, "plugin_session_expired"], [403, "model_denied"],
    [503, "plugin_unavailable"]]) {
    await assert.rejects(request("/mock", {
      onSession: reason => seen.push(reason), fetchFn: () => Response.json({ code }, { status }),
    }), { status, code });
  }
  assert.deepEqual(seen, ["login_required", "plugin_session_expired"]);
});

test("redirects cannot replay submissions; only an explicit cache handles 304", async () => {
  for (const response of [{ type: "opaqueredirect" }, { redirected: true }, { status: 307 }, { status: 308 }]) {
    let calls = 0;
    await assert.rejects(request("/mock", {
      method: "POST", redirect: "follow", retries: 2,
      fetchFn(_, init) { calls++; assert.equal(init.redirect, "manual"); return response; },
    }), { redirected: true, statusUnknown: true });
    assert.equal(calls, 1);
  }
  const cached = { installed: [] };
  const fetchFn = () => new Response(null, { status: 304 });
  assert.equal(await request("/mock", { fetchFn, onNotModified: () => cached }), cached);
  await assert.rejects(request("/mock", { fetchFn }), { status: 304 });
  let etag;
  await request("/mock", {
    fetchFn: () => Response.json(cached, { headers: { ETag: '"v1"' } }),
    onETag: value => { etag = value; },
  });
  assert.equal(etag, '"v1"');
});

test("export accepts only expected file types and bounds blob consumption", async () => {
  const options = { blobTypes: ["text/csv"], method: "POST", timeoutMs: 30 };
  const headers = { "Content-Type": "text/csv; charset=utf-8" };
  const file = await request("/mock", { ...options, fetchFn: () => new Response("id", { headers }) });
  assert.equal(await file.text(), "id");
  await assert.rejects(request("/mock", {
    ...options, fetchFn: () => new Response("login", { headers: { "Content-Type": "text/html" } }),
  }), { invalid: true });
  await assert.rejects(request("/mock", {
    ...options, fetchFn: () => ({ ok: true, headers: new Headers(headers), blob: () => new Promise(() => {}) }),
  }), { timedOut: true, statusUnknown: true });
});

test("plugin poll is single-flight, pauses when hidden and resumes with normal cadence", async t => {
  const clock = createFakeClock();
  t.mock.method(globalThis, "setTimeout", clock.setTimeoutFn);
  t.mock.method(globalThis, "clearTimeout", clock.clearTimeoutFn);
  globalThis.document = new EventTarget();
  globalThis.window = new EventTarget();
  t.after(() => { delete globalThis.document; delete globalThis.window; });
  let calls = 0, release;
  const job = globalThis.TaskDockRequest.poll(async () => {
    calls++;
    if (calls === 1) await new Promise(resolve => { release = resolve; });
    if (calls <= 3) throw new Error("offline");
  }, 2500);
  await clock.advanceBy(60000);
  assert.equal(calls, 1);
  release();
  await clock.advanceBy(0);
  await Promise.resolve();
  for (const ms of [10000, 20000, 40000, 2500]) {
    assert.equal(clock.pendingTimers()[0].delay, ms);
    await clock.advanceBy(ms);
  }
  document.hidden = true;
  document.dispatchEvent(new Event("visibilitychange"));
  window.dispatchEvent(new Event("online"));
  assert.equal(clock.pendingTimers().length, 0);
  document.hidden = false;
  document.dispatchEvent(new Event("visibilitychange"));
  window.dispatchEvent(new Event("online"));
  assert.equal(calls, 6);
  job.stop();
  await clock.advanceBy(60000);
  assert.equal(calls, 6);
});

function createFakeClock() {
  let currentTime = 1000;
  let nextId = 1;
  const timers = new Map();

  const setTimeoutFn = (fn, delay) => {
    const id = nextId++;
    timers.set(id, { id, fn, at: currentTime + delay, delay });
    return id;
  };
  const clearTimeoutFn = (id) => {
    timers.delete(id);
  };
  const nextTimer = () => {
    let earliest = null;
    for (const timer of timers.values()) {
      if (!earliest || timer.at < earliest.at || (timer.at === earliest.at && timer.id < earliest.id)) {
        earliest = timer;
      }
    }
    return earliest;
  };
  const advanceBy = async (ms) => {
    const target = currentTime + ms;
    while (true) {
      const next = nextTimer();
      if (!next || next.at > target) break;
      currentTime = next.at;
      timers.delete(next.id);
      next.fn();
      await Promise.resolve();
      await Promise.resolve();
    }
    currentTime = target;
  };

  return {
    now: () => currentTime,
    setTimeoutFn,
    clearTimeoutFn,
    advanceBy,
    pendingTimers: () => [...timers.values()],
  };
}

test("route changes pause polling, skip global refresh/resume and immediately restart only active work", async () => {
  const clock = createFakeClock();
  let active = false, hidden = false;
  const controller = createPartitionController({ ...clock, isHidden: () => hidden });
  const calls = [];
  for (const id of ["timeline", "once"]) {
    controller.registerPartition({
      id, loadOnce: id === "once", isActive: () => active,
      run: ({ reason }) => calls.push([id, reason]),
    });
  }
  await controller.refreshAll({ force: true });
  await controller.handleResume();
  assert.deepEqual(calls, []);
  active = true;
  await controller.syncActive();
  await controller.syncActive();
  assert.deepEqual(calls, [["timeline", "route"], ["once", "route"]]);
  assert.equal(clock.pendingTimers().length, 1);
  active = false;
  await controller.syncActive();
  assert.equal(clock.pendingTimers().length, 0);
  await controller.handleResume("online");
  await clock.advanceBy(30000);
  assert.equal(calls.length, 2);
  await controller.retryPartition("timeline");
  assert.deepEqual(calls.at(-1), ["timeline", "retry"]);
  assert.equal(clock.pendingTimers().length, 0);
  active = hidden = true;
  await controller.syncActive();
  assert.equal(calls.length, 3);
  hidden = false;
  await controller.syncActive("return");
  await clock.advanceBy(5000);
  assert.deepEqual(calls.slice(3), [["timeline", "return"], ["timeline", "poll"]]);
  controller.dispose();
});

test("route sync neither duplicates in-flight requests nor rearms inactive partitions on settlement", async () => {
  const clock = createFakeClock();
  const controller = createPartitionController(clock);
  let active = true, release;
  controller.registerPartition({
    id: "health", isActive: () => active,
    run: () => new Promise(resolve => { release = resolve; }),
  });
  const pending = controller.syncActive();
  active = false;
  await controller.syncActive();
  active = true;
  await controller.syncActive();
  assert.equal(controller.getState("health").requestSeq, 1);
  active = false;
  release();
  await pending;
  assert.equal(clock.pendingTimers().length, 0);
  controller.dispose();
});

test("backoffDelay follows 5s -> 10s -> 20s -> 40s -> 60s cap", () => {
  assert.deepEqual(BACKOFF_STEPS_MS, [5000, 10000, 20000, 40000, 60000]);
  assert.equal(backoffDelay(0), 5000);
  assert.equal(backoffDelay(0, 2000), 2000);
  assert.equal(backoffDelay(1), 10000);
  assert.ok(backoffDelay(1, 15000) >= 15000);
  assert.equal(backoffDelay(2), 20000);
  assert.equal(backoffDelay(3), 40000);
  assert.equal(backoffDelay(4), 60000);
  assert.equal(backoffDelay(10), 60000);
});

test("createRequestSignal aborts on timeout and cleans up timer", async () => {
  const clock = createFakeClock();
  const req = createRequestSignal(8000, undefined, {
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
  });
  assert.equal(req.signal.aborted, false);
  assert.equal(clock.pendingTimers().length, 1);

  await clock.advanceBy(8000);
  assert.equal(req.signal.aborted, true);
  assert.equal(req.isTimedOut(), true);
  assert.equal(req.isCallerAborted(), false);
  req.cleanup();
  assert.equal(clock.pendingTimers().length, 0);

  const req2 = createRequestSignal(8000, undefined, {
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
  });
  req2.cleanup();
  assert.equal(clock.pendingTimers().length, 0);
  await clock.advanceBy(10000);
  assert.equal(req2.signal.aborted, false);
  assert.equal(req2.isTimedOut(), false);
});

test("createRequestSignal propagates external caller abort without later timeout overwrite", async () => {
  const clock = createFakeClock();
  const external = new AbortController();
  const req = createRequestSignal(8000, external.signal, {
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
  });
  external.abort(new Error("superseded"));
  assert.equal(req.signal.aborted, true);
  assert.equal(req.isCallerAborted(), true);
  assert.equal(req.isTimedOut(), false);
  assert.equal(clock.pendingTimers().length, 0);
  await clock.advanceBy(10000);
  assert.equal(req.isTimedOut(), false);
  req.cleanup();
  assert.equal(clock.pendingTimers().length, 0);
});

test("partition controller backs off 5->10->20->40->60s and resets on success or resume", async () => {
  const clock = createFakeClock();
  let hidden = false;
  let shouldFail = true;
  const delays = [];
  let successes = 0;

  const controller = createPartitionController({
    isHidden: () => hidden,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
    now: clock.now,
  });

  controller.registerPartition({
    id: "core",
    critical: true,
    baseIntervalMs: 5000,
    async run() {
      if (shouldFail) throw new Error("network down");
      return { ok: true };
    },
    onSuccess() {
      successes += 1;
    },
    onError(_, meta) {
      delays.push(meta.nextDelayMs);
    },
  });

  await controller.runPartition("core", { reason: "init" });
  for (const wait of [10000, 20000, 40000, 60000, 60000]) {
    await clock.advanceBy(wait);
  }
  assert.deepEqual(delays, [10000, 20000, 40000, 60000, 60000, 60000]);

  shouldFail = false;
  await controller.handleResume("visibility");
  assert.equal(successes, 1);
  assert.equal(controller.getState("core").consecutiveFailures, 0);
  assert.equal(controller.getState("core").nextDelayMs, 5000);
  assert.equal(clock.pendingTimers()[0].delay, 5000);

  hidden = true;
  controller.handleHidden();
  assert.equal(clock.pendingTimers().length, 0);
  controller.dispose();
});

test("partition controller enforces single-flight and drops stale out-of-order responses", async () => {
  const clock = createFakeClock();
  const controller = createPartitionController({
    isHidden: () => false,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
    now: clock.now,
  });

  const resolvers = [];
  const applied = [];

  controller.registerPartition({
    id: "core",
    critical: true,
    run() {
      return new Promise((resolve) => {
        resolvers.push(resolve);
      });
    },
    onSuccess(value) {
      applied.push(value);
    },
  });

  const first = controller.runPartition("core", { reason: "poll" });
  // Non-forced call joins the in-flight promise without starting a second request.
  const duplicate = controller.runPartition("core", { reason: "poll" });
  assert.equal(resolvers.length, 1);

  // Forced call supersedes seq 1 with seq 2.
  const second = controller.runPartition("core", { force: true, reason: "manual" });
  assert.equal(resolvers.length, 2);

  // Newer request resolves first.
  resolvers[1]("fresh-v2");
  await second;
  assert.deepEqual(applied, ["fresh-v2"]);

  // Stale request resolves later and must be dropped.
  resolvers[0]("stale-v1");
  const [firstResult, duplicateResult] = await Promise.all([first, duplicate]);
  assert.equal(firstResult.status, "stale");
  assert.equal(duplicateResult.status, "stale");
  assert.deepEqual(applied, ["fresh-v2"]);
  controller.dispose();
});

test("secondary partitions isolate errors, respect loadOnce, and support D-1 extension", async () => {
  const clock = createFakeClock();
  const controller = createPartitionController({
    isHidden: () => false,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
    now: clock.now,
  });

  let aboutCalls = 0;
  let timelineCalls = 0;
  let healthCalls = 0;

  controller.registerPartition({
    id: "core",
    critical: true,
    async run() {
      return "core-ok";
    },
  });

  controller.registerPartition({
    id: "timeline",
    critical: false,
    async run() {
      timelineCalls += 1;
      throw new Error("timeline 500");
    },
  });

  controller.registerPartition({
    id: "about",
    critical: false,
    loadOnce: true,
    async run() {
      aboutCalls += 1;
      return "about-ok";
    },
  });

  // Simulate D-1 registering a new readonly health partition dynamically.
  controller.registerPartition({
    id: "d1-health",
    critical: false,
    baseIntervalMs: 5000,
    async run() {
      healthCalls += 1;
      return { healthy: true };
    },
  });

  const summary = await controller.refreshAll({ force: true, includeLoadOnce: true });
  assert.equal(summary.ok, true);
  assert.equal(summary.criticalError, null);
  assert.equal(aboutCalls, 1);
  assert.equal(timelineCalls, 1);
  assert.equal(healthCalls, 1);

  // Advance 15s: timeline retries (10s backoff), d1-health polls every 5s, about stays at 1.
  await clock.advanceBy(15000);
  assert.equal(aboutCalls, 1);
  assert.equal(timelineCalls, 2);
  assert.equal(healthCalls, 4);

  // Explicit manual refresh with includeLoadOnce: true refreshes about.
  await controller.refreshAll({ force: true, includeLoadOnce: true });
  assert.equal(aboutCalls, 2);
  controller.dispose();
});

test("onSuccess failure still triggers backoff without updating lastSuccessAt", async () => {
  const clock = createFakeClock();
  const delays = [];
  const controller = createPartitionController({
    isHidden: () => false,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
    now: clock.now,
  });

  controller.registerPartition({
    id: "about",
    critical: false,
    loadOnce: true,
    async run() {
      return { broken: true };
    },
    onSuccess() {
      throw new Error("render failed");
    },
    onError(_, meta) {
      delays.push(meta.nextDelayMs);
    },
  });

  await controller.runPartition("about", { reason: "init" });
  await clock.advanceBy(10000);
  await clock.advanceBy(20000);
  assert.deepEqual(delays, [10000, 20000, 40000]);
  assert.equal(controller.getState("about").lastSuccessAt, null);
  assert.equal(controller.getState("about").loadedOnce, false);
  controller.dispose();
});

test("synchronous run() throw and throwing onError are isolated and do not leak inFlight", async () => {
  const clock = createFakeClock();
  const controller = createPartitionController({
    isHidden: () => false,
    setTimeoutFn: clock.setTimeoutFn,
    clearTimeoutFn: clock.clearTimeoutFn,
    now: clock.now,
  });

  let attempts = 0;
  controller.registerPartition({
    id: "core",
    critical: true,
    async run() {
      return "ok";
    },
  });
  controller.registerPartition({
    id: "d1-broken",
    critical: false,
    run() {
      attempts += 1;
      throw new Error("sync failure");
    },
    onError() {
      throw new Error("handler failed");
    },
    async onStateChange() {
      throw new Error("async listener failed");
    },
  });

  const summary = await controller.refreshAll({ force: true });
  assert.equal(summary.ok, true);
  assert.equal(controller.getState("d1-broken").inFlight, false);
  assert.equal(controller.getState("d1-broken").consecutiveFailures, 1);
  await clock.advanceBy(10000);
  assert.equal(attempts, 2);

  // Force-supersede an in-flight request with a synchronous-throwing run() must not leak inFlight.
  let hold;
  let forceFail = false;
  controller.registerPartition({
    id: "d1-supersede",
    critical: false,
    run() {
      if (forceFail) throw new Error("sync supersede fail");
      return new Promise((r) => {
        hold = r;
      });
    },
  });
  const pending = controller.runPartition("d1-supersede");
  assert.equal(controller.getState("d1-supersede").inFlight, true);
  forceFail = true;
  await controller.runPartition("d1-supersede", { force: true });
  assert.equal(controller.getState("d1-supersede").inFlight, false);
  hold("stale");
  assert.equal((await pending).status, "stale");
  controller.dispose();
});

test("metadata prefers valid declarations and sorts ties and unknown modules deterministically", () => {
  const custom = { id: "mail-delivery", nav_rank: -1, icon: "custom-2" };
  assert.equal(moduleRank(custom), -1);
  assert.equal(pluginIcon(custom), "custom-2");
  for (const nav_rank of [-10001, 100001, "1", 1.5, null]) {
    assert.equal(normalizeNavRank(nav_rank), null);
    assert.equal(moduleRank({ id: custom.id, nav_rank }), 130);
  }
  for (const icon of ["Bad", "a b", "x".repeat(41), "x/", 7]) {
    assert.equal(pluginIcon({ id: custom.id, icon }), "mail");
  }
  assert.equal(pluginIcon("constructor"), "puzzle");
  assert.equal(moduleRank("toString"), Number.MAX_SAFE_INTEGER);
  assert.deepEqual(["z", "ai-checkin", "a", custom, "miyoushe-sign"].sort(compareModules),
    [custom, "miyoushe-sign", "ai-checkin", "a", "z"]);
  const workspace = { id: "automation-workspace", view: true, version: "1.2.5" };
  const sign = { id: "miyoushe-sign", active: true };
  assert.equal(availableRoutes([workspace, sign]).sign, true);
  assert.equal(availableRoutes([workspace, { ...sign, stopping: true }]).sign, false);
  assert.equal(availableRoutes([{ ...workspace, version: "1.2.4" }, sign]).game, true);
});

function consoleFixture(overrides = {}) {
  const elements = new Map(), listeners = {}, notices = [];
  const node = (tag, textContent = "", className = "") => ({
    tag, textContent, className, value: "", dataset: {}, children: [],
    classList: { add() {}, toggle() {}, contains: () => false },
    prepend(...items) { this.children.unshift(...items); },
    append(...items) {
      this.children.push(...items);
      for (const item of items) if (item.id) elements.set(item.id, item);
    },
    replaceChildren(...items) { this.children = items; },
    querySelectorAll() { return this.children.filter(child => child.tag === "article"); },
    querySelector(selector) { return this.children.find(child => "." + child.className === selector) ?? null; },
    addEventListener(type, fn) { this["on" + type] = fn; },
    add(option) { this.append(option); },
    showModal() { this.open = true; },
    close() { this.open = false; this.onclose?.(); },
    getAttribute(key) { return this[key]; },
    setAttribute(key, value) { this[key] = value; },
    removeAttribute(key) { delete this[key]; },
    focus() { document.activeElement = this; },
    matches() { return this === $("plugin-search") || this === $("catalog-search"); },
    dispatchEvent(event) { this["on" + event.type](); },
  });
  const $ = id => {
    if (id === "installed-empty" || id === "catalog-empty") return elements.get(id) ?? null;
    if (!elements.has(id)) elements.set(id, node(id));
    return elements.get(id);
  };
  const tabs = ["installed", "catalog"].map(pluginTab => ({ ...node("button"), dataset: { pluginTab } }));
  const cards = ["all", "running", "updates", "attention"].map(metricFilter => ({ dataset: { metricFilter } }));
  const document = {
    body: node("body"), addEventListener() {},
    querySelector: selector => {
      if (selector === ".content") return $("content");
      if (selector === "dialog[open]" && $("plugin-dialog").open) return $("plugin-dialog");
      return null;
    },
    querySelectorAll: selector => ({ ".metric-card": cards, "[data-plugin-tab]": tabs })[selector] || [],
  };
  $("settings").elements = { theme: {} };
  $("sidebar").querySelector = () => node("a");
  const location = { hash: "" };
  const window = {
    location, matchMedia: () => new EventTarget(),
    sessionStorage: { getItem() {}, removeItem() {} },
    addEventListener: (name, fn) => { listeners[name] = fn; },
    Option: class { constructor(text, value) { this.text = text; this.value = value; } },
  };
  const state = {
    modules: { installed: [], catalog: [], updates: [], pending: [], origins: {} },
    navigationRoute: "plugins", sourceRows: [],
  };
  const context = {
    $, node, icon: node, icons() {}, document, window, state, systemTheme: new EventTarget(),
    notice: text => notices.push(text), run: (_, action) => action(),
    button: (label, action) => Object.assign(node("button", label), { onclick: action }),
    ...overrides,
  };
  const dashboard = createDashboard(context);
  const installations = createInstallations(context);
  const settings = createSettings({ ...context, onSourcesChanged: renderLists });
  createNavigation({ ...context, ...settings });
  const plugins = createPlugins({
    ...context, ...installations, savePolicy: settings.savePolicy, renderSchedulerHealth: dashboard.renderSchedulerHealth,
  });
  function renderLists() {
    plugins.renderInstalled();
    plugins.renderCatalog();
  }
  const key = key => listeners.keydown({ key, target: document.activeElement, preventDefault() {} });
  return {
    $, tabs, cards, location, document, key, notices, state, ...plugins, ...settings, ...installations, ...dashboard,
    mountModules() { state.modulesLoaded = true; renderLists(); },
  };
}

test("open plugin details follow source loads, polling and removal without losing feedback", async () => {
  let resolveSources;
  const actions = [];
  const { $, state, mountModules, loadSources, renderInstalled, key, document } = consoleFixture({
    api(path) {
      assert.equal(path, "sources");
      return new Promise(resolve => { resolveSources = resolve; });
    },
    lifecycle: (item, action) => actions.push([item.version, action]),
  });
  const loading = loadSources();
  const first = { id: "a", title: "Alpha", version: "1", error: "failed" };
  state.modules.installed = [first];
  state.modules.origins.a = "remote";
  mountModules();
  const dialog = $("plugin-dialog"), controls = $("plugin-controls");
  const open = () => $("installed").children[0].children.at(-1).children.at(-1).onclick();
  const policy = () => controls.children[0].children[1];
  const origin = () => controls.children[1].children[1];
  const buttons = () => controls.children[2].children;
  assert.equal(controls.children.length, 0);
  open();
  assert.equal(dialog.open, true);
  assert.equal($("plugin-heading").textContent, "Alpha · 1");
  assert.deepEqual(buttons().map(el => el.textContent), ["修复插件", "启用", "卸载"]);
  key("/");
  assert.notEqual(document.activeElement, $("plugin-search"));
  const status = { className: "dialog-status", textContent: "feedback", remove() { dialog.children = []; } };
  dialog.append(status);
  assert.equal(origin().children.length, 2);
  resolveSources({ sources: [{ id: "remote", name: "Remote" }] });
  await loading;
  assert.deepEqual(origin().children.map(option => option.value), ["", "local", "remote"]);
  assert.equal(origin().value, "remote");
  assert.equal(dialog.querySelector(".dialog-status"), status);

  const updated = { id: "a", title: "Beta", version: "2", active: true, view: true, description: "ready" };
  state.modules = { ...state.modules, installed: [updated], origins: { a: "local" } };
  state.settings = { policies: { a: "fixed" } };
  renderInstalled();
  assert.equal($("plugin-heading").textContent, "Beta · 2");
  assert.equal($("plugin-description").textContent, "ready");
  assert.equal(origin().value, "local");
  assert.equal(policy().value, "fixed");
  assert.deepEqual(buttons().map(el => el.textContent), ["停止", "打开", "卸载"]);
  buttons()[0].onclick();
  assert.deepEqual(actions, [["2", "stop"]]);
  assert.equal(dialog.querySelector(".dialog-status").textContent, "feedback");
  const unchanged = origin();
  renderInstalled();
  assert.equal(origin(), unchanged);
  $("close-plugin").onclick();
  open();
  assert.equal(dialog.querySelector(".dialog-status"), null);
  state.modules.installed = [];
  renderInstalled();
  assert.equal(dialog.open, false);
});

test("both plugin tabs accept filters before the first successful core response", () => {
  const { $, tabs, state, mountModules } = consoleFixture();
  tabs[0].onclick();
  $("plugin-search").value = "beta";
  $("plugin-search").oninput();
  tabs[1].onclick();
  $("catalog-search").value = "alpha";
  $("catalog-search").oninput();
  $("catalog-install-filter").value = "available";
  $("catalog-install-filter").onchange();

  state.modules.installed.push({ id: "alpha", title: "Alpha", version: "1" });
  state.modules.catalog = ["alpha", "beta"].map(id => ({ id, title: id, version: "1", source: "local", requires: [] }));
  mountModules();
  assert.equal($("installed-empty").hidden, false);
  assert.equal($("catalog-empty").hidden, false);
  $("catalog-install-filter").value = "installed";
  $("catalog-install-filter").onchange();
  assert.equal($("catalog-empty").hidden, true);
});

test("metric drill-down resets stale filters and the banner prioritizes available updates", () => {
  const { $, tabs, cards, location, state, mountModules, renderMetrics } = consoleFixture();
  state.modules.installed = [
    { id: "a", title: "A", active: true },
    { id: "b", title: "B", active: true, error: "failed" },
    { id: "c", title: "C", environment_ready: false },
    { id: "d", title: "D" },
  ];
  state.modules.updates.push({ id: "a", version: "2" });
  mountModules();
  renderMetrics();
  const metricIds = ["installed", "active", "updates", "errors"];
  const filters = () => [
    $("plugin-search").value, $("update-filter").getAttribute("aria-pressed"), $("plugin-status-filter").value,
  ];
  const expected = [["", "false", ""], ["", "false", "running"], ["", "true", ""], ["", "false", "attention"]];
  for (const [index, card] of cards.entries()) {
    tabs[1].onclick();
    $("plugin-search").value = "old";
    $("plugin-status-filter").value = "stopped";
    card.onclick();
    assert.equal(location.hash, "plugins");
    assert.equal($("installed-panel").hidden, false);
    assert.equal($("catalog-panel").hidden, true);
    assert.deepEqual(filters(), expected[index]);
    const visible = $("installed").querySelectorAll("article").filter(row => !row.hidden);
    assert.equal(visible.length, [4, 1, 1, 2][index]);
    assert.equal(visible.length, Number($("metric-" + metricIds[index]).textContent));
  }
  $("update-notice").onclick();
  assert.deepEqual(filters(), expected[2]);
  state.modules.updates.length = 0;
  $("update-notice").onclick();
  assert.deepEqual(filters(), expected[3]);
});

test("catalog searches historical descriptions and combines installation filters without rebuilding rows", () => {
  const { $, state, mountModules, document } = consoleFixture();
  const release = { source: "local", version: "2", sha256: "new", requires: [] };
  state.modules.catalog = [
    { ...release, id: "alpha", title: "模块一" },
    { ...release, id: "alpha", title: "模块一", version: "1", description: "旧版归档" },
    { ...release, id: "beta", title: "模块二" },
  ];
  state.modules.installed.push({ id: "alpha", version: "2" });
  mountModules();
  const [first, second, empty] = $("catalog").children;
  const search = $("catalog-search"), select = $("catalog-install-filter");
  for (const word of ["  ALPHA ", "模块一", "归档"]) {
    search.value = word;
    search.oninput();
    assert.deepEqual([first.hidden, second.hidden], [false, true]);
  }
  select.value = "available";
  select.onchange();
  assert.deepEqual([first.hidden, second.hidden, empty.hidden], [true, true, false]);
  empty.children.at(-1).onclick();
  assert.deepEqual([first.hidden, second.hidden, empty.hidden], [false, false, true]);
  assert.equal(document.activeElement, search);
  assert.equal(search.value + select.value, "");
  for (const status of ["available", "installed"]) {
    select.value = status;
    select.onchange();
    assert.deepEqual([first.hidden, second.hidden], [status === "available", status === "installed"]);
  }
  assert.equal($("catalog").children[0], first);
});

test("slash focuses the selected tab search and Escape clears only its keyword", () => {
  const { $, tabs, key, document, mountModules } = consoleFixture();
  mountModules();
  $("catalog-install-filter").value = "installed";
  for (const [index, id] of ["plugin-search", "catalog-search"].entries()) {
    tabs[index].onclick();
    document.activeElement = null;
    key("/");
    assert.equal(document.activeElement, $(id));
    $(id).value = "abc";
    key("Escape");
    assert.equal($(id).value, "");
  }
  assert.equal($("catalog-install-filter").value, "installed");
});

test("identical installation snapshots preserve log text, scroll, progress and manual detail state", () => {
  const { $, renderInstallation } = consoleFixture();
  const logs = $("installation-logs"), bar = $("installation-bar");
  let writes = 0, progress = 0, text = "";
  Object.defineProperty(logs, "textContent", {
    get: () => text, set(value) { text = value; writes++; },
  });
  Object.defineProperty(bar, "value", { set() { progress++; } });
  Object.assign(logs, { scrollHeight: 100, scrollTop: 0, clientHeight: 90 });
  const job = { id: "job", state: "running", total: 10, completed: 1, logs: [{ at: 1, text: "start" }] };
  renderInstallation(job);
  logs.scrollTop = 5;
  $("installation-detail").open = false;
  renderInstallation(structuredClone(job));
  assert.deepEqual([writes, progress, logs.scrollTop, $("installation-detail").open], [1, 1, 5, false]);
  renderInstallation({ ...job, completed: 2 });
  assert.deepEqual([writes, progress], [1, 2]);
  const failed = { ...job, state: "failed", logs: [{ at: 2, text: "error" }] };
  renderInstallation(failed);
  renderInstallation(structuredClone(failed));
  assert.equal(writes, 2);
  assert.match(text, /error/);
  assert.equal($("installation-detail").open, true);
});

test("timeline ignores sampling time and scheduler badges refresh on change or host replacement", () => {
  const { $, renderTimeline, renderSchedulerHealth } = consoleFixture();
  const data = { at: 1, items: [], errors: [], overdue: 0 };
  renderTimeline(data);
  const row = $("task-timeline").children[0];
  renderTimeline({ ...data, at: 2 });
  assert.equal($("task-timeline").children[0], row);
  renderTimeline({ ...data, errors: [{ message: "offline" }] });
  assert.notEqual($("task-timeline").children[0], row);

  const host = $("identity");
  $("installed").append({ tag: "article", dataset: { plugin: "a" }, querySelector: () => host });
  const snapshot = { a: { scheduler_state: "idle" } };
  renderSchedulerHealth({ data: snapshot });
  renderSchedulerHealth({ data: structuredClone(snapshot) });
  assert.equal(host.children.length, 1);
  host.replaceChildren();
  renderSchedulerHealth({ force: true });
  assert.equal(host.children[0].dataset.schedulerState, "ok");
  host.replaceChildren();
  renderSchedulerHealth({ data: { a: { scheduler_state: "running" } } });
  assert.equal(host.children[0].dataset.schedulerState, "running");
});

test("timeline renders uncertain notice and distinguishes planned_at from next_at", () => {
  const { $, renderTimeline } = consoleFixture();
  const collectText = el => [el.textContent, ...(el.children || []).flatMap(collectText)].filter(Boolean).join(" ");
  const todayTs = Date.UTC(2026, 11, 6, 1, 30) / 1000; // 2026-12-06 09:30 Asia/Shanghai
  const nextTs = Date.UTC(2026, 11, 7, 1, 45) / 1000;  // 2026-12-07 09:45 Asia/Shanghai

  renderTimeline({
    at: todayTs,
    overdue: 0,
    errors: [],
    items: [
      { key: "ai:1", title: "AI 签到 · 主号", state: "completed", label: "已运行", planned_at: null, next_at: nextTs },
      { key: "skland:1", title: "森空岛签到", state: "uncertain", label: "待核实", uncertain: true, planned_at: todayTs, next_at: nextTs },
      { key: "ai:2", title: "AI 签到 · 兼容", state: "failed", label: "运行失败", uncertain: true, planned_at: null, next_at: nextTs },
      { key: "same:1", title: "今日未跑", state: "waiting", label: "等待执行", planned_at: todayTs, next_at: todayTs },
      { key: "none:1", title: "未排期任务", state: "unknown", label: "排期尚未就绪", planned_at: null, next_at: null },
    ],
  });

  const rows = $("task-timeline").children;
  assert.equal(rows.length, 5);

  // planned_at=null, next_at=<ts>: primary time shows 下次 MM/DD HH:mm rather than 待排期
  assert.equal(rows[0].children[0].textContent, "下次 12/07 09:45");
  assert.doesNotMatch(collectText(rows[0]), /待排期/);
  assert.equal(rows[0].children[2].className, "timeline-state completed");

  // planned_at != next_at + uncertain: primary shows today, secondary shows next_at + uncertain hint
  assert.equal(rows[1].children[0].textContent, "12/06 09:30");
  assert.match(collectText(rows[1].children[1]), /下次 12\/07 09:45/);
  assert.match(collectText(rows[1].children[1]), /结果待核实，不自动重试/);
  assert.equal(rows[1].children[2].textContent, "待核实");
  assert.equal(rows[1].children[2].className, "timeline-state uncertain");

  // legacy/unnormalized uncertain flag also renders as uncertain
  assert.equal(rows[2].children[0].textContent, "下次 12/07 09:45");
  assert.match(collectText(rows[2].children[1]), /结果待核实，不自动重试/);
  assert.equal(rows[2].children[2].textContent, "待核实");
  assert.equal(rows[2].children[2].className, "timeline-state uncertain");

  // planned_at === next_at: does not duplicate 下次 in secondary meta
  assert.equal(rows[3].children[0].textContent, "12/06 09:30");
  assert.doesNotMatch(collectText(rows[3].children[1]), /下次/);

  // both null: keeps 待排期
  assert.equal(rows[4].children[0].textContent, "待排期");
  assert.doesNotMatch(collectText(rows[4].children[1]), /结果待核实/);
});

test("package input rejects empty or oversized files with the configured limit", async () => {
  const { $, notices } = consoleFixture();
  for (const size of [0, 43]) {
    const target = { files: [{ name: "module.zip", size }], dataset: { maxBytes: "42" } };
    await $("package-file").onchange({ target });
    assert.equal(target.value, "");
    assert.match(notices.at(-1), /42 字节/);
  }
  assert.equal(notices.length, 2);
});
