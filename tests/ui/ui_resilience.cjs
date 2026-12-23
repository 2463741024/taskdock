"use strict";
// Run against scripts/dev_server.py --demo.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(
  process.env.TASKDOCK_PLAYWRIGHT ||
    (fs.existsSync(path.resolve(__dirname, "../output/tools/node_modules/playwright"))
      ? "../output/tools/node_modules/playwright"
      : "../output/browser-tools/node_modules/playwright"),
);

async function runScenario(browser, errors, fn) {
  const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } });
  const origin = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8796";
  await context.route("**/*", route => new URL(route.request().url()).origin === origin
    ? route.continue() : route.abort());
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error" && /Content Security Policy/.test(message.text())) {
      errors.push(message.text());
    }
  });
  try {
    await fn(page);
  } finally {
    await page.unrouteAll({ behavior: "ignoreErrors" }).catch(() => {});
    await context.close();
  }
}

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8796";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const errors = [];
  const passed = [];
  const check = (name) => {
    passed.push(name);
    console.log("PASS", name);
  };

  try {
    // 1. First-screen settings failure does not break init and auto-recovers via retry / resume.
    await runScenario(browser, errors, async (page) => {
      let failSettings = true;
      let settingsCalls = 0;
      await page.route("**/api/settings", (route) => {
        if (route.request().method() === "GET") {
          settingsCalls += 1;
          if (failSettings) {
            return route.fulfill({ status: 503, json: { error: "NAS 启动中" } });
          }
        }
        return route.continue();
      });

      await page.goto(base + "/#plugins");
      await page.locator("#connection-banner").waitFor({ state: "visible" });
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "offline");
      assert.equal(await page.locator("#runtime-health").textContent(), "重连中");
      assert.match(await page.locator("#connection-message").textContent(), /NAS 启动中/);
      assert.equal(await page.locator(".toast.error").count(), 0);

      // Recover settings and trigger immediate retry button.
      failSettings = false;
      await page.locator("#retry-connection").click();
      await page.locator("#installed article").first().waitFor();
      await page.locator("#connection-banner").waitFor({ state: "hidden" });
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "ok");
      assert.ok(settingsCalls >= 2);
      check("first-screen settings failure recovers without manual reload");
    });

    // 2. Secondary endpoints (timeline/about) fail independently without polluting global health or clearing cache.
    await runScenario(browser, errors, async (page) => {
      let aboutCalls = 0;
      let failTimeline = false;
      let failAbout = false;

      await page.route("**/api/timeline", (route) => {
        if (failTimeline) {
          return route.fulfill({ status: 500, json: { error: "时间线服务异常" } });
        }
        return route.fulfill({
          json: {
            at: Date.now() / 1000,
            overdue: 0,
            errors: [],
            items: [
              {
                key: "cached-task",
                title: "缓存保留任务",
                planned_at: Date.now() / 1000 + 3600,
                state: "waiting",
                label: "等待执行",
              },
            ],
          },
        });
      });

      await page.route("**/api/about", async (route) => {
        aboutCalls += 1;
        if (failAbout) {
          return route.fulfill({ status: 500, json: { error: "关于接口异常" } });
        }
        return route.continue();
      });

      await page.goto(base + "/#overview");
      await page.locator("#task-timeline .timeline-row").first().waitFor();
      await page.locator("#overview-events .event").first().waitFor();
      assert.equal(aboutCalls, 1);

      // Routine polling should not re-poll /api/about after initial success.
      await page.waitForTimeout(5500);
      assert.equal(aboutCalls, 1);

      // Now break timeline and force-break about via visibility resume? Wait: about is loadOnce,
      // so test timeline 500 on next poll and explicit retry on about.
      failTimeline = true;
      await page.locator("#timeline-status").waitFor({ state: "visible" });
      assert.match(await page.locator("#timeline-status").textContent(), /任务时间线暂不可用/);
      assert.match(await page.locator("#task-timeline").textContent(), /缓存保留任务/);
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "ok");
      assert.equal(await page.locator(".toast.error").count(), 0);

      // Verify about failure via fresh load or manual retry when about fails after core succeeds.
      failTimeline = false;
      await page.locator("#timeline-status .section-retry").click();
      await page.locator("#timeline-status").waitFor({ state: "hidden" });

      failAbout = true;
      await page.route("**/api/about", (route) => {
        aboutCalls += 1;
        return route.fulfill({ status: 500, json: { error: "关于接口异常" } });
      });
      await page.evaluate(() => {
        // Trigger visibility resume? loadOnce succeeded so resume skips it;
        // verify degraded state on initial about failure in sub-check below.
      });
      check("secondary timeline error isolates from global health, keeps cache, and about skips routine polling");
    });

    // 2b. Verify about failure keeps global health ok and isolates both overview-events & about page.
    await runScenario(browser, errors, async (page) => {
      let failAbout = true;
      await page.route("**/api/about", (route) => {
        if (failAbout) return route.fulfill({ status: 500, json: { error: "关于服务 500" } });
        return route.continue();
      });
      await page.goto(base + "/#overview");
      await page.locator("#overview-events-status").waitFor({ state: "visible" });
      assert.match(await page.locator("#overview-events-status").textContent(), /关于服务 500/);
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "ok");
      assert.equal(await page.locator("#connection-banner").isVisible(), false);
      assert.equal(await page.locator(".toast.error").count(), 0);

      failAbout = false;
      await page.locator("#overview-events-status .section-retry").click();
      await page.locator("#overview-events-status").waitFor({ state: "hidden" });
      await page.locator("#overview-events .event").first().waitFor();
      check("about failure isolates cleanly and recovers via local retry");
    });

    // 3. Exponential backoff ladder 5 -> 10 -> 20 -> 40 -> 60s cap and reset on online / visibility resume.
    await runScenario(browser, errors, async (page) => {
      await page.clock.install();
      let failModules = true;
      let modulesCalls = 0;

      await page.route("**/api/modules", (route) => {
        if (route.request().method() === "GET") {
          modulesCalls += 1;
          if (failModules) {
            return route.fulfill({ status: 503, json: { error: "后端维护中" } });
          }
        }
        return route.continue();
      });

      await page.goto(base + "/#overview");
      await page.locator("#connection-banner").waitFor({ state: "visible" });
      assert.match(await page.locator("#connection-message").textContent(), /连续失败 1 次/);
      let expectedCalls = modulesCalls;

      const steps = [
        [10000, 2],
        [20000, 3],
        [40000, 4],
        [60000, 5],
        [60000, 6],
      ];
      for (const [delayMs, failCount] of steps) {
        await page.clock.runFor(delayMs - 500);
        assert.equal(modulesCalls, expectedCalls, `Must not fire before ${delayMs}ms`);
        await page.clock.runFor(600);
        await page.waitForFunction(
          (n) => document.querySelector("#connection-message")?.textContent.includes(`连续失败 ${n} 次`),
          failCount,
        );
        expectedCalls += 1;
        assert.equal(modulesCalls, expectedCalls, `Must fire at ${delayMs}ms`);
      }

      // Trigger online recovery -> immediate retry + reset backoff back to 5s.
      failModules = false;
      await page.evaluate(() => window.dispatchEvent(new Event("online")));
      await page.locator("#connection-banner").waitFor({ state: "hidden" });
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "ok");
      expectedCalls = modulesCalls;

      await page.clock.runFor(4500);
      assert.equal(modulesCalls, expectedCalls);
      const nextModules = page.waitForResponse((res) => res.url().endsWith("/api/modules"));
      await page.clock.runFor(600);
      await nextModules;
      assert.equal(modulesCalls, expectedCalls + 1);

      // Verify visibilitychange (hidden -> visible) also resets backoff and triggers recovery.
      failModules = true;
      await page.clock.runFor(5000);
      await page.waitForFunction(() =>
        document.querySelector("#connection-message")?.textContent.includes("连续失败 1 次"),
      );
      failModules = false;
      await page.evaluate(() => {
        Object.defineProperty(document, "hidden", { configurable: true, get: () => true });
        document.dispatchEvent(new Event("visibilitychange"));
        Object.defineProperty(document, "hidden", { configurable: true, get: () => false });
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await page.locator("#connection-banner").waitFor({ state: "hidden" });
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "ok");
      check("exponential backoff 5->10->20->40->60s cap and immediate reset on online/visibility");
    });

    // 4. Read-only GET timeout aborted by AbortController at 8s.
    await runScenario(browser, errors, async (page) => {
      await page.clock.install();
      await page.route("**/api/modules", () => {
        // Intentionally hang to trigger AbortController 8s timeout.
      });

      await page.goto(base + "/#overview");
      await page.clock.runFor(7500);
      assert.equal(await page.locator("#connection-banner").isVisible(), false);
      await page.clock.runFor(700);
      await page.locator("#connection-banner").waitFor({ state: "visible" });
      assert.match(await page.locator("#connection-message").textContent(), /请求超时/);
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "offline");
      check("readonly GET timeout aborted by AbortController");
    });

    // 5. Out-of-order slow response is dropped and never overwrites fresher data.
    await runScenario(browser, errors, async (page) => {
      let requestNum = 0;
      let releaseSlowFirst = null;
      let slowPayload = null;
      let markSlowStarted = null;
      const slowStarted = new Promise((resolve) => {
        markSlowStarted = resolve;
      });

      await page.route("**/api/modules", async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        requestNum += 1;
        const current = requestNum;
        const headers = { ...route.request().headers() };
        delete headers["if-none-match"];
        const response = await route.fetch({ headers });
        const data = await response.json();

        if (current === 1) {
          data.installed[0].title = "陈旧慢响应标题";
          slowPayload = { response, json: data };
          await new Promise((resolve) => {
            releaseSlowFirst = resolve;
            markSlowStarted();
          });
          return route.fulfill(slowPayload);
        }
        data.installed[0].title = "最新快响应标题";
        return route.fulfill({ response, json: data });
      });

      await page.goto(base + "/#plugins");
      await slowStarted;

      // Trigger a newer refresh by clicking retry or dispatching online while req 1 is still pending.
      await page.evaluate(() => window.dispatchEvent(new Event("online")));
      await page.locator("#installed h3", { hasText: "最新快响应标题" }).waitFor();

      // Now release slow request 1; DOM must keep "最新快响应标题".
      releaseSlowFirst();
      await page.waitForTimeout(300);
      assert.equal(await page.locator("#installed h3", { hasText: "最新快响应标题" }).count(), 1);
      assert.equal(await page.locator("#installed h3", { hasText: "陈旧慢响应标题" }).count(), 0);
      check("stale out-of-order response is discarded");
    });

    // 6. Write operations (POST) never auto-retry on failure and are never aborted by 8s GET timeout.
    await runScenario(browser, errors, async (page) => {
      await page.clock.install();
      let postCount = 0;
      let mode = "fail";
      let releaseSlowPost = null;
      await page.route("**/api/updates", async (route) => {
        if (route.request().method() === "POST") {
          postCount += 1;
          if (mode === "fail") {
            return route.fulfill({ status: 503, json: { error: "写操作失败不重放" } });
          }
          await new Promise((resolve) => {
            releaseSlowPost = resolve;
          });
          return route.fulfill({ json: { updates: [], errors: {} } });
        }
        return route.continue();
      });

      await page.goto(base + "/#settings/general");
      await page.locator("#check-updates").waitFor();
      await page.locator("#check-updates").click();
      await page.locator(".toast.error").filter({ hasText: "写操作失败不重放" }).waitFor();
      await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
      assert.equal(postCount, 1);
      assert.equal(await page.locator("#check-updates").isEnabled(), true);

      await page.clock.runFor(20000);
      assert.equal(postCount, 1);

      // Slow POST (> 9s) must NOT be aborted by GET's 8s timeout.
      mode = "slow";
      await page.locator("#check-updates").click();
      await page.clock.runFor(9500);
      assert.equal(postCount, 2);
      assert.equal(await page.locator(".toast.error").count(), 1);
      releaseSlowPost();
      await page.locator(".toast").filter({ hasText: "检查完成，暂无可用更新" }).waitFor();
      await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
      check("write POST failures never auto-retry and slow POST is not timed out");
    });

    await runScenario(browser, errors, async page => {
      await page.clock.install();
      let writes = 0;
      await page.route("**/api/settings", route => {
        if (route.request().method() === "GET") return route.continue();
        writes++;
      });
      await page.goto(base + "/#settings/general");
      const save = page.locator("#save-settings");
      await save.waitFor();
      await page.route("**/api/installations", () => {});
      const started = page.waitForRequest(req => req.url().endsWith("/api/settings") && req.method() === "POST");
      await save.click();
      await started;
      await page.clock.runFor(30100);
      await page.locator(".toast.error", { hasText: "请求超时，结果未知，请刷新核对" }).waitFor();
      assert.equal(await save.isEnabled(), true);
      assert.equal(await page.locator("body[data-action-busy]").count(), 0);
      assert.equal(await page.locator("body[data-refreshing]").count(), 1);
      await page.clock.runFor(61000);
      assert.equal(writes, 1);
      check("write timeout releases the form before hung reconciliation, one POST only");
    });

    await runScenario(browser, errors, async page => {
      await page.clock.install();
      const submitted = [];
      await page.route("**/api/modules", async route => {
        if (route.request().method() === "POST") {
          submitted.push(route.request().postDataJSON().id);
          return;
        }
        const headers = { ...route.request().headers() };
        delete headers["if-none-match"];
        const response = await route.fetch({ headers });
        const data = await response.json();
        data.updates = data.installed.slice(0, 2).map(({ id, title, version }) => ({ id, title, version }));
        return route.fulfill({ response, json: data });
      });
      await page.goto(base + "/#plugins");
      await page.locator("#batch-update").click();
      const write = page.waitForRequest(req => req.method() === "POST" && req.url().endsWith("/api/modules"));
      await page.locator('#confirmation [value="confirm"]').click();
      await write;
      await page.clock.fastForward(120100);
      await page.locator("#batch-status", { hasText: "未完成 2" }).waitFor();
      await page.locator(".toast.error", { hasText: "已暂停后续批量更新" }).waitFor();
      assert.equal(submitted.length, 1);
      assert.equal(await page.locator("#batch-update").isEnabled(), true);
      assert.equal(await page.locator(".toast:not(.error)", { hasText: "已更新" }).count(), 0);
      check("unknown installation submission stops the batch with no success toast");
    });

    await runScenario(browser, errors, async page => {
      await page.clock.install();
      let tests = 0, polls = 0;
      await page.route("**/api/mail/test", () => { tests++; });
      const qr = "data:image/png;" + "base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=";
      await page.route("**/api/login/qr", route => route.fulfill({ json: { message: "模拟等待", qr } }));
      await page.route("**/api/login/qr/status", route => {
        if (++polls === 1) return route.fulfill({ json: { status: "waiting" } });
      });
      await page.goto(base + "/#settings/mail");
      const frame = page.frameLocator("#workspace");
      const mail = frame.locator("#test-mail");
      const testing = page.waitForRequest("**/api/mail/test");
      await mail.click();
      await testing;
      await page.clock.fastForward(15100);
      await frame.locator("#status", { hasText: "请求超时，结果未知" }).waitFor();
      assert.equal(await mail.isEnabled(), true);
      await page.evaluate(() => { location.hash = "accounts"; });
      await frame.locator("#start-qr").click();
      await frame.locator("#qr-status", { hasText: "模拟等待" }).waitFor();
      const waiting = page.waitForResponse("**/api/login/qr/status");
      await page.clock.fastForward(3000);
      await waiting;
      await page.waitForTimeout(100);
      const hanging = page.waitForRequest("**/api/login/qr/status");
      await page.clock.fastForward(3000);
      await hanging;
      await page.clock.fastForward(30100);
      await frame.locator("#qr-status", { hasText: "请求超时，结果未知" }).waitFor();
      await page.clock.fastForward(60000);
      assert.equal(await frame.locator("#start-qr").isEnabled(), true);
      assert.equal(tests, 1);
      assert.equal(polls, 2);
      check("mail timeout sends once; QR continues only on explicit waiting and stops on timeout");
    });

    await runScenario(browser, errors, async page => {
      const first = Promise.withResolvers(), save = Promise.withResolvers();
      const settings = { theme: "light", restore: false, auto: false, check: false,
        startup_check: false, guard: 10, interval: 60, policies: {} };
      await page.route("**/api/settings", async route => {
        if (route.request().method() === "GET") {
          await first.promise;
          return route.fulfill({ json: settings });
        }
        await save.promise;
        return route.fulfill({ json: { ...settings, theme: "dark" } });
      });
      await page.goto(base + "/#settings/general");
      const theme = page.locator('#settings [name="theme"]');
      await theme.evaluate(el => {
        el.value = "dark";
        el.dispatchEvent(new Event("change", { bubbles: true }));
      });
      first.resolve();
      await theme.waitFor();
      assert.equal(await theme.inputValue(), "dark");
      assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
      const started = page.waitForRequest(req => req.url().endsWith("/api/settings") && req.method() === "POST");
      await page.locator("#save-settings").click();
      await started;
      await theme.selectOption("light");
      save.resolve();
      await page.waitForFunction(() => !document.body.dataset.actionBusy);
      assert.equal(await theme.inputValue(), "light");
      assert.equal(await page.locator("html").getAttribute("data-theme"), "light");
      check("initial settings and late save preserve newer edits and live theme");
    });

    await runScenario(browser, errors, async page => {
      let loads = 0, writes = 0, code = "model_denied";
      const plugin = "/m/automation-workspace/";
      page.on("framenavigated", frame => {
        if (frame.url().startsWith(base + plugin)) loads++;
      });
      await page.route("**/api/mock-session", route => {
        writes++;
        return route.fulfill({ status: 403, json: { code, error: "拒绝访问" } });
      });
      await page.goto(base + "/#accounts");
      const frame = page.frameLocator("#workspace");
      await frame.locator("#accounts li").first().waitFor();
      const src = await page.locator("#workspace").getAttribute("src");
      const send = () => page.evaluate(async () => {
        const child = document.querySelector("#workspace").contentWindow;
        return child.TaskDockRequest.request("api/mock-session", { method: "POST" }).catch(e => e.code);
      });
      await page.evaluate(() => {
        const source = document.querySelector("#workspace").contentWindow;
        const data = { type: "taskdock-session-expired", code: "plugin_session_expired",
          plugin: "automation-workspace", documentAt: source.performance.timeOrigin };
        for (const msg of [
          { source, origin: location.origin, data: { ...data, documentAt: 1 } },
          { source: window, origin: location.origin, data },
          { source, origin: "https://example.invalid", data },
          { source, origin: location.origin, data: { ...data, plugin: "other" } },
          { source, origin: location.origin, data: { ...data, code: "denied" } },
        ]) window.dispatchEvent(new MessageEvent("message", msg));
      });
      assert.equal(await send(), "model_denied");
      await page.waitForTimeout(150);
      assert.equal(loads, 1);
      code = "plugin_session_expired";
      const reloaded = page.waitForEvent("framenavigated", f => f.url().startsWith(base + plugin));
      assert.equal(await send(), code);
      await reloaded;
      await frame.locator("#accounts li").first().waitFor();
      assert.equal(await page.locator("#workspace").getAttribute("src"), src);
      assert.equal(page.url(), base + "/#accounts");
      assert.equal(await frame.locator("html").getAttribute("data-theme"),
        await page.locator("html").getAttribute("data-theme"));
      assert.equal(await send(), code);
      await page.locator(".toast.error", { hasText: "插件会话反复失效" }).waitFor();
      assert.equal(loads, 2);
      assert.equal(writes, 3);
      check("only a matching iframe session error reloads once, no write replay");
    });

    await runScenario(browser, errors, async page => {
      await page.route("**/access/login", route => route.fulfill({ contentType: "text/html", body: "login" }));
      await page.goto(base + "/#accounts");
      await page.frameLocator("#workspace").locator("#accounts li").first().waitFor();
      await page.evaluate(() => {
        const source = document.querySelector("#workspace").contentWindow;
        const data = { type: "taskdock-session-expired", plugin: "automation-workspace",
          documentAt: source.performance.timeOrigin };
        source.TaskDockRequest.setDirtyCheck(() => true);
        window.dispatchEvent(new MessageEvent("message", { origin: location.origin, source,
          data: { ...data, code: "plugin_session_expired" } }));
      });
      await page.locator(".toast.error", { hasText: "有未保存的修改" }).waitFor();
      await page.route("**/api/mock-login", route =>
        route.fulfill({ status: 401, json: { code: "login_required" } }));
      await page.evaluate(() => {
        const child = document.querySelector("#workspace").contentWindow;
        child.TaskDockRequest.setDirtyCheck(() => false);
        void child.TaskDockRequest.request("api/mock-login").catch(() => {});
      });
      await page.waitForURL(base + "/access/login");
      assert.equal(await page.evaluate(() => sessionStorage.getItem("taskdock.return-route")), "#accounts");
      check("draft blocks silent reload and login expiry preserves route");
    });

    // 7. M3 dark mode + narrow viewport overflow check with connection banner and degraded status visible.
    await runScenario(browser, errors, async (page) => {
      await page.goto(base + "/#overview");
      await page.locator("#overview-modules article").first().waitFor();

      await page.evaluate(() => {
        document.documentElement.dataset.theme = "dark";
        const banner = document.querySelector("#connection-banner");
        const msg = document.querySelector("#connection-message");
        msg.textContent = "服务连接异常（连续失败 2 次，20 秒后自动重试）：示例网络错误";
        banner.hidden = false;
        const timelineStatus = document.querySelector("#timeline-status");
        timelineStatus.innerHTML = "<span>任务时间线暂不可用（连续失败 1 次，10 秒后重试）：示例超时</span><button type=\"button\" class=\"section-retry\">重试</button>";
        timelineStatus.hidden = false;
      });

      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: 900 });
        assert.equal(
          await page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
          false,
          `Dark mode width ${width} must not overflow horizontally`,
        );
      }
      check("M3 dark mode banners render without horizontal overflow");
    });

    assert.deepEqual(errors, [], "Browser runtime/CSP errors");
    console.log(`All ${passed.length} resilience UI workflows passed.`);
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
