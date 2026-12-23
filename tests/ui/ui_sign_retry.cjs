"use strict";
// Local fixtures only; never target NAS or real accounts.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "../output/browser-tools/node_modules/playwright");

async function main() {
  const base = process.argv[2] || "http://127.0.0.1:8796";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({channel: "msedge", headless: true});
  const page = await browser.newPage({viewport: {width: 1440, height: 1080}});
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const next = new Date();
  next.setHours(22, 0, 0, 0);
  const retryAt = Math.floor(next.getTime() / 1000);
  const frame = page.frameLocator("#workspace");
  try {
    await page.route("**/m/skland-sign/api/status", async route => {
      const response = await route.fetch();
      const data = await response.json();
      data.retry_at = data.next_at = retryAt;
      data.results = [{day: "2026-11-30", game: "arknights", at: retryAt - 21600,
        label: "演示博士", state: "failed", detail: "连接尚未建立", mail: ""}];
      await route.fulfill({response, json: data});
    });
    await page.route("**/m/automation-workspace/api/credit", async route => {
      const response = await route.fetch();
      const data = await response.json();
      data.accounts = [{id: 1, provider: "minimax", variant: "default", uid: "test",
        name: "演示AI账号", autoEnabled: true, canClaim: true, status: "active", nextRunAt: retryAt * 1000}];
      data.daily.items = [{id: 1, journalStatus: "retryable", message: "连接尚未建立", amount: null}];
      await route.fulfill({response, json: data});
    });
    for (const [route, selector] of [["plugin:skland-sign", "#next"], ["ai", "#credit-accounts"]]) {
      await page.goto(base + "/#" + route);
      await frame.locator(selector).filter({hasText: "失败重试"}).waitFor();
      if (route === "ai") {
        assert.match(await frame.locator(selector).innerText(), /失败/);
        assert.doesNotMatch(await frame.locator(selector).innerText(), /retryable|undefined/);
      }
      for (const theme of ["light", "dark"]) {
        await page.evaluate(theme => { document.documentElement.dataset.theme = theme; syncFrame(); }, theme);
        for (const width of [1440, 390]) {
          await page.setViewportSize({width, height: 1080});
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
          assert.equal(await frame.locator("html").evaluate(el => el.scrollWidth > innerWidth), false);
          await page.screenshot({path: path.resolve(__dirname, `../output/retry-${route.replace(":", "-")}-${theme}-${width}.png`), fullPage: true});
        }
      }
      console.log("PASS", route, "retry label, failure state and four responsive layouts");
    }
    assert.deepEqual(errors, []);
    console.log("PASS no browser script errors");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
