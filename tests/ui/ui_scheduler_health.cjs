"use strict";
// Run against project/scripts/dev_server.py --demo.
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
    // 1. Normal (idle / running / deferred), stopped, unknown-field, and degraded states render cleanly;
    //    passive plugins never show scheduler badges.
    await runScenario(browser, errors, async (page) => {
      const samplePayload = {
        "miyoushe-sign": {
          scheduler_state: "idle",
          last_outcome: "ok",
          consecutive_errors: 0,
          last_tick_at: "2026-12-12T08:00:00.000Z",
          last_completed_at: "2026-12-12T08:00:00.120Z",
          last_success_at: "2026-12-12T08:00:00.120Z",
          running_since: null,
          last_error_at: null,
          last_error_type: null,
          last_duration_ms: 120,
        },
        "genshin-redeem": {
          scheduler_state: "running",
          last_outcome: "ok",
          consecutive_errors: 0,
          last_tick_at: "2026-12-12T08:00:05.000Z",
          last_completed_at: "2026-12-12T07:59:55.100Z",
          last_success_at: "2026-12-12T07:59:55.100Z",
          running_since: "2026-12-12T08:00:05.000Z",
          last_error_at: null,
          last_error_type: null,
          last_duration_ms: 100,
        },
        "ai-checkin": {
          scheduler_state: "idle",
          last_outcome: "deferred",
          consecutive_errors: 0,
          last_tick_at: "2026-12-12T08:00:10.000Z",
          last_completed_at: "2026-12-12T08:00:10.050Z",
          last_success_at: "2026-12-12T07:30:00.000Z",
          running_since: null,
          last_error_at: null,
          last_error_type: null,
          last_duration_ms: 50,
        },
      };
      let currentPayload = samplePayload;

      await page.route("**/api/modules", async (route) => {
        if (route.request().method() !== "GET") return route.continue();
        const headers = { ...route.request().headers() };
        delete headers["if-none-match"];
        const response = await route.fetch({ headers });
        const data = await response.json();
        const signEntry = data.installed.find((item) => item.id === "miyoushe-sign");
        if (signEntry) {
          signEntry.last_run = {
            at: 1765526400,
            status: "调用完成",
            operation: "check",
          };
        }
        return route.fulfill({ response, json: data });
      });

      await page.route("**/api/scheduler-health", (route) =>
        route.fulfill({ json: currentPayload }),
      );

      await page.goto(base + "/#overview");
      await page.locator('#overview-modules article[data-plugin="miyoushe-sign"] .scheduler-health').waitFor();

      assert.equal(
        await page.locator('#overview-modules article[data-plugin="miyoushe-sign"] .module-meta .scheduler-health').count(),
        1,
      );
      const orderedIds = await page.locator("#overview-modules article[data-plugin]").evaluateAll(
        (els) => els.map((el) => el.dataset.plugin),
      );
      assert.deepEqual(orderedIds.slice(0, 3), ["miyoushe-account", "automation-workspace", "miyoushe-sign"]);

      assert.equal(
        await page.locator('#overview-modules article[data-plugin="miyoushe-sign"] .scheduler-health').getAttribute("data-scheduler-state"),
        "ok",
      );
      assert.match(
        await page.locator('#overview-modules article[data-plugin="miyoushe-sign"] .scheduler-health').textContent(),
        /调度：正常/,
      );
      assert.match(
        await page.locator('#overview-modules article[data-plugin="miyoushe-sign"] .module-last-run').textContent(),
        /调用完成/,
      );
      assert.equal(
        await page.locator('#overview-modules article[data-plugin="genshin-redeem"] .scheduler-health').getAttribute("data-scheduler-state"),
        "running",
      );
      assert.match(
        await page.locator('#overview-modules article[data-plugin="genshin-redeem"] .scheduler-health').textContent(),
        /调度：运行中/,
      );
      assert.equal(
        await page.locator('#overview-modules article[data-plugin="ai-checkin"] .scheduler-health').getAttribute("data-scheduler-state"),
        "deferred",
      );
      assert.match(
        await page.locator('#overview-modules article[data-plugin="ai-checkin"] .scheduler-health').textContent(),
        /调度：延期等待/,
      );

      // Passive plugins must not show scheduler health badges.
      for (const passiveId of ["mail-delivery", "miyoushe-account", "automation-workspace"]) {
        assert.equal(
          await page.locator(`#overview-modules article[data-plugin="${passiveId}"] .scheduler-health`).count(),
          0,
        );
      }

      // Switch ai-checkin to degraded, genshin-redeem to stopped, and miyoushe-sign to malformed/unknown state.
      currentPayload = {
        "miyoushe-sign": {
          scheduler_state: null,
          last_outcome: null,
          consecutive_errors: null,
        },
        "genshin-redeem": {
          scheduler_state: "stopped",
          last_outcome: "ok",
          consecutive_errors: 0,
          last_success_at: "2026-12-12T07:59:55.100Z",
        },
        "ai-checkin": {
          scheduler_state: "degraded",
          last_outcome: "error",
          consecutive_errors: 3,
          last_tick_at: "2026-12-12T08:01:00.000Z",
          last_completed_at: "2026-12-12T08:01:02.100Z",
          last_success_at: "2026-12-12T07:30:00.000Z",
          running_since: null,
          last_error_at: "2026-12-12T08:01:02.100Z",
          last_error_type: "TimeoutError",
          last_duration_ms: 2100,
        },
      };
      await page.waitForFunction(() =>
        document
          .querySelector('#overview-modules article[data-plugin="ai-checkin"] .scheduler-health')
          ?.getAttribute("data-scheduler-state") === "degraded",
      );
      const aiOverviewText = await page
        .locator('#overview-modules article[data-plugin="ai-checkin"] .scheduler-health')
        .textContent();
      assert.match(aiOverviewText, /连续异常 3 次/);
      assert.match(aiOverviewText, /TimeoutError/);
      assert.match(aiOverviewText, /上次成功/);
      assert.deepEqual(
        await page.locator("#overview-modules article[data-plugin]").evaluateAll(
          (els) => els.map((el) => el.dataset.plugin),
        ),
        orderedIds,
      );

      assert.equal(
        await page.locator('#overview-modules article[data-plugin="genshin-redeem"] .scheduler-health').getAttribute("data-scheduler-state"),
        "stopped",
      );
      assert.match(
        await page.locator('#overview-modules article[data-plugin="genshin-redeem"] .scheduler-health').textContent(),
        /调度：已停止/,
      );
      assert.equal(
        await page.locator('#overview-modules article[data-plugin="miyoushe-sign"] .scheduler-health').getAttribute("data-scheduler-state"),
        "unknown",
      );
      assert.match(
        await page.locator('#overview-modules article[data-plugin="miyoushe-sign"] .scheduler-health').textContent(),
        /调度：未知/,
      );

      await page.evaluate(() => {
        location.hash = "#plugins";
      });
      await page.locator('#installed article[data-plugin="ai-checkin"] .scheduler-health').waitFor();
      const aiRow = page.locator('#installed article[data-plugin="ai-checkin"]');
      assert.match(await aiRow.locator(".status-cell").textContent(), /运行中/);
      assert.match(await aiRow.locator(".scheduler-health").textContent(), /连续异常 3 次/);
      assert.match(await aiRow.locator(".scheduler-error-type").textContent(), /TimeoutError/);
      assert.match(
        await page.locator('#installed article[data-plugin="genshin-redeem"] .scheduler-health').textContent(),
        /调度：已停止/,
      );
      assert.equal(
        await page.locator('#installed article[data-plugin="mail-delivery"] .scheduler-health').count(),
        0,
      );
      check("normal/running/deferred/stopped/unknown/degraded states render cleanly without passive false positives");
    });

    // 2. /api/scheduler-health 500 keeps cached health, shows degraded bar, keeps global health ok, and passes dark overflow at 1440/1000/760/390.
    await runScenario(browser, errors, async (page) => {
      let failHealth = false;
      await page.route("**/api/scheduler-health", (route) => {
        if (failHealth) {
          return route.fulfill({ status: 500, json: { error: "健康接口内部错误" } });
        }
        return route.fulfill({
          json: {
            "ai-checkin": {
              scheduler_state: "degraded",
              last_outcome: "error",
              consecutive_errors: 2,
              last_tick_at: "2026-12-12T08:00:00.000Z",
              last_completed_at: "2026-12-12T08:00:01.000Z",
              last_success_at: "2026-12-12T07:45:00.000Z",
              running_since: null,
              last_error_at: "2026-12-12T08:00:01.000Z",
              last_error_type: "RuntimeError",
              last_duration_ms: 1000,
            },
          },
        });
      });

      await page.goto(base + "/#overview");
      await page.locator('#overview-modules article[data-plugin="ai-checkin"] .scheduler-health').waitFor();

      failHealth = true;
      await page.locator("#overview-scheduler-status").waitFor({ state: "visible" });
      assert.match(await page.locator("#overview-scheduler-status").textContent(), /自治调度健康状态暂不可用/);
      assert.match(await page.locator("#overview-scheduler-status").textContent(), /健康接口内部错误/);
      assert.match(
        await page.locator('#overview-modules article[data-plugin="ai-checkin"] .scheduler-health').textContent(),
        /连续异常 2 次/,
      );
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "ok");
      assert.equal(await page.locator("#connection-banner").isVisible(), false);
      assert.equal(await page.locator(".toast.error").count(), 0);

      // M3 dark mode + 1440 / 1000 / 760 / 390 overflow checks while degraded state and banner are visible.
      await page.evaluate(() => {
        document.documentElement.dataset.theme = "dark";
      });
      for (const routeName of ["overview", "plugins"]) {
        await page.evaluate((r) => {
          location.hash = "#" + r;
        }, routeName);
        for (const width of [1440, 1000, 760, 390]) {
          await page.setViewportSize({ width, height: 900 });
          assert.equal(
            await page.evaluate(() => document.documentElement.scrollWidth > innerWidth),
            false,
            `Dark mode ${routeName} width ${width} must not overflow horizontally`,
          );
        }
      }
      await page.setViewportSize({ width: 1440, height: 1000 });
      await page.evaluate(() => {
        location.hash = "#overview";
      });

      failHealth = false;
      await page.locator("#overview-scheduler-status .section-retry").click();
      await page.locator("#overview-scheduler-status").waitFor({ state: "hidden" });
      assert.equal(await page.locator("#plugins-scheduler-status").isVisible(), false);
      check("scheduler-health 500 isolates from global health, preserves cache, passes dark 1440/1000/760/390 overflow, and recovers");
    });

    // 3. /api/scheduler-health 8s timeout triggers AbortController, and subsequent empty `{}` recovery clears stale badges.
    await runScenario(browser, errors, async (page) => {
      await page.clock.install();
      let mode = "initial";
      await page.route("**/api/settings", (route) =>
        route.fulfill({ json: { theme: "light", restore: false, check: false, startup_check: false, auto: false, interval: 60, guard: 10, policies: {} } }),
      );
      await page.route("**/api/installations", (route) =>
        route.fulfill({ json: { job: null, environments: {} } }),
      );
      await page.route("**/api/modules", (route) =>
        route.fulfill({
          json: {
            installed: [
              { id: "ai-checkin", title: "AI 签到", version: "1.5.4", active: true, stopping: false, environment_ready: true },
            ],
            catalog: [],
            catalog_errors: {},
            degraded: false,
            origins: {},
            updates: [],
            pending: [],
          },
        }),
      );
      await page.route("**/api/timeline", (route) =>
        route.fulfill({ json: { at: 1765526400, overdue: 0, errors: [], items: [] } }),
      );
      await page.route("**/api/about", (route) =>
        route.fulfill({ json: { version: "2.8.0", api: 1, repository: "example/repo", releases: [], events: [], last_check: null } }),
      );
      await page.route("**/api/scheduler-health", (route) => {
        if (mode === "hang") {
          return;
        }
        if (mode === "empty") {
          return route.fulfill({ json: {} });
        }
        return route.fulfill({
          json: {
            "ai-checkin": {
              scheduler_state: "idle",
              last_outcome: "ok",
              consecutive_errors: 0,
              last_success_at: "2026-12-12T08:00:00.000Z",
            },
          },
        });
      });

      await page.goto(base + "/#overview");
      await page.locator('#overview-modules article[data-plugin="ai-checkin"] .scheduler-health').waitFor();

      mode = "hang";
      await page.clock.runFor(5000);
      await page.clock.runFor(7500);
      assert.equal(await page.locator("#overview-scheduler-status").isVisible(), false);
      await page.clock.runFor(700);
      await page.locator("#overview-scheduler-status").waitFor({ state: "visible" });
      assert.match(await page.locator("#overview-scheduler-status").textContent(), /请求超时/);
      assert.equal(await page.locator("#runtime-status").getAttribute("data-health"), "ok");
      assert.equal(await page.locator("#connection-banner").isVisible(), false);
      assert.equal(await page.locator(".toast.error").count(), 0);

      // Recover with empty `{}` payload -> degraded banner hides and stale badge is removed.
      mode = "empty";
      await page.locator("#overview-scheduler-status .section-retry").click();
      await page.locator("#overview-scheduler-status").waitFor({ state: "hidden" });
      assert.equal(
        await page.locator('#overview-modules article[data-plugin="ai-checkin"] .scheduler-health').count(),
        0,
      );
      check("scheduler-health 8s timeout isolates cleanly and empty recovery removes stale badges");
    });

    assert.deepEqual(errors, [], "Browser runtime/CSP errors");
    console.log(`All ${passed.length} scheduler health UI workflows passed.`);
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
