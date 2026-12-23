"use strict";
// Run against scripts/dev_server.py --demo --demo-new-modules; never target NAS.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "../output/browser-tools/node_modules/playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8790";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const output = process.env.TASKDOCK_UI_TEST_OUTPUT || path.resolve(__dirname, "../output");
  fs.mkdirSync(output, {recursive: true});
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1080 } });
  page.setDefaultTimeout(15000);
  const passed = [], errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => {
    if (message.type() === "error" && /Content Security Policy/.test(message.text())) errors.push(message.text());
  });
  const check = name => { passed.push(name); console.log("PASS", name); };
  const frame = () => page.frameLocator("#workspace");
  const signView = name => frame().getByRole("button", { name, exact: true }).click();
  const open = async (id, selector) => {
    await page.goto(base + "/#plugin:" + id);
    await frame().locator(selector).first().waitFor();
  };
  const toast = text => frame().locator(".toast").filter({ hasText: text }).last().waitFor();
  try {
    await page.goto(base + "/#game");
    await frame().locator('[name="sign_jitter_minutes"]').waitFor();
    await page.waitForFunction(() => document.querySelector("#workspace")?.contentDocument
      ?.querySelector('[name="sign_jitter_minutes"]')?.value === "30");
    await frame().locator('[name="sign_jitter_minutes"]').fill("120");
    await frame().locator('#settings button[type="submit"]').click();
    await frame().locator("#status").filter({ hasText: "设置已保存" }).waitFor();
    await page.reload();
    await frame().locator('[name="sign_jitter_minutes"][max="120"]').waitFor();
    await page.waitForFunction(() => document.querySelector("#workspace")?.contentDocument
      ?.querySelector('[name="sign_jitter_minutes"]')?.value === "120");
    assert.equal(await frame().locator('[name="sign_jitter_minutes"]').inputValue(), "120");
    await frame().locator('[name="sign_jitter_minutes"]').fill("0");
    await frame().locator('#settings button[type="submit"]').click();
    await frame().locator("#status").filter({ hasText: "设置已保存" }).waitFor();
    await page.reload();
    await frame().locator('[name="sign_jitter_minutes"]').waitFor();
    await page.waitForFunction(() => document.querySelector("#workspace")?.contentDocument
      ?.querySelector('[name="sign_jitter_minutes"]')?.value === "0");
    assert.equal(await frame().locator('[name="sign_jitter_minutes"]').inputValue(), "0");
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 1080 });
      assert.equal(await frame().locator("html").evaluate(node => node.scrollWidth <= innerWidth + 1), true);
      await page.screenshot({ path: path.join(output, `jitter-miyoushe-${width}.png`), fullPage: true });
    }
    await page.setViewportSize({ width: 1440, height: 1080 });
    check("miyoushe jitter setting, 120-minute range, zero disable, reload persistence and responsive form");

    await open("skland-account", "#import");
    await frame().locator("#token-guide summary").click();
    assert.equal(await frame().locator("#token-guide").getAttribute("open"), "");
    assert.equal(await frame().locator('#token-guide a[target="_blank"][rel="noopener noreferrer"]').count(), 2);
    assert.match(await frame().locator("#token-guide").innerText(), /data\.content/);
    await frame().locator("#token-guide summary").click();
    assert.equal(await page.locator('[data-route="plugin:skland-account"]').count(), 1);
    assert.equal(await page.locator('[data-route="plugin:skland-sign"]').count(), 1);
    assert.equal(await page.locator('[data-route="plugin:webpage-monitor"]').count(), 1);
    await frame().locator('#import [name="token"]').fill("synthetic-demo-token");
    await frame().locator('#import [name="note"]').fill("演示主号");
    await frame().getByRole("button", { name: "导入账号", exact: true }).click();
    await toast("账号已保存");
    await frame().locator("#accounts article").filter({ hasText: "演示主号" }).waitFor();
    assert.equal(await frame().locator('#import [name="token"]').inputValue(), "");
    assert.match(await frame().locator("#accounts").innerText(), /演示主号/);
    assert.match(await frame().locator("#accounts").innerText(), /明日方舟：终末地/);
    check("account import, encrypted-owner UI and all independent navigation entries");

    await frame().getByRole("button", { name: "备注", exact: true }).click();
    await frame().locator('#note-form [name="note"]').fill("主号 · 测试备注");
    await frame().locator('#note-form button[type="submit"]').click();
    await toast("备注已保存");
    await frame().getByRole("button", { name: "刷新角色", exact: true }).click();
    await toast("账号与角色已刷新");
    await open("skland-account", "#accounts article");
    assert.match(await frame().locator("#accounts").innerText(), /主号 · 测试备注/);
    await frame().locator('#import [name="token"]').fill("synthetic-demo-token");
    await frame().getByRole("button", { name: "导入账号", exact: true }).click();
    await toast("账号已保存");
    await frame().locator("#accounts article").filter({ hasText: "主号 · 测试备注" }).waitFor();
    check("note dialog, refresh button, visible feedback and reload persistence");

    await open("skland-sign", "#next");
    await signView("设置");
    await page.waitForFunction(() => document.querySelector("#workspace")?.contentDocument
      ?.querySelector('[name="jitter_minutes"]')?.value === "30");
    assert.equal(await frame().locator('[name="auto"]').isChecked(), false);
    assert.equal(await frame().locator('[name="email"]').isChecked(), false);
    assert.equal(await frame().locator('[name="jitter_minutes"]').inputValue(), "30");
    await signView("日常");
    await frame().getByRole("button", { name: "签到", exact: true }).click();
    await toast("签到任务已结束");
    await frame().locator("#results").filter({ hasText: "折金票 ×3" }).waitFor();
    assert.equal(await frame().locator(".sign-row").count(), 2);
    assert.match(await frame().locator("#results").innerText(), /合成玉 ×100/);
    assert.match(await frame().locator("#results").innerText(), /折金票 ×3/);
    assert.match(await frame().locator("#results").innerText(), /主号 · 测试备注/);
    await frame().getByRole("button", { name: "签到", exact: true }).click();
    await toast("签到任务已结束");
    assert.equal(await frame().locator(".sign-row").count(), 2);
    await signView("设置");
    await frame().locator('[name="time"]').fill("09:15");
    await frame().locator('[name="jitter_minutes"]').fill("90");
    await frame().locator('[name="email"]').check();
    await frame().getByRole("button", { name: "保存设置", exact: true }).click();
    await toast("签到设置已保存");
    await signView("日常");
    await open("skland-sign", "#next");
    await signView("设置");
    await page.waitForFunction(() => document.querySelector("#workspace")?.contentDocument
      ?.querySelector('[name="jitter_minutes"]')?.value === "90");
    assert.equal(await frame().locator('[name="time"]').inputValue(), "09:15");
    assert.equal(await frame().locator('[name="jitter_minutes"]').inputValue(), "90");
    assert.equal(await frame().locator('[name="email"]').isChecked(), true);
    assert.match(await frame().locator("#settings").innerText(), /纳入统一签到日报/);
    assert.match(await frame().locator("#settings").innerText(), /由统一签到日报发送/);
    check("both sign-in buttons, rewards, deduplication, safe defaults and settings persistence");

    await signView("日常");
    await frame().getByRole("button", { name: "重试未完成项", exact: true }).click();
    await frame().locator('#retry-dialog button[value="cancel"]').click();
    assert.equal(await frame().locator("#retry-dialog").isVisible(), false);
    check("uncertain-request retry confirmation and cancel");

    await open("webpage-monitor", "#add");
    await frame().getByRole("button", { name: "新增监控", exact: true }).click();
    await frame().locator('#edit-form [name="name"]').fill("未保存");
    await frame().getByRole("button", { name: "取消", exact: true }).click();
    await frame().locator('#discard button[value="cancel"]').click();
    assert.equal(await frame().locator('#edit-form [name="name"]').inputValue(), "未保存");
    await frame().getByRole("button", { name: "取消", exact: true }).click();
    await frame().locator('#discard button[value="confirm"]').click();
    assert.equal(await frame().locator("#editor").isVisible(), false);
    check("monitor add dialog and unsaved-change discard/continue confirmation");

    await frame().getByRole("button", { name: "新增监控", exact: true }).click();
    await frame().locator('#edit-form [name="name"]').fill("演示公告 <img src=x>");
    await frame().locator('#edit-form [name="url"]').fill("http://127.0.0.1/");
    await frame().locator('#edit-form button[type="submit"]').click();
    await frame().locator("#edit-result").filter({ hasText: "仅允许" }).waitFor();
    assert.equal(await frame().locator("#editor").isVisible(), true);
    await frame().locator('#edit-form [name="url"]').fill("https://example.com/news");
    await frame().locator('#edit-form [name="mode"]').selectOption("css");
    await frame().locator('#edit-form [name="selector"]').fill("#news .title");
    await frame().locator('#edit-form button[type="submit"]').click();
    await toast("监控已保存");
    await frame().locator("#monitors .monitor-row").first().waitFor();
    assert.equal(await frame().locator("#monitors .monitor-row").count(), 1);
    assert.equal(await frame().locator("#monitors img").count(), 0);
    await frame().getByRole("button", { name: "检查", exact: true }).click();
    await toast("检查完成");
    await frame().locator("#history").filter({ hasText: "基线已建立" }).waitFor();
    assert.match(await frame().locator("#history").innerText(), /基线已建立/);
    await frame().locator("#notifications").evaluate(node => node.replaceChildren());
    await frame().getByRole("button", { name: "检查", exact: true }).click();
    await toast("检查完成");
    await frame().locator("#history").filter({ hasText: "有变化" }).waitFor();
    assert.match(await frame().locator("#history").innerText(), /有变化/);
    check("monitor real save, private-address rejection, CSS extraction, baseline and change detection");

    await frame().getByRole("button", { name: "编辑", exact: true }).click();
    await frame().locator('#edit-form [name="name"]').fill("公告监控 · 已编辑");
    await frame().locator('#edit-form button[type="submit"]').click();
    await toast("监控已保存");
    await open("webpage-monitor", "#monitors .monitor-row");
    assert.match(await frame().locator("#monitors").innerText(), /公告监控 · 已编辑/);
    assert.match(await frame().locator("#history").innerText(), /有变化/);
    check("monitor edit, persisted configuration and retained history");

    for (const theme of ["light", "dark"]) for (const width of [1440, 760, 390]) {
      await page.setViewportSize({ width, height: 1080 });
      for (const [id, ready] of [["skland-account", "#accounts article"], ["skland-sign", ".sign-row"], ["webpage-monitor", "#monitors .monitor-row"]]) {
        await open(id, ready);
        await page.evaluate(theme => { settings.theme = theme; applyTheme(); }, theme);
        await frame().locator(`html[data-theme="${theme}"]`).waitFor();
        if (id === "skland-account") await frame().locator("#token-guide summary").click();
        assert.equal(await frame().locator("html").evaluate(root => root.scrollWidth > innerWidth + 1), false, `${id} ${theme} ${width} frame overflow`);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false);
        if (id === "skland-sign") {
          assert.equal(await frame().locator(".sign-row > div").evaluateAll(rows => rows.every(row => {
            const [label, state] = [...row.children].map(node => node.getBoundingClientRect());
            return label.right <= state.left && state.right <= row.getBoundingClientRect().right + 1;
          })), true, `sign-in state alignment ${theme} ${width}`);
        }
        await page.screenshot({ path: path.join(output, `${id}-${theme}-${width}.png`), fullPage: true });
      }
    }
    check("three plugin pages, light/dark themes and 1440/760/390px screenshots with no overflow");

    await page.setViewportSize({ width: 1440, height: 1080 });
    await page.goto(base + "/#plugins");
    const installed = page.locator("#installed article").filter({
      has: page.locator("h3", { hasText: "网页变化监控" }),
    });
    await installed.getByRole("button", { name: "停止", exact: true }).click();
    await page.locator("#confirmation[open]").waitFor();
    await page.locator('#confirmation button[value="confirm"]').click();
    await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
    await page.locator('[data-route="plugin:webpage-monitor"]').waitFor({ state: "detached" });
    assert.equal(await page.locator('[data-route="plugin:webpage-monitor"]').count(), 0);
    await installed.getByRole("button", { name: "启用", exact: true }).click();
    await page.locator("#confirmation[open]").waitFor();
    await page.locator('#confirmation button[value="confirm"]').click();
    await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
    await page.locator('[data-route="plugin:webpage-monitor"]').waitFor();
    await open("webpage-monitor", "#monitors .monitor-row");
    assert.match(await frame().locator("#history").innerText(), /有变化/);
    check("real plugin stop/start, synchronized navigation and independent data retention");

    await frame().getByRole("button", { name: "删除", exact: true }).click();
    await frame().locator('#remove-dialog button[value="cancel"]').click();
    assert.equal(await frame().locator("#monitors .monitor-row").count(), 1);
    await frame().getByRole("button", { name: "删除", exact: true }).click();
    await frame().locator('#remove-dialog button[value="confirm"]').click();
    await toast("监控已删除");
    await frame().locator("#monitors").filter({ hasText: "暂无监控" }).waitFor();
    assert.match(await frame().locator("#monitors").innerText(), /暂无监控/);
    assert.match(await frame().locator("#history").innerText(), /暂无检查记录/);
    check("monitor deletion cancel, confirm and associated history cleanup");

    await open("skland-account", "#accounts article");
    await frame().getByRole("button", { name: "移除", exact: true }).click();
    await frame().locator('#remove-dialog button[value="cancel"]').click();
    assert.equal(await frame().locator("#accounts article").count(), 1);
    await frame().getByRole("button", { name: "移除", exact: true }).click();
    await frame().locator('#remove-dialog button[value="confirm"]').click();
    await toast("账号已移除");
    await frame().locator("#accounts").filter({ hasText: "暂无保存账号" }).waitFor();
    assert.match(await frame().locator("#accounts").innerText(), /暂无保存账号/);
    await open("skland-sign", ".sign-row");
    assert.equal(await frame().locator(".sign-row").count(), 2);
    check("account deletion cancel/confirm and sign-in history independent ownership");

    await page.goto(base + "/#plugins");
    const accountRow = page.locator("#installed article").filter({
      has: page.locator("h3", { hasText: "森空岛账号" }),
    });
    await accountRow.getByRole("button", { name: "停止", exact: true }).click();
    await page.locator("#confirmation[open]").waitFor();
    assert.match(await page.locator("#confirmation").innerText(), /森空岛签到/);
    await page.locator('#confirmation button[value="confirm"]').click();
    await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
    await page.locator('[data-route="plugin:skland-account"]').waitFor({ state: "detached" });
    await page.locator('[data-route="plugin:skland-sign"]').waitFor({ state: "detached" });
    assert.equal(await page.locator('[data-route="plugin:skland-account"]').count(), 0);
    assert.equal(await page.locator('[data-route="plugin:skland-sign"]').count(), 0);
    const signRow = page.locator("#installed article").filter({
      has: page.locator("h3", { hasText: "森空岛签到" }),
    });
    await signRow.getByRole("button", { name: "启用", exact: true }).click();
    await page.locator("#confirmation[open]").waitFor();
    assert.match(await page.locator("#confirmation").innerText(), /森空岛账号/);
    await page.locator('#confirmation button[value="confirm"]').click();
    await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
    await page.locator('[data-route="plugin:skland-account"]').waitFor();
    await page.locator('[data-route="plugin:skland-sign"]').waitFor();
    assert.equal(await page.locator('[data-route="plugin:skland-account"]').count(), 1);
    await open("skland-sign", ".sign-row");
    assert.equal(await frame().locator(".sign-row").count(), 2);
    check("account/sign dependency stop/start confirmation, menus and persisted results");

    assert.deepEqual(errors, []);
    fs.writeFileSync(path.join(output, "new-modules-result.json"), JSON.stringify({ passed, errors }, null, 2));
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
