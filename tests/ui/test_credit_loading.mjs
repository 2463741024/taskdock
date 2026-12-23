import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import vm from "node:vm";
import { request } from "../../project/static/resilience.js";

const workspace = new URL("../../", import.meta.url);
const [creditSource, templateSource, appSource] = await Promise.all([
  readFile(new URL("project/modules_src/automation-workspace/static/credit.js", workspace), "utf8"),
  readFile(new URL("project/modules_src/automation-workspace/templates/index.html", workspace), "utf8"),
  readFile(new URL("project/modules_src/automation-workspace/static/app.js", workspace), "utf8"),
]);

function deferred() {
  let resolve, reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return {promise, resolve, reject};
}

class FakeNode {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.attrs = new Map();
    this.listeners = new Map();
    this.dataset = {};
    this.className = "";
    this.hidden = false;
    this.disabled = false;
    this.required = false;
    this.checked = false;
    this._value = "";
    this.name = "";
    this.type = "";
    this.maxLength = 0;
    this._text = "";
    this.classList = {add: (...names) => { this.className = [this.className, ...names].filter(Boolean).join(" "); }};
  }
  get textContent() {
    return this.children.length ? this.children.map((child) => child.textContent).join("") : this._text;
  }
  set textContent(value) {
    this._text = String(value ?? "");
    this.children = [];
  }
  get value() { return this._value; }
  set value(value) { this._value = String(value ?? ""); }
  append(...nodes) {
    const add = (node) => {
      if (node?.isFragment) {
        for (const child of [...node.children]) add(child);
        node.children = [];
      } else if (typeof node === "string") {
        const text = new FakeNode("#text");
        text._text = node;
        this.children.push(text);
      } else if (node) {
        node.parentNode = this;
        this.children.push(node);
      }
    };
    for (const node of nodes) add(node);
  }
  replaceChildren(...nodes) {
    this.children = [];
    this._text = "";
    this.append(...nodes);
  }
  setAttribute(name, value) { this.attrs.set(name, String(value)); }
  getAttribute(name) { return this.attrs.get(name) ?? null; }
  removeAttribute(name) { this.attrs.delete(name); }
  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }
  click() {
    for (const listener of this.listeners.get("click") || [])
      listener({currentTarget: this, target: this, preventDefault() {}});
  }
  querySelectorAll(selector) {
    if (selector !== "input") return [];
    return this.children.flatMap((child) =>
      child.tagName === "INPUT" ? [child] : child.querySelectorAll(selector));
  }
}

class FakeSelect extends FakeNode {
  constructor() {
    super("select");
    this.options = [];
  }
  add(option) {
    this.options.push(option);
    if (!this.value) this.value = option.value;
  }
}

class FakeFragment extends FakeNode {
  constructor() {
    super("#fragment");
    this.isFragment = true;
  }
}

class FakeOption {
  constructor(text, value) {
    this.textContent = text;
    this.value = value;
  }
}

class FakeDocument {
  constructor() {
    this.hidden = false;
    this.elements = new Map();
    this.listeners = new Map();
    this.fragmentError = null;
  }
  getElementById(id) { return this.elements.get(id); }
  createElement(tag) { return tag === "select" ? new FakeSelect() : new FakeNode(tag); }
  createDocumentFragment() {
    if (this.fragmentError) throw this.fragmentError;
    return new FakeFragment();
  }
  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }
  dispatch(type) {
    for (const listener of this.listeners.get(type) || []) listener({type});
  }
}

function createTestPoll(run, {immediate = true} = {}) {
  let busy = false;
  let queued = false;
  let scheduled = false;
  let runs = 0;
  const waiters = [];

  const isIdle = () => !busy && !queued && !scheduled;
  const notify = () => {
    if (!isIdle()) return;
    for (const resolve of waiters.splice(0)) resolve();
  };
  async function execute() {
    scheduled = false;
    if (busy) {
      queued = true;
      return;
    }
    busy = true;
    queued = false;
    runs++;
    try {
      await run();
    } catch {
      // renderCredit publishes its own status; the production poll only owns cadence.
    } finally {
      busy = false;
      if (queued) {
        queued = false;
        scheduled = true;
        queueMicrotask(execute);
      }
      notify();
    }
  }
  function refresh() {
    if (busy || scheduled) {
      queued = true;
      return;
    }
    void execute();
  }
  function idle() {
    if (isIdle()) return Promise.resolve();
    return new Promise((resolve) => waiters.push(resolve));
  }
  if (immediate) refresh();
  return {
    refresh,
    idle,
    get runs() { return runs; },
    get busy() { return busy; },
    get queued() { return queued; },
  };
}

