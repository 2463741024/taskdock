import test from "node:test";
import assert from "node:assert/strict";
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { runInNewContext } from "node:vm";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import {
  BACKOFF_STEPS_MS,
  backoffDelay,
  createPartitionController,
  createRequestSignal,
  request,
} from "../../project/static/resilience.js";

test("access icons initialize only on access pages with lucide placeholders", async () => {
  const script = await readFile(new URL("../../project/static/access.js", import.meta.url), "utf8");
  for (const hasAccessIcon of [false, true]) {
    let calls = 0;
    runInNewContext(script, {
      document: {
        querySelector: selector => hasAccessIcon && selector === ".access-page [data-lucide]" ? {} : null,
        querySelectorAll: () => [],
        getElementById: () => null,
        addEventListener() {},
      },
      window: { addEventListener() {}, lucide: { createIcons() { calls++; } } },
    });
    assert.equal(calls, hasAccessIcon ? 1 : 0);
  }
});

test("versioned resilience initializes the matching request module before exporting", async t => {
  // Force ESM URL semantics for request.js, which also runs as a classic script.
  const tmp = new URL("../../.tmp/", import.meta.url);
  await mkdir(tmp, { recursive: true });
  const dir = await mkdtemp(new URL("resilience-", tmp));
  t.after(() => rm(dir, { recursive: true, force: true }));
  await writeFile(join(dir, "package.json"), '{"type":"module"}');
  for (const name of ["resilience.js", "request.js"]) {
    await copyFile(new URL(`../../project/static/${name}`, import.meta.url), join(dir, name));
  }
  const original = globalThis.TaskDockRequest;
  try {
    delete globalThis.TaskDockRequest;
    const versioned = await import(`${pathToFileURL(join(dir, "resilience.js"))}?v=fixture`);
    const loaded = globalThis.TaskDockRequest;
    assert.equal(versioned.request, loaded.request);
    await import(`${pathToFileURL(join(dir, "request.js"))}?v=fixture`);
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
