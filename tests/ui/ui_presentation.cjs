"use strict";
// Presentation fixtures only; run against the isolated --demo server.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8772";
  const output = process.env.TASKDOCK_UI_TEST_OUTPUT || path.resolve(__dirname, "../output");
  fs.mkdirSync(output, { recursive: true });
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  let populated = true;
  let aiEnabled = true;
  let detailed = true;
  let about;
  let paused = false;
  let retryRequest;
  const retry = { id: "test-update", source: "local", version: "1.1.0", sha256: "a".repeat(64), action: "install" };
  const sampleAt = Date.parse("2026-11-28T06:51:17+08:00") / 1000;
  await page.route("**/m/automation-workspace/api/status", async route => {
    const response = await route.fetch();
    const state = await response.json();
    state.features["ai-checkin"] = aiEnabled;
    state.report = populated ? [
      ["demo", "community", "演示账号 · 社区", "成功", "打卡成功"],
      ["demo", "game", "演示账号 · 游戏角色", "失败", "需要人工验证"],
      ["demo", "other", "演示账号 · 其他角色", "跳过", "暂无活动"],
    ] : [];
    state.accounts = [{uid: "10000", note: "主号", source: "cookie"}];
    state.report_items = detailed ? (populated ? [
      {account_id: "10000", account_name: "主号", game: "米游社", at: sampleAt, status: "成功", detail: "打卡成功"},
      {account_id: "10000", account_name: "主号", game: "原神", at: sampleAt + 10, status: "失败", detail: "需要人工验证"},
      {account_id: "20000", account_name: "四十字备注用于检查窄屏换行四十字备注用于检查窄屏换行四十字备注用于检查窄屏换行测试", game: "崩坏：星穹铁道", at: null, status: "跳过", detail: "暂无活动"},
    ] : []) : null;
    state.activity = populated ? [[1700000100, "签到完成 · 1 项成功"], [1700000000, "签到失败 · 需要人工验证"]] : [];
    await route.fulfill({ response, json: state });
  });
  await page.route("**/api/modules", async route => {
    if (route.request().method() === "POST" && paused) {
      retryRequest = route.request().postDataJSON();
      paused = false;
      return route.fulfill({ status: 202, json: { job: "retry-fixture" } });
    }
    const response = await route.fetch();
    const state = await response.json();
    if (paused) {
      state.pending.push({ ...retry, title: "演示插件", paused: true,
        reason: `更新失败，已暂停：${"long-error-detail".repeat(20)}` });
    }
    state.installed.forEach((item, index) => {
      item.last_run = index === 0 ? { at: 1700000100, status: "调用完成", operation: "check" } : null;
    });
    await route.fulfill({ response, json: state });
  });
  await page.route("**/api/installations", async route => {
    if (!retryRequest) return route.continue();
    await route.fulfill({ json: { job: {
      id: "retry-fixture", module: retry.id, version: retry.version, phase: "任务已完成",
      state: "succeeded", result: { ok: true }, logs: [],
    } } });
  });
  await page.route("**/api/about", async route => {
    const response = await route.fetch();
    const state = await response.json();
    about = { version: state.version, releases: state.releases };
    state.events = [
      {at: sampleAt, module: "miyoushe-captcha", status: "成功", detail: "联动启动"},
      {at: sampleAt + 10, module: "very-long-plugin-identifier", status: "失败", detail: "外部服务暂时不可用，请稍后重试"},
    ];
    await route.fulfill({response, json: state});
  });
  const go = async route => {
    await page.evaluate(hash => { location.hash = hash; }, route);
    await page.waitForTimeout(250);
  };
  try {
    await page.goto(base + "/#about");
    await page.locator(".framework-release").first().waitFor();
    assert.ok(about.releases.length > 1);
    assert.equal(about.releases[0].version, about.version);
    assert.equal(await page.locator(".framework-release").count(), about.releases.length);
    assert.ok((await page.locator(".framework-release").first().innerText()).includes(`${about.version} · 当前版本`));
    assert.ok((await page.locator(".framework-release").last().innerText()).includes(about.releases.at(-1).version));
    assert.equal(await page.locator("#about-events .event").count(), 0);
    await go("overview");
    assert.equal(await page.locator(".module-last-run").count(), 1);
    const event = page.locator("#overview-events .event").first();
    assert.equal(await event.locator(".event-module").innerText(), "米游社人机验证");
    assert.equal(await event.locator(".event-message").innerText(), "联动启动");
    assert.equal(await event.locator(":scope > .event-result").innerText(), "成功");
    assert.equal(await event.locator(".event-result").evaluate(el => getComputedStyle(el).whiteSpace), "nowrap");
    await go("stats");
    const frame = page.frameLocator("#workspace");
    const rows = frame.locator("#today-report .report-row");
    const headings = frame.locator("#today-report .report-heading");
    await frame.locator("main.stats-layout").waitFor();
    await rows.first().waitFor();
    assert.equal(await rows.count(), 3);
    assert.deepEqual(await frame.locator("#stats-summary strong").allTextContents(), ["1", "1", "1", "0"]);
    assert.match(await headings.first().innerText(), /^\d{2}:\d{2}:\d{2} - 主号 - 米游社$/);
    assert.equal(await rows.first().locator(".report-detail").count(), 0);
    assert.match(await rows.nth(1).innerText(), /需要人工验证/);
    assert.match(await headings.nth(2).innerText(), /^时间未知 - /);
    assert.equal(await rows.first().evaluate(row =>
      row.children[0].classList.contains("report-heading") && row.children[1].classList.contains("result-badge")), true);
    await frame.locator('[data-stats-tab="trends"]').click();
    assert.equal(await frame.locator('[data-stats-view="today"]').isVisible(), false);
    assert.equal(await frame.locator('[data-stats-view="trends"]:visible').count(), 2);
    await frame.locator('[data-stats-tab="logs"]').click();
    await frame.locator("#log-search").fill("人工验证");
    assert.equal(await frame.locator("#activity li:visible").count(), 1);
    await frame.locator("#log-search").fill("no-match");
    assert.equal(await frame.locator("#activity-empty").innerText(), "没有匹配的日志");
    await frame.locator("#log-search").fill("");
    const child = page.frames().find(child => child.url().includes("/m/automation-workspace/"));
    detailed = false;
    await child.evaluate(() => refresh());
    assert.match(await headings.first().innerText(), /^时间未知 - 账号 demo - 米游社$/);
    detailed = true;
    populated = false;
    await child.evaluate(() => refresh());
    assert.equal(await frame.locator("#activity-empty").innerText(), "暂无运行日志");
    await frame.locator('[data-stats-tab="today"]').click();
    assert.equal(await frame.locator("#today-report").innerText(), "还没有签到记录");
    populated = true;
    await child.evaluate(() => refresh());
    aiEnabled = false;
    await child.evaluate(() => refresh());
    await frame.locator('[data-stats-tab="trends"]').click();
    assert.equal(await frame.locator('[data-stats-view="trends"]:visible').count(), 1);
    aiEnabled = true;
    await child.evaluate(() => refresh());
    const retryButton = page.locator("#pending").getByRole("button", { name: "重试更新" });
    for (const theme of ["light", "dark"]) {
      await go("settings/general");
      await page.locator('#settings [name="theme"]').selectOption(theme);
      await go("stats");
      for (const width of [1440, 1024, 760, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        for (const view of ["today", "trends", "logs"]) {
          await frame.locator(`[data-stats-tab="${view}"]`).click();
          assert.equal(await child.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, `${theme} ${width} ${view}`);
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
          if (view === "today") {
            assert.equal(await rows.evaluateAll(rows => rows.every(row => {
              const badge = row.querySelector(".result-badge").getBoundingClientRect();
              const heading = row.querySelector(".report-heading").getBoundingClientRect();
              return Math.abs(row.getBoundingClientRect().right - badge.right) < 2 &&
                heading.right < badge.left;
            })), true);
          }
          await page.screenshot({ path: path.join(output, `stats-${theme}-${width}-${view}.png`), fullPage: true });
        }
      }
      for (const width of [1440, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        for (const route of ["about", "overview"]) {
          await go(route);
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
          if (route === "overview") {
            assert.equal(await page.locator("#overview-events .event").evaluateAll(rows => rows.every(row => {
              const result = row.querySelector(".event-result");
              const bounds = result.getBoundingClientRect();
              const body = row.querySelector(".event-body").getBoundingClientRect();
              const range = document.createRange();
              range.selectNodeContents(result);
              return Math.abs(row.getBoundingClientRect().right - bounds.right) < 2 &&
                body.right < bounds.left && range.getClientRects().length === 1;
            })), true);
          }
          await page.screenshot({ path: path.join(output, `${route}-${theme}-${width}.png`), fullPage: true });
        }
      }
      paused = true;
      await page.goto(base + "/#plugins");
      await retryButton.waitFor();
      for (const width of [1440, 1024, 760, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
        assert.equal(await page.locator(".pending-row").evaluate(row => {
          const bounds = row.getBoundingClientRect();
          const [retry, cancel] = [...row.querySelectorAll("button")].map(el => el.getBoundingClientRect());
          return retry.left >= bounds.left && cancel.right <= bounds.right &&
            retry.top === cancel.top && retry.right < cancel.left;
        }), true, `pending ${theme} ${width}`);
      }
    }
    await retryButton.click();
    await page.locator("#notifications").getByText("操作已完成").waitFor();
    assert.deepEqual(retryRequest, { ...retry, background: true });
    await retryButton.waitFor({ state: "hidden" });
    assert.deepEqual(errors, []);
    console.log("PASS release notes, last run, three stats tabs, search, empty states, paused update retry and 40 responsive theme/view checks");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