function account(name, id = 1) {
  return {
    id,
    provider: "qoder",
    variant: "v1",
    uid: `uid-${id}`,
    name,
    status: "active",
    canClaim: true,
    autoEnabled: false,
    supported: true,
  };
}

function creditPayload({accounts = [], items = [], settings = {}} = {}) {
  return {
    catalog: [{id: "qoder", variants: [{id: "v1", label: "Qoder", onlineAuth: false}]}],
    accounts,
    daily: {items},
    settings: {
      checkinTime: "09:00",
      jitterMinutes: 15,
      refreshMinutes: 60,
      catchup: false,
      ...settings,
    },
    stats: [],
    history: [],
  };
}

function createCreditHarness({responses = [], visible = true} = {}) {
  const document = new FakeDocument();
  const element = (id, tag = "div") => {
    const node = document.createElement(tag);
    node.id = id;
    document.elements.set(id, node);
    return node;
  };

  const accounts = element("credit-accounts");
  accounts.setAttribute("aria-busy", "true");
  const placeholder = document.createElement("p");
  placeholder.textContent = "正在读取 AI 账号…";
  accounts.append(placeholder);
  const readStatus = element("credit-read-status", "p");
  readStatus.hidden = true;
  readStatus.setAttribute("role", "status");
  readStatus.setAttribute("aria-live", "polite");
  const retry = element("retry-credit", "button");
  retry.hidden = true;

  const importForm = element("credit-import", "form");
  importForm.elements = {variant: new FakeSelect()};
  element("credit-fields");
  element("credit-auth", "button");
  element("credit-qr");
  element("credit-qr-image", "img");
  element("credit-link", "a");
  element("credit-close", "button");

  const settingsForm = element("credit-settings", "form");
  const fields = {
    checkinTime: new FakeNode("input"),
    jitterMinutes: new FakeNode("input"),
    refreshMinutes: new FakeNode("input"),
    catchup: new FakeNode("input"),
  };
  for (const [name, field] of Object.entries(fields)) field.name = name;
  settingsForm.elements = fields;
  element("ai-stats", "tbody");
  element("ai-log", "ol");

  const featureState = {"ai-checkin": true};
  let currentTab = visible ? "ai" : "accounts";
  const drafts = new Map();
  const apiCalls = [];
  const notices = [];
  const responseQueue = [...responses];
  let context;
  const testPoll = createTestPoll(() => context.renderCredit(), {immediate: false});

  function asPromise(value, call) {
    if (typeof value === "function") {
      try {
        return asPromise(value(call), call);
      } catch (error) {
        return Promise.reject(error);
      }
    }
    if (value instanceof Error) return Promise.reject(value);
    if (value && typeof value.then === "function") return value;
    return Promise.resolve(value);
  }
  function api(path, input, controls) {
    const call = {path, input, controls, index: apiCalls.length + 1};
    apiCalls.push(call);
    const next = responseQueue.length
      ? responseQueue.shift()
      : Promise.reject(new Error(`unexpected api call ${call.index}`));
    return asPromise(next, call);
  }

  const sandbox = {
    document,
    window: {TaskDockRequest: {poll: () => testPoll}, confirm: () => true},
    featureState,
    currentTab,
    drafts,
    api,
    get: (id) => document.getElementById(id),
    onSubmit: () => {},
    run: async (button, action, readBack) => {
      button.disabled = true;
      try {
        await action();
      } finally {
        button.disabled = false;
        readBack?.();
      }
    },
    notice: (...args) => notices.push(args),
    pause: () => Promise.resolve(),
    tableRow: (cells) => {
      const row = new FakeNode("tr");
      row.textContent = cells.join(" · ");
      return row;
    },
    Option: FakeOption,
  };
  sandbox.globalThis = sandbox;
  context = vm.createContext(sandbox);
  new vm.Script(creditSource, {filename: "credit.js"}).runInContext(context);
  testPoll.refresh();

  return {
    context,
    document,
    poll: testPoll,
    apiCalls,
    notices,
    responses: responseQueue,
    drafts,
    element: (id) => document.getElementById(id),
    eval: (code) => vm.runInContext(code, context),
    setTab: (tab) => { context.currentTab = tab; },
    setHidden(hidden) {
      document.hidden = hidden;
      document.dispatch("visibilitychange");
    },
  };
}

