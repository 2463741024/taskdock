"use strict";
// Isolated preview only: --demo --demo-account. Never point this at NAS.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "../output/browser-tools/node_modules/playwright");

async function main() {
  const base = process.argv[2] || process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8795";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const output = process.env.TASKDOCK_UI_TEST_OUTPUT || path.resolve(__dirname, "../output");
  fs.mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const context = await browser.newContext({ permissions: ["clipboard-read", "clipboard-write"] });
  const page = await context.newPage({ viewport: { width: 1440, height: 1000 } });
  page.setDefaultTimeout(15000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const frame = page.frameLocator("#workspace");
  const go = async name => {
    await page.evaluate(name => { location.hash = name; }, name);
    await frame.locator(`[data-page="${name}"]:visible`).first().waitFor();
    await page.locator(`[data-route="${name}"][aria-current="page"]`).waitFor();
  };
  const workbenchTab = (pageName, view) => frame
    .locator(`nav[data-page="${pageName}"] [data-workbench-tab="${view}"]`).click();
  const submit = async id => {
    const response = page.waitForResponse(response => response.url().endsWith("/api/settings") && response.request().method() === "POST");
    await frame.locator(`#${id} button[type=submit]`).click();
    assert.equal((await response).status(), 200);
  };
  try {
    await page.goto(base + "/#game");
    await frame.locator("#accounts").waitFor();
    assert.equal(new URL(page.url()).hash, "#accounts");
    assert.equal(await page.locator('[data-route="game"]').count(), 0);
    await frame.locator("#accounts .account-name").waitFor();
    assert.equal(await frame.locator("#settings").isVisible(), false);
    await frame.getByRole("button", { name: "添加备注", exact: true }).click();
    await frame.locator(".account-note-form input").fill("演示主号");
    await frame.locator(".account-note-form button[type=submit]").click();
    await frame.locator("#accounts strong", { hasText: "演示主号" }).waitFor();
    console.log("PASS legacy redirect, separate account page and real remark save");

    await go("redeem");
    await workbenchTab("redeem", "settings");
    await frame.locator('#redeem-settings [name="scan_minutes"]').fill("45");
    await frame.locator('#redeem-settings [name="github_codes"]').check();
    await submit("redeem-settings");
    await go("sign");
    assert.equal(await frame.locator("#redeem").isVisible(), false);
    await workbenchTab("sign", "settings");
    await frame.locator('#settings [name="sign_at"]').fill("10:15");
    await frame.locator('#settings [name="sign_jitter_minutes"]').fill("17");
    await submit("settings");
    await page.reload();
    await workbenchTab("sign", "settings");
    await frame.locator('#settings [name="sign_at"]').waitFor();
    await frame.locator('#settings [name="sign_at"]').evaluate(el => el.value === "10:15" || Promise.reject("sign time not saved"));
    await go("redeem");
    await workbenchTab("redeem", "settings");
    assert.equal(await frame.locator('#redeem-settings [name="scan_minutes"]').inputValue(), "45");
    assert.equal(await frame.locator('#redeem-settings [name="github_codes"]').isChecked(), true);
    console.log("PASS independent settings persist after navigation and reload");

    const scanMode = frame.locator('#redeem-settings [name="scan_mode"]');
    const scanTime = frame.locator('#redeem-settings [name="scan_at"]');
    await scanMode.selectOption("daily");
    assert.equal(await frame.locator("#scan-interval").isVisible(), false);
    await scanTime.fill("18:30");
    await frame.locator('#redeem-settings [name="auto_redeem"]').check();
    await submit("redeem-settings");
    await frame.locator("#redeem-timezone", { hasText: /下次计划.*18:30/ }).waitFor();
    await page.reload();
    await workbenchTab("redeem", "settings");
    await frame.locator("#scan-daily").waitFor();
    assert.equal(await scanMode.inputValue(), "daily");
    assert.equal(await scanTime.inputValue(), "18:30");
    await scanMode.selectOption("interval");
    assert.equal(await frame.locator('#redeem-settings [name="scan_minutes"]').inputValue(), "45");
    await frame.locator('#redeem-settings [name="auto_redeem"]').uncheck();
    await submit("redeem-settings");
    await frame.locator("#redeem-timezone", { hasText: "检查时区" }).waitFor();
    console.log("PASS daily scan mode, saved time, next run and preserved interval");

    // Synthetic response fixtures cover business controls without real sign-in/redemption.
    const now = Math.floor(Date.now() / 1000);
    const manualCodes = frame.locator('#redeem [name="codes"]');
    const retry = frame.locator('#redeem [name="retry_uncertain"]');
    const manualSubmit = frame.locator('#redeem button[type="submit"]');
    const submitRedemption = async () => {
      const submitted = page.waitForRequest(req =>
        req.url().endsWith("/api/redeem") && req.method() === "POST");
      await manualSubmit.click();
      const request = await submitted;
      await frame.locator('#redeem button[type="submit"]:enabled').waitFor();
      return request.postDataJSON();
    };
    await page.route("**/m/automation-workspace/api/status", async route => {
      const response = await route.fetch();
      const data = await response.json();
      data.accounts[0].roles = [{ game: "原神", region: "cn_gf01", tail: "1746" }];
      data.saved_codes = [["原神", "DEMO12345678", "miyoushe", now, now + 86400, "演示兑换码", "原石 ×100", now]];
      data.report = [["10000", "community", "米游社", "成功", "打卡成功"]];
      data.report_items = [{ account_name: "演示主号", game: "米游社", at: now, status: "成功", detail: "打卡成功" }];
      data.sign_scheduled_at = "10:15:00";
      data.sign_retry_at = now + 6 * 3600;
      await route.fulfill({ response, json: data });
    });
    await page.route("**/m/automation-workspace/api/tasks", route => route.fulfill({ json: { message: "模拟签到任务已提交" } }));
    let redemption;
    await page.route("**/m/automation-workspace/api/redeem", route => {
      redemption = route.request().postDataJSON();
      return route.fulfill({ json: { message: "模拟兑换任务已提交" } });
    });
    await page.reload();
    const savedRedeem = frame.locator("#saved-codes").getByRole("button", { name: "兑换", exact: true });
    await savedRedeem.waitFor();
    const feedback = frame.locator(".code-copy-status", { hasText: "兑换码已复制" });
    await frame.getByRole("button", { name: "复制整组", exact: true }).click();
    await feedback.waitFor();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), "DEMO12345678");
    await page.evaluate(() => navigator.clipboard.writeText(""));
    await frame.getByRole("button", { name: "复制 DEMO12345678", exact: true }).press("Enter");
    await feedback.waitFor();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), "DEMO12345678");
    await manualCodes.fill("MANUALCODE01");
    await retry.check();
    await savedRedeem.click();
    await frame.locator("#status", { hasText: "模拟兑换任务已提交" }).waitFor();
    assert.deepEqual(redemption, { uid: "10000", codes: "DEMO12345678" });
    assert.equal(await retry.isChecked(), false);

    await retry.check();
    await manualCodes.fill("MANUALCODE02");
    assert.equal(await retry.isChecked(), false);
    assert.deepEqual(await submitRedemption(), { uid: "10000", codes: "MANUALCODE02" });

    await manualCodes.fill("MANUALCODE03");
    await retry.check();
    assert.deepEqual(await submitRedemption(), {
      uid: "10000", codes: "MANUALCODE03", retry_uncertain: true,
    });
    assert.equal(await retry.isChecked(), false);
    await manualCodes.fill("MANUALCODE04");
    await retry.check();
    await go("sign");
    await go("redeem");
    assert.equal(await retry.isChecked(), false);
    await go("sign");
    await frame.getByRole("button", { name: "打卡及签到", exact: true }).click();
    assert.match(await frame.locator("#scheduled-sign").innerText(), /失败重试/);
    assert.equal(await frame.locator("#scheduled-sign").isVisible(), true);
    await frame.locator("#status", { hasText: "模拟签到任务已提交" }).waitFor();
    assert.match(await frame.locator("#sign-report").innerText(), /演示主号.*米游社/);
    console.log("PASS real clipboard plus mocked sign and redemption dispatch, including one-time retry consent");

    for (const theme of ["light", "dark"]) {
      for (const width of [1440, 760, 390]) {
        await page.setViewportSize({ width, height: 1000 });
        await page.evaluate(theme => { document.documentElement.dataset.theme = theme; syncFrame(); }, theme);
        for (const name of ["accounts", "sign", "redeem"]) {
          await go(name);
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false);
          assert.equal(await frame.locator("html").evaluate(el => el.scrollWidth > innerWidth), false);
          assert.equal(await frame.locator("main").evaluate(el => getComputedStyle(el).display), "grid");
          if (name === "accounts") assert.match(await frame.locator("#account-roles").innerText(), /原神.*cn_gf01.*1746/s);
          await page.screenshot({ path: path.join(output, `mi-${name}-${theme}-${width}.png`), fullPage: true });
        }
      }
    }
    console.log("PASS 18 page/theme/viewport layouts and screenshots");
    await page.unrouteAll({ behavior: "wait" });
    await page.goto(base + "/#plugins");
    const plugin = page.locator("#installed article").filter({ has: page.locator("h3", { hasText: "原神兑换码" }) });
    await plugin.getByRole("button", { name: "停止", exact: true }).click();
    await page.locator('#confirmation[open] button[value="confirm"]').click();
    await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
    assert.equal(await page.locator('[data-route="redeem"]').count(), 0);
    assert.equal(await page.locator('[data-route="sign"]').count(), 1);
    await plugin.getByRole("button", { name: "启用", exact: true }).click();
    await page.locator('#confirmation[open] button[value="confirm"]').click();
    await page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
    assert.equal(await page.locator('[data-route="redeem"]').count(), 1);
    assert.deepEqual(errors, []);
    console.log("PASS independent plugin lifecycle navigation, no script errors");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
