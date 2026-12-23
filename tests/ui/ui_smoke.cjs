"use strict";
// Run against scripts/dev_server.py --demo only; lifecycle checks modify the test instance.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8772";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const output = process.env.TASKDOCK_UI_TEST_OUTPUT || path.resolve(__dirname, "../output");
  fs.mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
  page.setDefaultTimeout(15000);
  const errors = [], passed = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => {
    if (message.type() === "error" && /Content Security Policy/.test(message.text())) errors.push(message.text());
  });
  const check = name => { passed.push(name); console.log("PASS", name); };
  const go = async route => {
    await page.evaluate(hash => { location.hash = hash; }, route);
    await page.waitForFunction(hash => location.hash === hash ||
      (hash === "#game" && location.hash === "#accounts"), "#" + route);
  };
  const idle = () => page.waitForFunction(() => !document.body.matches("[data-action-busy], [data-refreshing]"));
  const confirm = async value => {
    await page.locator("#confirmation[open]").waitFor();
    await page.locator(`#confirmation button[value="${value}"]`).click();
  };
  const sourceForm = page.locator("#source-form");
  const sourceRow = name => page.locator(".source-row").filter({ has: page.locator("strong", { hasText: name }) });
  const toastContains = text => page.locator(".toast").filter({ hasText: text }).last().waitFor();
  try {
    await page.goto(base + "/#plugins");
    await page.locator("#installed article").first().waitFor();
    assert.equal(await page.locator("#installed article").count(), 6);
    assert.ok(await page.locator("#navigation svg").count() >= 6);
    check("initial render and local icons");

    // Offline version switches must not race the scheduler's update guard.
    const workbench = page.locator("#installed article").filter({
      has: page.locator("h3", { hasText: "自动化工作台" }),
    });
    const installedRedemption = page.locator("#installed article").filter({
      has: page.locator("h3", { hasText: "原神兑换码" }),
    });
    await installedRedemption.getByRole("button", { name: "停止", exact: true }).click();
    await confirm("confirm");
    await idle();
    assert.match(await installedRedemption.innerText(), /已停止/);
    await workbench.getByRole("button", { name: "停止", exact: true }).click();
    await confirm("confirm");
    await idle();
    assert.match(await workbench.innerText(), /已停止/);

    const fileInput = page.locator("#package-file");
    await page.locator("#upload-package").click();
    await fileInput.setInputFiles({ name: "broken.zip", mimeType: "application/zip", buffer: Buffer.from("invalid") });
    await toastContains("插件包内容无效");
    await idle();
    assert.equal(await page.locator("#upload-package").isEnabled(), true);
    await fileInput.setInputFiles(path.resolve(__dirname, "../../project/catalog/packages/genshin-redeem/1.0.1.zip"));
    await confirm("cancel");
    await idle();
    await toastContains("尚未安装");
    await fileInput.setInputFiles(path.resolve(__dirname, "../../project/catalog/packages/genshin-redeem/1.0.1.zip"));
    await confirm("confirm");
    await idle();
    assert.match(await page.locator("#installation-phase").textContent(), /完成/);
    assert.equal(await installedRedemption.getAttribute("data-version"), "1.0.1");
    check("upload button, invalid package feedback, installation cancellation and confirmed local install");

    await page.locator("#plugin-search").fill("不存在的插件");
    assert.equal(await page.locator("#installed article:visible").count(), 0);
    assert.equal(await page.locator("#installed-empty").isVisible(), true);
    await page.locator("#plugin-search").fill("mail-delivery");
    assert.equal(await page.locator("#installed article:visible").count(), 1);
    await page.locator("#plugin-search").fill("");
    await page.locator("#update-filter").click();
    assert.equal(await page.locator("#update-filter").getAttribute("aria-pressed"), "true");
    await page.locator("#update-filter").click();
    check("search and update filter");
    await page.locator("#plugin-status-filter").selectOption("running");
    assert.ok(await page.locator('#installed article[data-status="running"]:visible').count());
    assert.equal(await page.locator('#installed article:not([data-status="running"]):visible').count(), 0);
    await page.locator("#plugin-status-filter").selectOption("");
    check("plugin status filter combines with the installed list");

    await page.locator('[data-plugin-tab="catalog"]').click();
    assert.equal(await page.locator("#catalog-panel").isVisible(), true);
    const redemption = page.locator("#catalog article").filter({ has: page.locator("h3", { hasText: "原神兑换码" }) });
    const versions = redemption.locator(".catalog-version");
    const choices = await versions.locator("option").evaluateAll(options => options.map(option => ({
      value: option.value, version: option.value.split("/")[1],
    })));
    const latest = choices[0];
    const previous = choices.find(choice => choice.version !== latest.version);
    assert.ok(previous, "The catalog must include a previous version for rollback coverage");
    for (const { value, version: target } of [latest, previous, latest]) {
      await versions.selectOption(value);
      await redemption.getByRole("button", { name: "切换版本", exact: true }).click();
      await confirm("confirm");
      await idle();
      await page.locator('#installation-progress[aria-busy="false"]').waitFor();
      assert.match(await page.locator("#installation-phase").textContent(), /完成/);
      assert.ok((await page.locator("#installation-logs").textContent()).length > 0);
      assert.equal(await installedRedemption.getAttribute("data-version"), target);
    }
    await page.locator('[data-plugin-tab="installed"]').click();
    await page.locator("#refresh-local").click();
    await idle();
    await workbench.getByRole("button", { name: "启用", exact: true }).click();
    await confirm("confirm");
    await idle();
    assert.match(await workbench.innerText(), /运行中/);
    await installedRedemption.getByRole("button", { name: "启用", exact: true }).click();
    await confirm("confirm");
    await idle();
    assert.match(await installedRedemption.innerText(), /运行中/);
    check("catalog tabs, real local version switches, installation logs and directory refresh");

    const mail = page.locator("#installed article").filter({ has: page.locator("h3", { hasText: "邮件通知" }) });
    await mail.getByRole("button", { name: "邮件通知详情", exact: true }).click();
    await page.locator("#plugin-dialog[open]").waitFor();
    await page.getByLabel("邮件通知更新策略", { exact: true }).selectOption("notify");
    await idle();
    const origin = page.getByLabel("邮件通知更新来源", { exact: true });
    const beforeOrigin = await origin.inputValue();
    await origin.selectOption("github");
    await confirm("cancel");
    await idle();
    assert.equal(await origin.inputValue(), beforeOrigin);
    await page.route("**/api/settings", route => route.fulfill({ status: 503, json: { error: "测试策略保存失败" } }));
    await page.getByLabel("邮件通知更新策略", { exact: true }).selectOption("auto");
    await idle();
    assert.equal(await page.getByLabel("邮件通知更新策略", { exact: true }).inputValue(), "notify");
    assert.match(await page.locator("#plugin-dialog .dialog-status").textContent(), /测试策略保存失败/);
    await page.unroute("**/api/settings");
    await page.locator("#close-plugin").click();
    await mail.getByRole("button", { name: "停止", exact: true }).click();
    await confirm("cancel");
    await idle();
    assert.match(await mail.innerText(), /运行中/);
    await mail.getByRole("button", { name: "停止", exact: true }).click();
    await confirm("confirm");
    await idle();
    assert.match(await mail.innerText(), /已停止/);
    await go("settings");
    assert.equal(await page.locator('[data-setting="mail"]').isVisible(), false);
    await go("plugins");
    await mail.getByRole("button", { name: "启用", exact: true }).click();
    await confirm("confirm");
    await idle();
    assert.match(await mail.innerText(), /运行中/);
    check("plugin details, saved policy, stop cancel/confirm, restart and mail menu sync");

    await go("settings/sources");
    await page.locator("#add-source").click();
    await page.locator("#source-dialog[open]").waitFor();
    await page.locator("#cancel-source").click();
    assert.equal(await page.locator("#source-dialog").isVisible(), false);
    await page.locator("#add-source").click();
    await sourceForm.locator('[name="name"]').fill("未保存来源");
    await page.keyboard.press("Escape");
    await confirm("cancel");
    assert.equal(await page.locator("#source-dialog").isVisible(), true);
    assert.equal(await sourceForm.locator('[name="name"]').inputValue(), "未保存来源");
    await page.locator("#cancel-source").click();
    await confirm("confirm");
    await page.locator("#source-dialog").waitFor({ state: "hidden" });
    assert.equal(await page.locator("#source-dialog").isVisible(), false);
    check("source modal cancel, Escape, dirty confirmation and continue editing");

    await page.locator("#add-source").click();
    await sourceForm.locator('[name="name"]').fill("UI 验收来源");
    await sourceForm.locator('[name="repository"]').fill("example/plugins");
    await sourceForm.locator('[name="enabled"]').uncheck();
    await page.locator("#save-source").click();
    await sourceRow("UI 验收来源").waitFor();
    await idle();
    await sourceRow("UI 验收来源").getByRole("button", { name: "编辑", exact: true }).click();
    await sourceForm.locator('[name="name"]').fill("UI 验收来源已编辑");
    await page.locator("#save-source").click();
    await sourceRow("UI 验收来源已编辑").waitFor();
    await idle();
    await page.reload();
    await sourceRow("UI 验收来源已编辑").waitFor();
    await sourceRow("UI 验收来源已编辑").getByRole("button", { name: "删除UI 验收来源已编辑", exact: true }).click();
    await confirm("cancel");
    await idle();
    assert.equal(await sourceRow("UI 验收来源已编辑").count(), 1);
    await sourceRow("UI 验收来源已编辑").getByRole("button", { name: "删除UI 验收来源已编辑", exact: true }).click();
    await confirm("confirm");
    await idle();
    assert.equal(await sourceRow("UI 验收来源已编辑").count(), 0);
    check("source add/edit/persist/delete and delete cancellation with real APIs");

    await page.locator("#add-source").click();
    await sourceForm.locator('[name="name"]').fill("无效来源");
    await sourceForm.locator('[name="repository"]').fill("invalid");
    await page.locator("#save-source").click();
    await page.locator("#source-message").filter({ hasText: /./ }).waitFor();
    assert.equal(await page.locator("#save-source").isEnabled(), true);
    await page.locator("#cancel-source").click();
    await confirm("confirm");
    check("source validation error visible and retry controls restored");

    await go("settings/dependencies");
    await page.locator('[name="python_source"]').selectOption("tsinghua");
    await page.locator('[name="npm_source"]').selectOption("npmmirror");
    await page.getByRole("button", {name:"保存依赖设置", exact:true}).click();
    await idle();
    await page.reload();
    await page.locator('[name="python_source"]').waitFor();
    assert.equal(await page.locator('[name="python_source"]').inputValue(), "tsinghua");
    assert.equal(await page.locator('[name="npm_source"]').inputValue(), "npmmirror");
    await page.locator('[name="python_source"]').selectOption("custom");
    await page.locator('[name="python_custom"]').fill("https://mirror.example/simple/?token=not-a-real-token");
    await page.getByRole("button", {name:"保存依赖设置", exact:true}).click();
    await idle();
    await toastContains("不可包含凭据");
    await page.locator('[name="python_custom"]').fill("https://mirror.example/simple/");
    await page.route("**/api/dependencies/check", route => route.fulfill({json:{message:"测试连接完成"}}));
    await page.getByRole("button", {name:"测试Python / pip连接", exact:true}).click();
    await idle();
    await toastContains("测试连接完成");
    await page.unroute("**/api/dependencies/check");
    await page.locator("#reset-dependencies").click();
    await confirm("cancel");
    await idle();
    assert.equal(await page.locator('[name="python_source"]').inputValue(), "custom");
    await page.locator("#reset-dependencies").click();
    await confirm("confirm");
    await idle();
    assert.equal(await page.locator('[name="python_source"]').inputValue(), "official");
    assert.equal(await page.locator('[name="npm_source"]').inputValue(), "official");
    check("dependency mirrors persist, custom URL validation, test button feedback and reset cancel/confirm");

    await go("settings/general");
    assert.equal(await page.locator("header #check-updates").count(), 0);
    await page.locator("#check-updates").click();
    await idle();
    assert.ok(await page.locator(".toast").count() > 0);
    assert.equal(await page.locator("#check-updates").isEnabled(), true);
    check("real update check responds with completion/error notification");

    // Isolate presentation branches; the real update API was exercised above.
    await page.route("**/api/updates", route => route.fulfill({ json: { updates: [], errors: {} } }));
    await page.locator("#check-updates").click();
    await toastContains("检查完成，暂无可用更新");
    await idle();
    await page.unroute("**/api/updates");
    await page.route("**/api/updates", route => route.fulfill({ status: 503, json: { error: "测试连接失败" } }));
    await page.locator("#check-updates").click();
    await toastContains("测试连接失败");
    await idle();
    assert.equal(await page.locator("#check-updates").isEnabled(), true);
    await page.unroute("**/api/updates");
    check("update success and failure feedback, button recovers after error");

    await page.locator('#settings [name="theme"]').selectOption("dark");
    await page.locator("#save-settings").click();
    await idle();
    await page.reload();
    await page.waitForFunction(() => document.documentElement.dataset.theme === "dark");
    await go("game");
    await page.locator("#workspace").waitFor();
    await page.frameLocator("#workspace").locator("html.taskdock-plugin[data-theme=dark]").waitFor();
    await go("sign");
    const signFrame = page.frameLocator("#workspace");
    await signFrame.locator('[data-page="sign"] [data-workbench-tab="settings"]').click();
    const zone = signFrame.locator('#settings [name="timezone"]');
    await zone.waitFor();
    await zone.fill("UTC");
    const saveZone = page.waitForResponse(response =>
      response.url().endsWith("/m/automation-workspace/api/settings") && response.request().method() === "POST");
    const readZone = page.waitForResponse(async response => {
      if (!response.url().endsWith("/m/automation-workspace/api/status") || !response.ok()) return false;
      return (await response.json()).settings.timezone === "UTC";
    });
    await signFrame.locator('#settings button[type="submit"]').click();
    assert.equal((await saveZone).status(), 200);
    const zones = await (await readZone).json();
    assert.equal(zones.sign_timezone, "UTC");
    assert.equal(zones.scan_timezone, "UTC");
    await go("redeem");
    const redeemFrame = page.frameLocator("#workspace");
    await redeemFrame.locator('[data-page="redeem"] [data-workbench-tab="settings"]').click();
    await redeemFrame.locator("#redeem-timezone").filter({hasText: "UTC"}).waitFor();
    check("schedule timezone saves to both plugins and is shown for redemption");
    let mailReads = 0, mailWrites = 0;
    const mailApi = "**/m/automation-workspace/api/mail";
    await page.route(mailApi, route => {
      if (route.request().method() !== "GET") {
        mailWrites += 1;
        return route.abort();
      }
      // Exhaust the initial GET and its one automatic retry.
      return ++mailReads <= 2
        ? route.fulfill({status: 503, json: {error: "合成读取失败"}})
        : route.continue();
    });
    await go("settings/mail");
    const mailFrame = page.frameLocator("#workspace");
    await mailFrame.locator("#retry-mail").waitFor();
    assert.match(await mailFrame.locator("#mail-read-error").innerText(), /合成读取失败/);
    assert.equal(await mailFrame.locator("#mail").evaluate(form => form.inert), true);
    await mailFrame.locator("#mail").evaluate(form => form.dispatchEvent(new Event("submit", {cancelable:true})));
    const readBack = page.waitForResponse(response => response.url().endsWith("/api/mail") && response.ok());
    await mailFrame.locator("#retry-mail").click();
    const config = await (await readBack).json();
    await mailFrame.locator("#mail:not([inert])").waitFor();
    assert.equal(await mailFrame.locator("#mail [name=host]").inputValue(), config.host ?? "");
    assert.equal(mailWrites, 0);
    await page.unroute(mailApi);
    check("mail read failure blocks saving, retry restores stored configuration");
    if (config.delivery_policy_supported) {
      await mailFrame.locator("#mail-policy-summary").click();
      await mailFrame.locator('[data-mail-event="signin.daily"]').selectOption("important");
      await mailFrame.locator('[name="quiet_start"]').fill("22:00");
      await mailFrame.locator('[name="quiet_end"]').fill("07:00");
      const readPolicy = page.waitForResponse(response => response.url().endsWith("/api/mail")
        && response.request().method() === "GET" && response.ok());
      await mailFrame.getByRole("button", {name: "保存邮件设置"}).click();
      const policy = (await (await readPolicy).json()).delivery;
      assert.deepEqual(policy, {events: {"signin.daily": "important"}, quiet_start: "22:00", quiet_end: "07:00"});
      check("notification policy and overnight quiet hours save and read back through the embedded form");
    }
    await go("settings/general");
    assert.equal(await page.locator("#workspace").isVisible(), false);
    check("theme persists and embedded business/mail UI inherits framework theme");
    const shell = await page.request.get(base + "/");
    assert.match(await shell.text(), /<html[^>]+data-theme="dark"/);

    await page.locator('#settings [name="theme"]').selectOption("light");
    await page.locator("#save-settings").click();
    await idle();
    for (const width of [1440, 1024, 760, 390, 320]) {
      await page.setViewportSize({ width, height: 1000 });
      for (const route of ["overview", "plugins", "settings/sources", "settings/dependencies", "about", "game"]) {
        await go(route);
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth > innerWidth), false, `${width} ${route} overflows`);
      }
      await go("plugins");
      if (width <= 760) await page.locator("#open-navigation").click();
      await page.locator('[data-route="settings"]').click();
      await page.locator('[data-setting="sources"]').click();
      await page.locator("#add-source").click();
      await page.locator("#source-dialog[open]").waitFor();
      await page.locator("#cancel-source").click();
      if (width <= 760) await page.locator("#open-navigation").click();
      await page.locator('[data-route="plugins"]').click();
      if (width <= 760) {
        await page.waitForFunction(() => getComputedStyle(document.querySelector("#sidebar")).visibility === "hidden");
      }
      await page.mouse.move(0, 0);
      await page.screenshot({ path: path.join(output, `plugins-${width}.png`), fullPage: true });
    }
    await page.setViewportSize({ width: 1440, height: 1000 });
    await go("settings/general");
    await page.locator('#settings [name="theme"]').selectOption("dark");
    await go("plugins");
    await page.screenshot({ path: path.join(output, "plugins-dark.png"), fullPage: true });
    check("desktop/tablet/mobile overflow checks and light/dark screenshots");
    await idle();
    const candidates = ["fixture-success", "fixture-delayed", "fixture-failed"];
    const attempts = [];
    let job = null;
    await page.route("**/api/modules", async route => {
      if (route.request().method() === "GET") {
        const headers = {...route.request().headers()};
        delete headers["if-none-match"];
        const response = await route.fetch({headers});
        const data = await response.json();
        data.degraded = true;
        data.updates = candidates.map(id => ({id, title: id, source: "local", version: "1.0.0", sha256: id}));
        return route.fulfill({response, json: data});
      }
      const {id} = route.request().postDataJSON();
      attempts.push(id);
      job = {id, module: id, version: "1.0.0", logs: [], phase: "验收",
        state: id === "fixture-failed" ? "failed" : "succeeded",
        result: {delayed: id === "fixture-delayed"}, error: "合成失败"};
      return route.fulfill({status: 202, json: {job: id}});
    });
    await page.route("**/api/installations", route => route.fulfill({json: {job}}));
    await page.reload();
    await page.locator("#batch-update").waitFor();
    assert.match(await page.locator("#runtime-health").textContent(), /需检查/);
    await page.locator("#batch-update").click();
    await confirm("confirm");
    await page.waitForFunction(() => document.querySelector("#batch-status").textContent.includes("未完成 1"));
    assert.deepEqual(attempts, candidates);
    assert.match(await page.locator("#batch-status").textContent(), /已更新 1 · 已延迟 1 · 未完成 1/);
    check("batch submits sequentially and reports completed, delayed and failed updates");
    assert.deepEqual(errors, [], "Browser runtime/CSP errors");
    fs.writeFileSync(path.join(output, "result.json"), JSON.stringify({ passed, errors }, null, 2));
    console.log(`All ${passed.length} UI workflows passed. Screenshots: ${output}`);
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