async function until(predicate, message = "condition did not settle") {
  for (let i = 0; i < 50; i++) {
    if (predicate()) return;
    await Promise.resolve();
  }
  assert.fail(message);
}

test("credit accounts start with an accessible placeholder and request two retries", async () => {
  assert.match(templateSource,
    /<div id="credit-accounts" aria-busy="true">[\s\S]*?正在读取 AI 账号…/);
  assert.match(templateSource,
    /<p id="credit-read-status" role="status" aria-live="polite"[^>]*hidden>/);
  assert.match(templateSource, /<button id="retry-credit"[^>]*hidden>重试读取 AI 账号<\/button>/);
  assert.match(appSource, /wasCreditTab[\s\S]*?invalidateCredit\(\)/);
  assert.match(appSource, /creditTab && featureState\["ai-checkin"\]\) refreshCredit\(\)/);

  const response = deferred();
  const harness = createCreditHarness({responses: [response.promise]});
  assert.equal(harness.apiCalls.length, 1);
  assert.equal(harness.apiCalls[0].path, "credit");
  assert.equal(harness.apiCalls[0].input, undefined);
  assert.equal(harness.apiCalls[0].controls.retries, 2);
  assert.equal(typeof harness.apiCalls[0].controls.isCurrent, "function");
  assert.equal(harness.element("credit-accounts").getAttribute("aria-busy"), "true");
  assert.equal(harness.element("credit-accounts").textContent, "正在读取 AI 账号…");
  assert.equal(harness.element("credit-read-status").hidden, true);
  assert.equal(harness.element("retry-credit").hidden, true);

  response.resolve(creditPayload({accounts: [account("Initial account")]}));
  await harness.poll.idle();
  assert.equal(harness.element("credit-accounts").getAttribute("aria-busy"), "false");
  assert.match(harness.element("credit-accounts").textContent, /Initial account/);
  assert.equal(harness.element("credit-read-status").hidden, true);
  assert.equal(harness.element("retry-credit").hidden, true);
  assert.deepEqual(harness.notices, []);
});

test("first-load failure stays separate from the empty state and retry restores the list", async () => {
  const failure = Object.assign(new Error("AI 服务暂不可用"), {status: 503});
  const harness = createCreditHarness({
    responses: [failure, creditPayload({accounts: [account("Recovered account")]})],
  });
  await harness.poll.idle();

  assert.equal(harness.element("credit-accounts").getAttribute("aria-busy"), "false");
  assert.equal(harness.element("credit-accounts").textContent, "AI 账号暂未加载");
  assert.doesNotMatch(harness.element("credit-accounts").textContent, /尚未添加 AI 账号/);
  assert.match(harness.element("credit-read-status").textContent, /读取失败.*AI 服务暂不可用/);
  assert.equal(harness.element("credit-read-status").hidden, false);
  assert.equal(harness.element("credit-read-status").dataset.stale, "false");
  assert.equal(harness.element("retry-credit").hidden, false);
  assert.equal(harness.element("retry-credit").disabled, false);
  assert.equal(harness.eval("creditAccountsSignature"), undefined);
  assert.deepEqual(harness.notices, []);

  harness.element("retry-credit").click();
  await harness.poll.idle();
  assert.equal(harness.apiCalls.length, 2);
  assert.equal(harness.apiCalls[1].controls.retries, 2);
  assert.match(harness.element("credit-accounts").textContent, /Recovered account/);
  assert.equal(harness.element("credit-read-status").hidden, true);
  assert.equal(harness.element("retry-credit").hidden, true);
  assert.notEqual(harness.eval("creditAccountsSignature"), undefined);
});

