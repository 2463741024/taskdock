"use strict";
// Exercise the demo's bundled iframe with synthetic account reads and writes.
const assert = require("node:assert/strict");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "playwright");

function gate() {
  let release;
  const wait = new Promise(resolve => { release = resolve; });
  return {wait, release};
}

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8796";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const prefix = "/m/automation-workspace/";
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, serviceWorkers: "block" });
  const errors = [];
  let note = "", marker = "初始", holdRead, holdSave, failSave = false;
  const writes = [];
  page.on("pageerror", error => errors.push(error.message));
  try {
    await page.route("**/*", async route => {
      const request = route.request();
      const {origin, pathname} = new URL(request.url());
      const get = request.method() === "GET";
      if (origin !== base) return route.abort();
      if (get && pathname === prefix + "api/status") {
        const json = {
          features: {"miyoushe-account": true}, settings: {timezone: "UTC", scan_at: ""},
          accounts: [{uid: "10000", source: "qr", note, roles: [{game: marker, region: "demo", tail: "0001"}]},
            {uid: "20000", source: "sms", note: "副号", roles: []}],
          sign_timezone: "UTC", scan_timezone: "UTC", saved_codes: [], statistics: {redeemed: 0, checkins: []},
          report: [], activity: [],
        };
        const pending = holdRead;
        holdRead = null;
        if (pending) await pending.wait;
        return route.fulfill({json});
      }
      if (request.method() === "POST" && pathname === prefix + "api/account/note") {
        const body = request.postDataJSON();
        writes.push(body);
        const pending = holdSave;
        holdSave = null;
        if (pending) await pending.wait;
        if (failSave) return route.fulfill({status: 503, json: {error: "合成保存失败"}});
        note = body.note;
        marker = `保存回读${writes.length}`;
        return route.fulfill({json: {message: "账号备注已保存"}});
      }
      return get && !pathname.startsWith(prefix + "api/") ? route.continue() : route.abort();
    });
    await page.goto(base + "/#game");
    const frame = page.frameLocator("#workspace");
    const row = frame.locator("#accounts li").filter({ hasText: "10000" });
    const input = row.getByLabel("账号备注", { exact: true });
    const edit = row.getByRole("button", {name: "修改备注", exact: true});
    const save = row.getByRole("button", {name: "保存", exact: true});
    const cancel = row.getByRole("button", {name: "取消", exact: true});
    const rendered = text => frame.locator("#account-roles").filter({hasText: text}).waitFor();
    const dirty = () => frame.locator("body").evaluate(() => window.TaskDockRequest.isDirty());
    async function selectDraft(value) {
      await input.fill(value);
      await input.evaluate(node => {
        window.originalEditor = node;
        node.setSelectionRange(1, 3, "backward");
      });
    }
    async function checkDraft(value) {
      assert.deepEqual(await input.evaluate(node => [
        node === window.originalEditor, document.activeElement === node, node.value,
        node.selectionStart, node.selectionEnd, node.selectionDirection,
      ]), [true, true, value, 1, 3, "backward"]);
      assert.equal(await dirty(), true);
    }
    await row.getByRole("button", { name: "添加备注", exact: true }).click();
    await input.fill("主号");
    await save.click();
    await rendered("保存回读1");
    assert.equal(await dirty(), false);
    await page.reload();
    await row.locator("strong", { hasText: "主号" }).waitFor();

    // A read issued before editing returns a changed snapshot during text selection.
    note = "同步备注";
    marker = "延迟快照";
    const read = holdRead = gate();
    const reading = page.waitForRequest(base + prefix + "api/status");
    await frame.locator("body").evaluate(() => window.dispatchEvent(new Event("online")));
    await reading;
    await edit.click();
    await selectDraft("未保存草稿");
    read.release();
    await rendered(marker);
    await checkDraft("未保存草稿");
    page.once("dialog", dialog => dialog.dismiss());
    await cancel.click();
    assert.equal(await input.inputValue(), "未保存草稿");
    assert.equal(await dirty(), true);
    page.once("dialog", dialog => dialog.accept());
    await cancel.click();
    await row.locator("strong", {hasText: "同步备注"}).waitFor();
    assert.equal(await row.locator("form").isVisible(), false);
    assert.equal(await dirty(), false);

    // An old acknowledgement must not close or clean a newer version of the same editor.
    await edit.click();
    await input.fill("首版");
    const saving = holdSave = gate();
    const submitted = page.waitForRequest(base + prefix + "api/account/note");
    await save.click();
    await submitted;
    await selectDraft("第二版草稿");
    saving.release();
    await rendered("保存回读2");
    await checkDraft("第二版草稿");
    assert.equal(await save.isEnabled(), true);

    // A failed POST unlocks immediately, even while its independent read is outstanding.
    failSave = true;
    const afterFailure = holdRead = gate();
    const readingAgain = page.waitForRequest(base + prefix + "api/status");
    await save.click();
    await frame.locator("#status", {hasText: "合成保存失败"}).waitFor();
    await readingAgain;
    assert.equal(await save.isEnabled(), true);
    assert.equal(await dirty(), true);
    afterFailure.release();
    failSave = false;
    await save.click();
    await rendered("保存回读4");
    assert.equal(await dirty(), false);

    // Reopening the same UID creates a distinct editor while its old POST is in flight.
    await edit.click();
    await input.fill("旧编辑提交");
    const previous = holdSave = gate();
    const posting = page.waitForRequest(base + prefix + "api/account/note");
    await save.click();
    await posting;
    page.once("dialog", dialog => dialog.accept());
    await cancel.click();
    await edit.click();
    await selectDraft("重新编辑草稿");
    previous.release();
    await rendered("保存回读5");
    await checkDraft("重新编辑草稿");
    assert.equal(await save.isEnabled(), true);
    page.once("dialog", dialog => dialog.accept());
    await cancel.click();
    await row.locator("strong", {hasText: "旧编辑提交"}).waitFor();
    assert.equal(await dirty(), false);
    assert.deepEqual(writes, ["主号", "首版", "第二版草稿", "第二版草稿", "旧编辑提交"]
      .map(note => ({uid: "10000", note})));
    for (const width of [1440, 760, 390]) {
      await page.setViewportSize({ width, height: 1000 });
      const child = page.frames().find(child => child.url().includes("/m/automation-workspace/"));
      assert.equal(await child.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1), false);
      await page.screenshot({ path: `.tmp/wave-b-account-notes-${width}.png`, fullPage: true });
    }
    assert.deepEqual(errors, []);
    console.log("PASS synthetic notes: persistence, focus, selection, cancel, late save, failure unlock and layout");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
