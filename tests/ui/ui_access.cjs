"use strict";
// Use only scripts/preview_access.py with fresh temporary data.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8891";
  assert.match(base, /^https?:\/\/127\.0\.0\.1:\d+$/);
  const tls = base.startsWith("https:");
  const output = process.env.TASKDOCK_UI_TEST_OUTPUT || path.resolve(__dirname, "../output/access");
  fs.mkdirSync(output, { recursive: true });
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const context = await browser.newContext({ignoreHTTPSErrors: tls});
  const page = await context.newPage();
  const errors = [], passed = [];
  page.on("pageerror", error => errors.push(error.message));
  page.on("console", message => {
    if (/Content Security Policy/.test(message.text())) errors.push(message.text());
  });
  const check = name => { passed.push(name); console.log("PASS", name); };
  const capture = async name => {
    await page.screenshot({ path: path.join(output, name + ".png"), fullPage: true });
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
      "No horizontal overflow: " + name);
    assert.ok(await page.locator(".access-brand img").evaluate(image => image.complete && image.naturalWidth > 0));
    assert.ok(await page.locator(".access-heading svg").count() === 1);
  };
  try {
    if (tls) {
      await page.goto(base + "/access/login");
      await page.locator("#password").fill("preview-only-passphrase");
      await page.locator('[name="remember"]').check();
      await page.locator('[type="submit"]').click();
      await page.waitForURL(base + "/plugins");
      const cookie = (await context.cookies()).find(entry => entry.name === "taskdock_session");
      assert.equal(cookie.secure, true);
      assert.equal(cookie.httpOnly, true);
      assert.equal(cookie.sameSite, "Strict");
      assert.ok(cookie.expires > Date.now() / 1000);
      check("actual HTTPS login issues a Secure persistent cookie");
      assert.deepEqual(errors, []);
      fs.writeFileSync(path.join(output, "result.json"), JSON.stringify({ passed, errors }, null, 2));
      return;
    }
    await page.goto(base + "/access/login");
    await page.locator(".access-heading svg").waitFor();
    assert.match(await page.locator("#access-title").innerText(), /等待初始化/);
    assert.equal(await page.locator("form").count(), 0);
    await capture("pending");
    check("uninitialized state");

    await page.goto("http://127.0.0.1:8082/access/setup");
    await page.locator(".password-toggle:not([hidden])").first().waitFor();
    assert.equal(await page.locator('input[autocomplete="new-password"]').count(), 2);
    await page.locator("#password").fill("preview-only-passphrase");
    await page.locator("#confirm").fill("preview-only-mismatch");
    await page.locator('[type="submit"]').click();
    await page.locator('[role="alert"]').waitFor();
    assert.match(await page.locator('[role="alert"]').innerText(), /两次输入应一致/);
    assert.equal(await page.locator("#password").inputValue(), "");
    await capture("setup-error");
    await page.locator("#password").fill("preview-only-passphrase");
    await page.locator("#confirm").fill("preview-only-passphrase");
    await page.locator('[type="submit"]').click();
    await page.waitForURL("http://127.0.0.1:8082/plugins");
    check("setup validation and successful real form submission");

    await context.clearCookies();
    await page.goto(base + "/access/login");
    await page.locator(".password-toggle:not([hidden])").waitFor();
    await page.locator("#password").fill("preview-only-wrong");
    await page.getByRole("button", { name: "显示管理密码", exact: true }).click();
    assert.equal(await page.locator("#password").getAttribute("type"), "text");
    await page.getByRole("button", { name: "隐藏管理密码", exact: true }).click();
    assert.equal(await page.locator("#password").getAttribute("type"), "password");
    check("password visibility toggle and accessible labels");
    await page.locator('[type="submit"]').click();
    await page.locator('[role="alert"]').waitFor();
    assert.match(await page.locator('[role="alert"]').innerText(), /密码不正确/);
    assert.equal(await page.locator("#password").inputValue(), "");
    await capture("login-error");
    check("incorrect password feedback and no password echo");

    await page.goto(base + "/access/login");
    for (const theme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: theme });
      for (const [width, height] of [[1440, 900], [858, 641], [390, 844], [320, 568]]) {
        await page.setViewportSize({ width, height });
        await page.locator(".password-toggle:not([hidden])").waitFor();
        await capture(`login-${theme}-${width}`);
        assert.ok(await page.locator('[type="submit"]').evaluate(button => {
          const box = button.getBoundingClientRect();
          return box.top >= 0 && box.bottom <= innerHeight && box.left >= 0 && box.right <= innerWidth;
        }));
      }
    }
    check("eight desktop and mobile theme layouts, local brand and icons");

    await page.locator("#password").fill("preview-only-passphrase");
    const remember = page.getByRole("checkbox", {name: "保持登录（30 天）"});
    assert.equal(await remember.isChecked(), false);
    await remember.check();
    const observed = page.waitForEvent("console", message => message.text().startsWith("ACCESS_SUBMIT:"));
    await page.evaluate(() => {
      document.getElementById("access-form").addEventListener("submit", () => {
        console.log("ACCESS_SUBMIT:" + JSON.stringify({
          disabled: document.querySelector('[type="submit"]').disabled,
          status: document.getElementById("access-status").textContent,
        }));
      });
    });
    const submitting = page.locator('[type="submit"]').click();
    const busy = JSON.parse((await observed).text().slice("ACCESS_SUBMIT:".length));
    assert.equal(busy.disabled, true);
    assert.match(busy.status, /正在验证/);
    await submitting;
    await page.waitForURL(base + "/plugins");
    assert.ok((await context.cookies()).find(cookie => cookie.name === "taskdock_session").expires > Date.now() / 1000);
    assert.equal((await context.request.get(base + "/api/settings", {
      headers: { "X-TaskDock-Token": await page.locator('meta[name="taskdock-token"]').getAttribute("content") },
    })).status(), 200);
    check("submission busy state and authenticated access");
    const otherContext = await browser.newContext();
    const other = await otherContext.newPage();
    await other.goto(base + "/access/login");
    await other.locator("#password").fill("preview-only-passphrase");
    await other.locator('[type="submit"]').click();
    await other.waitForURL(base + "/plugins");
    const oldToken = await other.locator('meta[name="taskdock-token"]').getAttribute("content");
    await other.evaluate(() => { location.hash = "about"; });
    await page.goto(base + "/plugins#settings");
    await page.locator("#revoke-sessions").click();
    await page.locator('#confirmation button[value="confirm"]').click();
    await page.locator(".toast").filter({hasText: "其他设备已退出"}).waitFor();
    assert.equal((await otherContext.request.get(base + "/api/settings", {
      headers: { "X-TaskDock-Token": oldToken },
    })).status(), 401);
    await other.waitForURL(base + "/access/login");
    await other.locator("#password").fill("preview-only-passphrase");
    await other.locator('[type="submit"]').click();
    await other.waitForURL(base + "/plugins#about");
    check("remember is opt-in and revocation keeps the current browser signed in");
    const passwordForm = page.locator("#password-form");
    await passwordForm.locator('[name="current_password"]').fill("preview-only-passphrase");
    await passwordForm.getByRole("button", {name: "显示当前密码"}).click();
    assert.equal(await passwordForm.locator('[name="current_password"]').getAttribute("type"), "text");
    await passwordForm.locator('[name="new_password"]').fill("preview-only-replacement");
    await passwordForm.locator('[name="confirm_password"]').fill("preview-only-replacement");
    await passwordForm.locator('[type="submit"]').click();
    await page.waitForFunction(() => document.getElementById("password-message").textContent.includes("已修改"));
    assert.equal(await passwordForm.locator('[name="current_password"]').getAttribute("type"), "password");
    const currentToken = await page.locator('meta[name="taskdock-token"]').getAttribute("content");
    assert.equal((await context.request.get(base + "/api/settings", {
      headers: { "X-TaskDock-Token": currentToken },
    })).status(), 200);
    assert.equal((await otherContext.request.get(base + "/api/settings", {
      headers: { "X-TaskDock-Token": oldToken },
    })).status(), 401);
    await other.goto(base + "/plugins");
    await other.waitForURL(base + "/access/login");
    await other.locator("#password").fill("preview-only-replacement");
    await other.locator('[type="submit"]').click();
    await other.waitForURL(base + "/plugins");
    check("real password-change form revokes other browser session and new password works");
    await otherContext.close();
    assert.deepEqual(errors, []);
    fs.writeFileSync(path.join(output, "result.json"), JSON.stringify({ passed, errors }, null, 2));
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