test("refresh failure keeps the last successful snapshot and only a successful empty result is empty", async () => {
  const harness = createCreditHarness({
    responses: [
      creditPayload({accounts: [account("Last good account")], items: [{id: 1, journalStatus: "confirmed"}]}),
      new Error("network offline"),
      creditPayload({accounts: [], items: []}),
    ],
  });
  await harness.poll.idle();
  const previousText = harness.element("credit-accounts").textContent;
  const previousSignature = harness.eval("creditAccountsSignature");
  assert.match(previousText, /Last good account/);

  harness.eval("refreshCredit()");
  await harness.poll.idle();
  assert.equal(harness.element("credit-accounts").textContent, previousText);
  assert.equal(harness.eval("creditAccountsSignature"), previousSignature);
  assert.match(harness.element("credit-read-status").textContent, /可能已过期.*上次成功数据.*network offline/);
  assert.equal(harness.element("credit-read-status").hidden, false);
  assert.equal(harness.element("credit-read-status").dataset.stale, "true");
  assert.equal(harness.element("retry-credit").hidden, false);

  harness.eval("refreshCredit()");
  await harness.poll.idle();
  assert.equal(harness.element("credit-accounts").textContent, "尚未添加 AI 账号");
  assert.equal(harness.element("credit-read-status").hidden, true);
  assert.equal(harness.element("retry-credit").hidden, true);
  assert.notEqual(harness.eval("creditAccountsSignature"), previousSignature);
});

test("credit rendering validates snapshots, commits signatures after replacement and preserves drafts", async () => {
  const harness = createCreditHarness({visible: false});
  await harness.poll.idle();
  const settingsForm = harness.element("credit-settings");
  const fields = settingsForm.elements;
  harness.drafts.set(settingsForm, 1);
  fields.checkinTime.value = "07:30";
  fields.jitterMinutes.value = "25";
  fields.refreshMinutes.value = "120";
  fields.catchup.checked = true;

  harness.setTab("ai");
  harness.responses.push(creditPayload({
    accounts: [account("Account A")],
    settings: {checkinTime: "08:00", jitterMinutes: 5, refreshMinutes: 30, catchup: false},
  }));
  harness.eval("refreshCredit()");
  await harness.poll.idle();
  assert.equal(fields.checkinTime.value, "07:30");
  assert.equal(fields.jitterMinutes.value, "25");
  assert.equal(fields.refreshMinutes.value, "120");
  assert.equal(fields.catchup.checked, true);
  assert.match(harness.element("credit-accounts").textContent, /Account A/);

  harness.drafts.clear();
  harness.responses.push(creditPayload({
    accounts: [account("Account A")],
    settings: {checkinTime: "10:10", jitterMinutes: 20, refreshMinutes: 90, catchup: true},
  }));
  harness.eval("refreshCredit()");
  await harness.poll.idle();
  assert.equal(fields.checkinTime.value, "10:10");
  assert.equal(fields.jitterMinutes.value, "20");
  assert.equal(fields.refreshMinutes.value, "90");
  assert.equal(fields.catchup.checked, true);

  const accountsNode = harness.element("credit-accounts");
  const previousChild = accountsNode.children[0];
  const previousSignature = harness.eval("creditAccountsSignature");
  for (const invalid of [
    creditPayload({accounts: null}),
    {...creditPayload({accounts: [account("Should not render")]}), daily: {items: null}},
  ]) {
    harness.responses.push(invalid);
    harness.eval("refreshCredit()");
    await harness.poll.idle();
    assert.strictEqual(accountsNode.children[0], previousChild);
    assert.equal(harness.eval("creditAccountsSignature"), previousSignature);
    assert.match(harness.element("credit-read-status").textContent, /可能已过期.*响应格式无效/);
    assert.equal(harness.element("retry-credit").hidden, false);
  }

  harness.document.fragmentError = new Error("dom render failed");
  harness.responses.push(creditPayload({accounts: [account("Account B", 2)]}));
  harness.eval("refreshCredit()");
  await harness.poll.idle();
  assert.strictEqual(accountsNode.children[0], previousChild);
  assert.equal(harness.eval("creditAccountsSignature"), previousSignature);
  assert.match(harness.element("credit-read-status").textContent, /dom render failed/);

  harness.document.fragmentError = null;
  harness.responses.push(creditPayload({accounts: [account("Account B", 2)]}));
  harness.element("retry-credit").click();
  await harness.poll.idle();
  assert.notStrictEqual(accountsNode.children[0], previousChild);
  assert.match(accountsNode.textContent, /Account B/);
  assert.doesNotMatch(accountsNode.textContent, /Account A/);
  assert.notEqual(harness.eval("creditAccountsSignature"), previousSignature);
});

