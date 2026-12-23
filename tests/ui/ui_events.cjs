"use strict";
// Use scripts/dev_server.py --demo --demo-events only; data is synthetic and SMTP is unset.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "../output/browser-tools/node_modules/playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8786";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const output = path.resolve(__dirname, "../output");
  fs.mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
  page.setDefaultTimeout(15000);
  const errors = [], passed = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => {
    if (message.type() === "error" && /Content Security Policy/.test(message.text())) errors.push(message.text());
  });
  const check = name => { passed.push(name); console.log("PASS", name); };
  const frame = () => page.frameLocator("#workspace");
  const showDaily = () => frame().getByRole("button", { name: "日常", exact: true }).click();
  const showSettings = () => frame().getByRole("button", { name: "设置", exact: true }).click();
  const refreshFrame = async () => {
    await page.goto(base + "/#plugin:genshin-events");
    await frame().locator("#events .event-entry").first().waitFor();
  };
  const toast = text => frame().locator(".event-toast").filter({ hasText: text }).last().waitFor();
  try {
    await refreshFrame();
    assert.equal(await page.locator('[data-route="plugin:genshin-events"]').count(), 1);
    assert.equal(await frame().locator("#events .event-entry").count(), 6);
    assert.match(await frame().locator("#notices").innerText(), /暂无通知/);
    await showSettings();
    assert.equal(await frame().locator('[name="gacha"]').isChecked(), false);
    assert.equal(await frame().locator('[name="community"]').isChecked(), false);
    check("independent navigation, first-sync baseline, default categories and uncertain dates");

    assert.match(await frame().locator("#settings").innerText(), /09:00、18:00/);
    assert.equal(await frame().getByRole("checkbox", { name: "发送提醒邮件", exact: true }).isChecked(), false);
    await showDaily();
    await frame().getByRole("button", { name: /风之旅/ }).click();
    const announcement = frame().locator("#announcement-dialog[open]");
    await announcement.locator("#announcement-body").filter({ hasText: "活动时间" }).waitFor();
    assert.equal(await announcement.getByRole("link", { name: "原神官网新闻" }).getAttribute("href"),
      "https://ys.mihoyo.com/main/news");
    await announcement.getByRole("button", { name: "关闭" }).click();
    await announcement.waitFor({ state: "hidden" });
    assert.match(await frame().locator('#events a').first().getAttribute("href"), /^https:\/\/www\.miyoushe\.com\/ys\/article\//);
    check("fixed schedule label, cached official announcement and linked official source");

    await frame().getByRole("button", { name: "同步", exact: true }).click();
    await toast("活动同步完成");
    assert.equal(await frame().locator("#events .event-entry").count(), 7);
    assert.equal(await frame().locator("#notices .event-notice").count(), 1);
    assert.equal(await frame().locator("#events img").count(), 0);
    await frame().getByRole("button", { name: "同步", exact: true }).click();
    await toast("活动同步完成");
    assert.equal(await frame().locator("#notices .event-notice").count(), 1);
    check("real sync button and completion feedback, persistent deduplication and escaped titles");

    await frame().locator("#category").selectOption("web");
    assert.equal(await frame().locator("#events .event-entry").count(), 1);
    await frame().locator("#category").selectOption("");
    await frame().locator("#phase").selectOption("upcoming");
    assert.equal(await frame().locator("#events .event-entry").count(), 1);
    await frame().locator("#phase").selectOption("open");
    await frame().locator("#search").fill("不存在");
    assert.match(await frame().locator("#events").innerText(), /暂无符合/);
    await frame().locator("#search").fill("");
    check("category, phase, search and empty states");

    await frame().locator("#phase").selectOption("version");
    assert.equal(await frame().locator("#events .event-entry").count(), 2);
    assert.match(await frame().locator("#events").innerText(), /7\.2版本期间持续开放/);
    assert.match(await frame().locator("#events").innerText(), /7\.2版本更新后至7\.x版本结束前/);
    await frame().locator("#phase").selectOption("permanent");
    assert.equal(await frame().locator("#events .event-entry").count(), 1);
    assert.match(await frame().locator("#events").innerText(), /7\.0版本更新后永久开放/);
    await frame().locator("#phase").selectOption("unknown");
    assert.equal(await frame().locator("#events .event-entry").count(), 2);
    await frame().locator("#phase").selectOption("open");
    check("version-period, cross-version and permanent text with distinct status filters");

    await showSettings();
    await frame().locator('[name="web"]').uncheck();
    await frame().locator('[name="end_hours"]').fill("48");
    await frame().getByRole("button", { name: "保存设置", exact: true }).click();
    await toast("活动通知设置已保存");
    await showDaily();
    await refreshFrame();
    await showSettings();
    assert.equal(await frame().locator('[name="web"]').isChecked(), false);
    assert.equal(await frame().locator('[name="end_hours"]').inputValue(), "48");
    assert.equal(await frame().locator("#events .event-entry").count(), 6);
    await frame().locator('[name="web"]').check();
    await frame().getByRole("button", { name: "保存设置", exact: true }).click();
    await toast("活动通知设置已保存");
    check("real settings save, reload persistence and category visibility");

    await page.route("**/m/genshin-events/api/settings", route => route.fulfill({
      status: 400, contentType: "application/json", body: JSON.stringify({ error: "验收：保存失败" }),
    }));
    await frame().locator('[name="end_hours"]').fill("36");
    await frame().getByRole("button", { name: "保存设置", exact: true }).click();
    await toast("验收：保存失败");
    assert.equal(await frame().locator('[name="end_hours"]').inputValue(), "36");
    assert.equal(await frame().getByRole("button", { name: "保存设置", exact: true }).isEnabled(), true);
    await page.unroute("**/m/genshin-events/api/settings");
    await frame().getByRole("button", { name: "保存设置", exact: true }).click();
    await toast("活动通知设置已保存");
    check("save-failure feedback, input retention and retry");

    await showDaily();
    await frame().locator("#notifications").evaluate(node => node.replaceChildren());
    await frame().locator("html").evaluate(() => window.scrollTo(0, 0));
    await page.evaluate(() => window.scrollTo(0, 0));
    for (const theme of ["light", "dark"]) for (const width of [1440, 760, 390]) {
      await page.setViewportSize({ width, height: 1080 });
      await page.evaluate(theme => { settings.theme = theme; applyTheme(); }, theme);
      await frame().locator("html[data-theme=" + theme + "]").waitFor();
      await frame().locator("html").evaluate(() => window.scrollTo(0, 0));
      assert.equal(await frame().locator(".events-summary").isVisible(), true);
      const overflow = await frame().locator("html").evaluate(root => root.scrollWidth > innerWidth + 1);
      assert.equal(overflow, false, `${theme} ${width} iframe overflow`);
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false);
      await page.screenshot({ path: path.join(output, `events-${theme}-${width}.png`), fullPage: true });
    }
    check("light/dark themes and 1440/760/390px overflow checks");

    await page.setViewportSize({ width: 1440, height: 1080 });
    await page.evaluate(() => { location.hash = "plugins"; });
    const installed = page.locator("#installed article").filter({
      has: page.locator("h3", { hasText: "原神活动通知" }),
    });
    await installed.getByRole("button", { name: "停止", exact: true }).click();
    await page.locator("#confirmation[open]").waitFor();
    await page.locator('#confirmation button[value="confirm"]').click();
    await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
    assert.equal(await page.locator('[data-route="plugin:genshin-events"]').count(), 0);
    await installed.getByRole("button", { name: "启用", exact: true }).click();
    await page.locator("#confirmation[open]").waitFor();
    await page.locator('#confirmation button[value="confirm"]').click();
    await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
    await page.locator('[data-route="plugin:genshin-events"]').click();
    await frame().locator("#events .event-entry").first().waitFor();
    assert.equal(await frame().locator("#notices .event-notice").count(), 1);
    await showSettings();
    assert.equal(await frame().locator('[name="end_hours"]').inputValue(), "36");
    check("real stop/start, synchronized menu visibility and preserved records");

    assert.deepEqual(errors, []);
    fs.writeFileSync(path.join(output, "events-result.json"), JSON.stringify({ passed, errors }, null, 2));
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
