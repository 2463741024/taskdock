"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("../output/browser-tools/node_modules/playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8796";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  page.setDefaultTimeout(30000);
  const errors = [], passed = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => {
    if (message.type() === "error" && /Content Security Policy/.test(message.text())) errors.push(message.text());
  });
  const frame = () => page.frameLocator("#workspace");
  const check = name => { passed.push(name); console.log("PASS", name); };
  const nav = platform => page.locator(`[data-route="${platform}/game-notices"]`);
  const lead = () => frame().getByRole("spinbutton", { name: "提前提醒小时数" });
  const checkbox = key => frame().locator(`[name="${key}"]`);
  const rows = () => frame().locator("#games .game-row");
  const showOverview = () => frame().getByRole("button", { name: "概览", exact: true }).click();
  const showSettings = () => frame().getByRole("button", { name: "设置", exact: true }).click();
  const save = async () => {
    await frame().locator("#save").click();
    await frame().locator(".update-toast").filter({ hasText: "设置已保存" }).last().waitFor();
  };
  const switchTo = async (platform, count) => {
    const group = page.locator(`[data-group="${platform}"]`);
    if (!(await nav(platform).isVisible())) await group.locator(".navigation-toggle").click();
    await nav(platform).click();
    await frame().locator(`html[data-platform="${platform}"]`).waitFor();
    await showSettings();
    await rows().first().waitFor();
    assert.equal(await rows().count(), count);
    assert.equal(await nav(platform).getAttribute("aria-current"), "page");
  };
  try {
    await page.goto(base + "/#settings/game-notices");
    await showSettings();
    await rows().first().waitFor();
    assert.equal(await rows().count(), 6);
    assert.equal(await nav("miyoushe").getAttribute("aria-current"), "page");
    assert.equal(await page.locator('[data-setting="game-notices"], #plugin-navigation [data-route="plugin:game-updates"]').count(), 0);
    assert.equal(await frame().locator('input[type="checkbox"]:checked').count(), 0);
    assert.equal(await lead().inputValue(), "48");
    await switchTo("skland", 2);
    assert.deepEqual(await rows().locator("strong").allTextContents(), ["明日方舟", "明日方舟：终末地"]);
    assert.equal(await frame().locator('input[type="checkbox"]:checked').count(), 0);
    check("legacy settings link redirects and each submenu shows only its own games");

    await checkbox("endfield").check();
    await lead().fill("169");
    assert.equal(await lead().evaluate(el => el.validity.rangeOverflow), true);
    await frame().locator("#save").click();
    assert.equal(await frame().locator(".update-toast").count(), 0);
    await lead().fill("24");
    await save();
    await switchTo("miyoushe", 6);
    assert.deepEqual(
      await rows().locator("strong").allTextContents(),
      ["原神", "崩坏：星穹铁道", "绝区零", "崩坏3", "崩坏学园2", "未定事件簿"],
    );
    assert.equal(await lead().inputValue(), "24");
    await checkbox("hk4e").check();
    await checkbox("bh3").check();
    await showOverview();
    await frame().locator("#sync").click();
    await frame().locator(".update-toast").filter({ hasText: "请先保存" }).waitFor();
    await showSettings();
    await save();
    await page.reload();
    await showSettings();
    await frame().locator('[name="hk4e"]:checked').waitFor();
    assert.equal(await checkbox("hkrpg").isChecked(), false);
    assert.equal(await checkbox("email").isChecked(), false);
    assert.equal(await lead().inputValue(), "24");
    await switchTo("skland", 2);
    assert.equal(await checkbox("endfield").isChecked(), true);
    check("defaults, input validation, independent saves and shared hours survive reload");

    await checkbox("arknights").check();
    page.once("dialog", dialog => dialog.dismiss());
    await nav("miyoushe").click();
    await page.waitForFunction(() => location.hash === "#skland/game-notices");
    assert.equal(await checkbox("arknights").isChecked(), true);
    page.once("dialog", dialog => dialog.accept());
    await switchTo("miyoushe", 6);
    await switchTo("skland", 2);
    assert.equal(await checkbox("arknights").isChecked(), false);
    check("leaving an unsaved platform can be cancelled or confirmed");

    await switchTo("miyoushe", 6);
    await showOverview();
    await frame().locator("#sync:enabled").waitFor();
    await frame().locator("#sync").click();
    await frame().locator(".update-toast").filter({ hasText: "公告检查完成" }).waitFor();
    assert.equal(await frame().locator("#releases article").count(), 2);
    await frame().locator("#filter").selectOption("hk4e");
    assert.equal(await frame().locator("#releases article").count(), 1);
    await frame().locator(".update-title").click();
    await frame().locator("#announcement[open]").waitFor();
    assert.match(await frame().locator("#announcement-body").innerText(), /演示公告/);
    assert.match(await frame().locator("#official-link").getAttribute("href"), /^https:/);
    await frame().locator("#close-announcement").click();
    check("platform announcement check, schedule filter and announcement dialog work");

    await showSettings();
    await checkbox("email").check();
    await checkbox("bh3").uncheck();
    await save();
    await showOverview();
    await frame().locator("#filter").selectOption("");
    assert.equal(await frame().locator("#releases article").count(), 1);
    await switchTo("skland", 2);
    assert.equal(await checkbox("email").isChecked(), true);
    await checkbox("email").uncheck();
    await save();
    check("only enabled games appear in schedules and email is shared");

    for (const [platform, count] of [["miyoushe", 6], ["skland", 2]]) {
      if (platform !== "skland" || new URL(page.url()).hash !== "#skland/game-notices") await switchTo(platform, count);
      for (const theme of ["light", "dark"]) {
        await page.emulateMedia({ colorScheme: theme });
        for (const width of [1440, 760, 390]) {
          await page.setViewportSize({ width, height: 1000 });
          await frame().locator(`html[data-theme="${theme}"]`).waitFor();
          assert.equal(await page.locator("html").evaluate(el => el.scrollWidth <= innerWidth + 1), true);
          assert.equal(await frame().locator("html").evaluate(el => el.scrollWidth <= innerWidth + 1), true);
          const dir = process.env.TASKDOCK_UI_TEST_OUTPUT || path.resolve(__dirname, "../output");
          fs.mkdirSync(dir, { recursive: true });
          await page.screenshot({ path: path.join(dir, `game-updates-${platform}-${theme}-${width}.png`), fullPage: true });
        }
      }
    }
    check("twelve platform, theme and viewport layouts with no horizontal overflow");

    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.goto(base + "/#plugins");
    const row = page.locator("#installed article").filter({ has: page.locator("h3", { hasText: "游戏版本提醒" }) });
    await row.getByRole("button", { name: "游戏版本提醒详情" }).click();
    await page.locator("#plugin-dialog").getByRole("button", { name: "打开", exact: true }).click();
    await frame().locator('html[data-platform="miyoushe"]').waitFor();
    assert.equal(await page.locator("#plugin-dialog").isVisible(), false);
    await page.goto(base + "/#plugins");
    await row.getByRole("button", { name: "停止", exact: true }).click();
    await page.locator('#confirmation button[value="confirm"]').click();
    await page.locator('#installed article[data-plugin="game-updates"][data-status="stopped"]').waitFor({state: "attached"});
    await page.goto(base + "/#settings/game-notices");
    await page.locator('[data-setting="general"][aria-selected="true"]').waitFor();
    assert.equal(await nav("miyoushe").count() + await nav("skland").count(), 0);
    check("plugin manager opens the new submenu; stopping removes both links and the old one falls back");
    assert.deepEqual(errors, []);
    console.log(JSON.stringify({ passed, errors }, null, 2));
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