test("out-of-order and hidden responses are discarded, and visibility return refreshes", async () => {
  const harness = createCreditHarness({visible: false});
  await harness.poll.idle();
  harness.setTab("ai");

  const first = deferred();
  const second = deferred();
  harness.responses.push(first.promise, second.promise);
  const firstRun = harness.eval("renderCredit()");
  const secondRun = harness.eval("renderCredit()");
  assert.equal(harness.apiCalls.length, 2);
  second.resolve(creditPayload({accounts: [account("Newest response", 2)]}));
  await secondRun;
  assert.match(harness.element("credit-accounts").textContent, /Newest response/);
  first.resolve(creditPayload({accounts: [account("Older response", 1)]}));
  await firstRun;
  assert.match(harness.element("credit-accounts").textContent, /Newest response/);
  assert.doesNotMatch(harness.element("credit-accounts").textContent, /Older response/);

  const hiddenRequest = deferred();
  harness.responses.push(hiddenRequest.promise);
  const hiddenRun = harness.eval("renderCredit()");
  harness.setHidden(true);
  hiddenRequest.resolve(creditPayload({accounts: [account("While hidden", 3)]}));
  await hiddenRun;
  assert.match(harness.element("credit-accounts").textContent, /Newest response/);
  assert.doesNotMatch(harness.element("credit-accounts").textContent, /While hidden/);

  const visibleRequest = deferred();
  harness.responses.push(visibleRequest.promise);
  harness.setHidden(false);
  assert.equal(harness.apiCalls.length, 4);
  visibleRequest.resolve(creditPayload({accounts: [account("Visible return", 4)]}));
  await harness.poll.idle();
  assert.match(harness.element("credit-accounts").textContent, /Visible return/);
});

test("busy compensation collapses refreshes and hide/show cycles into one GET", async () => {
  const first = deferred();
  const second = deferred();
  const harness = createCreditHarness({responses: [first.promise, second.promise]});
  assert.equal(harness.apiCalls.length, 1);
  assert.equal(harness.poll.busy, true);

  harness.eval("refreshCredit()");
  harness.eval("refreshCredit()");
  harness.eval("refreshCredit()");
  harness.setHidden(true);
  harness.setHidden(false);
  harness.setHidden(true);
  harness.setHidden(false);
  assert.equal(harness.apiCalls.length, 1);
  assert.equal(harness.poll.queued, true);

  first.resolve(creditPayload({accounts: [account("Stale in-flight", 1)]}));
  await until(() => harness.apiCalls.length === 2, "queued refresh did not start");
  assert.equal(harness.apiCalls.length, 2);
  second.resolve(creditPayload({accounts: [account("Coalesced success", 2)]}));
  await harness.poll.idle();
  assert.equal(harness.apiCalls.length, 2);
  assert.match(harness.element("credit-accounts").textContent, /Coalesced success/);
  assert.doesNotMatch(harness.element("credit-accounts").textContent, /Stale in-flight/);
});

