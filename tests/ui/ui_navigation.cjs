"use strict";
// Isolated preview only: --demo --demo-new-modules.
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "../output/browser-tools/node_modules/playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8792";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const group = id => page.locator(`.navigation-group[data-group="${id}"]`);
  const toggle = id => group(id).locator(".navigation-toggle");
  const idle = () => page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
  try {
    await page.goto(base + "/#overview");
    await toggle("skland").waitFor();
    for (const id of ["miyoushe", "skland"]) {
      assert.equal(await toggle(id).getAttribute("aria-expanded"), "false");
      await toggle(id).click();
      assert.equal(await toggle(id).getAttribute("aria-expanded"), "true");
      assert.equal(await group(id).locator(".navigation-children").isVisible(), true);
      if (id === "miyoushe") {
        assert.deepEqual(
          await group(id).locator(".navigation-children button").allTextContents(),
          ["账号管理", "统计与日志", "社区及各游戏签到", "原神兑换码"],
        );
        assert.equal(await page.locator('#navigation > [data-route="stats"]').count(), 0);
      }
      await toggle(id).click();
      assert.equal(await group(id).locator(".navigation-children").isVisible(), false);
    }
    await page.goto(base + "/#plugins");
    const search = page.locator("#plugin-search");
    await search.waitFor();
    await page.keyboard.press("/");
    assert.ok(await search.evaluate(el => el === document.activeElement));
    await page.keyboard.press("/");
    assert.equal(await search.inputValue(), "/");
    await search.fill("不存在的插件");
    await page.locator("#update-filter").click();
    await page.locator("#plugin-status-filter").selectOption("running");
    await page.locator("#installed-empty").getByRole("button", { name: "清空筛选" }).click();
    assert.equal(await search.inputValue(), "");
    assert.equal(await page.locator("#update-filter").getAttribute("aria-pressed"), "false");
    assert.equal(await page.locator("#plugin-status-filter").inputValue(), "");
    assert.equal(await page.locator("#installed article[hidden]").count(), 0);

    await page.goto(base + "/#overview");
    const tile = page.locator('#overview-modules [data-plugin="skland-account"]');
    await tile.locator(".module-lifecycle").waitFor();
    await tile.getByRole("button", { name: "打开" }).click();
    await page.waitForURL("**/#plugin:skland-account");
    await page.frameLocator("#workspace").locator("#import").waitFor();
    assert.equal(await toggle("skland").getAttribute("aria-expanded"), "true");
    assert.equal(await page.locator('[data-route="plugin:skland-account"]').getAttribute("aria-current"), "page");
    await toggle("skland").click();
    await page.evaluate(() => { lastSignature = null; return refresh(); });
    assert.equal(await toggle("skland").getAttribute("aria-expanded"), "false");
    await page.evaluate(() => { location.hash = "game"; });
    await page.locator('[data-route="accounts"][aria-current="page"]').waitFor();
    assert.equal(await toggle("miyoushe").getAttribute("aria-expanded"), "true");
    console.log("PASS collapse, expand, direct route, current highlight and refresh stability");

    // Exercise new platform metadata without changing any packaged plugin.
    await page.route("**/api/modules", async route => {
      const response = await route.fetch();
      const data = await response.json();
      data.installed.find(item => item.id === "webpage-monitor").navigation =
        { group: "custom-platform", group_title: "自定义平台" };
      await route.fulfill({ response, json: data });
    });
    await page.evaluate(() => refresh());
    await toggle("custom-platform").waitFor();
    assert.equal(await page.locator('#plugin-navigation [data-route="plugin:webpage-monitor"]').count(), 0);
    await toggle("custom-platform").click();
    await group("custom-platform").locator('[data-route="plugin:webpage-monitor"]').click();
    assert.equal(await toggle("custom-platform").getAttribute("aria-expanded"), "true");
    await page.unroute("**/api/modules");
    await page.evaluate(() => refresh());
    assert.equal(await group("custom-platform").count(), 0);
    assert.equal(await page.locator('#plugin-navigation [data-route="plugin:webpage-monitor"]').count(), 1);
    console.log("PASS custom platform metadata and ungrouped legacy compatibility");

    await page.goto(base + "/#plugins");
    const account = page.locator("#installed article").filter({ has: page.locator("h3", { hasText: "森空岛账号" }) });
    await account.getByRole("button", { name: "停止", exact: true }).click();
    await page.locator('#confirmation[open] button[value="confirm"]').click();
    await idle();
    assert.equal(await group("skland").count(), 0);
    const sign = page.locator("#installed article").filter({ has: page.locator("h3", { hasText: "森空岛签到" }) });
    await sign.getByRole("button", { name: "启用", exact: true }).click();
    await page.locator('#confirmation[open] button[value="confirm"]').click();
    await idle();
    assert.equal(await group("skland").count(), 1);
    assert.equal(await group("skland").locator("[data-route]").count(), 2);
    console.log("PASS real dependency stop/start removes empty group and restores children");

    for (const theme of ["light", "dark"]) {
      for (const width of [1440, 760, 390]) {
        await page.setViewportSize({ width, height: 1080 });
        await page.evaluate(theme => {
          document.documentElement.dataset.theme = theme;
          document.querySelectorAll(".navigation-group").forEach(group => setNavigationExpanded(group, true));
        }, theme);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), true);
        for (const el of await page.locator(".navigation-children button").all()) {
          assert.equal(await el.evaluate(el => el.scrollWidth <= el.clientWidth + 1), true);
        }
        await page.screenshot({ path: path.resolve(__dirname, `../output/navigation-${theme}-${width}.png`), fullPage: true });
      }
    }
    assert.deepEqual(errors, []);
    console.log("PASS six expanded theme/viewport layouts without overflow or script errors");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