test("request retries only network, read timeout and retryable 5xx; writes and terminal failures never replay", async (t) => {
  let timerId = 0;
  const timers = new Map();
  const setTimeoutFn = (callback, delay) => {
    const id = ++timerId;
    timers.set(id, {callback, delay});
    if ([10, 5000, 10000].includes(delay)) {
      queueMicrotask(() => {
        if (!timers.delete(id)) return;
        callback();
      });
    }
    return id;
  };
  const clearTimeoutFn = (id) => timers.delete(id);
  t.mock.method(globalThis, "setTimeout", setTimeoutFn);
  t.mock.method(globalThis, "clearTimeout", clearTimeoutFn);

  let calls = 0;
  await assert.rejects(request("/mock", {
    retries: 5,
    fetchFn() {
      calls++;
      throw new TypeError("offline");
    },
  }), TypeError);
  assert.equal(calls, 3, "GET retries are capped at three total attempts");

  calls = 0;
  await assert.rejects(request("/mock", {
    retries: 2,
    fetchFn() {
      calls++;
      throw new Error("local failure");
    },
  }), /local failure/);
  assert.equal(calls, 1, "local failures are not network errors");

  calls = 0;
  await assert.rejects(request("/mock", {
    retries: 2,
    timeoutMs: 10,
    fetchFn() {
      calls++;
      return new Promise(() => {});
    },
  }), {timedOut: true, recoverable: true});
  assert.equal(calls, 3, "read timeouts use the bounded GET retry budget");

  for (const status of [500, 502, 503, 504]) {
    calls = 0;
    const result = await request("/mock", {
      retries: 2,
      fetchFn() {
        calls++;
        return calls < 3
          ? Response.json({error: "temporary"}, {status})
          : Response.json({ok: true});
      },
    });
    assert.deepEqual(result, {ok: true});
    assert.equal(calls, 3, `${status} is retryable`);
  }

  for (const [status, body] of [
    [400, {error: "bad request"}],
    [401, {error: "unauthorized"}],
    [404, {error: "missing"}],
    [409, {error: "conflict"}],
    [429, {error: "limited"}],
    [501, {error: "not implemented"}],
    [505, {error: "version unsupported"}],
    [503, {code: "plugin_unavailable", error: "offline plugin"}],
  ]) {
    calls = 0;
    await assert.rejects(request("/mock", {
      retries: 2,
      fetchFn() {
        calls++;
        return Response.json(body, {status});
      },
    }), {status});
    assert.equal(calls, 1, `${status} ${body.code || ""} must not retry`);
  }

  calls = 0;
  await assert.rejects(request("/mock", {
    retries: 2,
    fetchFn() {
      calls++;
      return new Response("<html>login</html>");
    },
  }), {invalid: true});
  assert.equal(calls, 1, "invalid response bodies must not retry");

  calls = 0;
  let current = true;
  await assert.rejects(request("/mock", {
    retries: 2,
    isCurrent: () => current,
    fetchFn() {
      calls++;
      current = false;
      return Response.json({ok: true});
    },
  }), {stale: true});
  assert.equal(calls, 1, "stale responses must not retry");

  const cancelled = new AbortController();
  cancelled.abort();
  calls = 0;
  await assert.rejects(request("/mock", {
    retries: 2,
    signal: cancelled.signal,
    fetchFn() {
      calls++;
      return Response.json({ok: true});
    },
  }), {aborted: true});
  assert.equal(calls, 0, "cancelled requests must not retry");

  for (const method of ["POST", "PUT", "PATCH", "DELETE"]) {
    calls = 0;
    await assert.rejects(request("/mock", {
      method,
      retries: 2,
      fetchFn() {
        calls++;
        throw new TypeError("offline write");
      },
    }), {statusUnknown: true});
    assert.equal(calls, 1, `${method} must never replay a transport failure`);
  }

  calls = 0;
  await assert.rejects(request("/mock", {
    method: "POST",
    retries: 2,
    fetchFn() {
      calls++;
      return Response.json({error: "write unavailable"}, {status: 503});
    },
  }), {status: 503, statusUnknown: true});
  assert.equal(calls, 1, "POST must not replay retryable 5xx");

  calls = 0;
  await assert.rejects(request("/mock", {
    method: "POST",
    retries: 2,
    timeoutMs: 10,
    fetchFn() {
      calls++;
      return new Promise(() => {});
    },
  }), {timedOut: true, statusUnknown: true});
  assert.equal(calls, 1, "POST timeouts remain single-shot");
});
