import test from "node:test";
import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { runInNewContext } from "node:vm";

const source = await readFile(new URL("../../project/static/app.js", import.meta.url), "utf8");
const installer = source.slice(source.indexOf("let installationRead;"), source.indexOf('$("installation-cancel").onclick'));

for (const batch of [false, true]) {
  for (const accept of [false, true]) {
    test(`${batch ? "batch" : "single"} update: ${accept ? "confirm" : "cancel"} group stop`, async () => {
      const payload = { action: "install", id: "sample", version: "2", source: "local", sha256: "abc" };
      const delayed = { delayed: true, can_stop_update: true, reason_code: "missing_update_guard",
        affected: ["child", "sample"], confirmation: "one-shot" };
      const prompts = [], posts = [], elements = {};
      const context = {
        $: id => elements[id] ??= {},
        state: { updates: [payload] },
        run: (_, action) => action(),
        installationSeq: 0, committedInstallationSeq: 0, commitInstallation: () => true,
        confirmAction: async (title, detail) => {
          prompts.push(detail);
          return title === "更新全部插件" || accept;
        },
        api: async (path, body) => {
          if (path === "modules") {
            posts.push({ ...body });
            return { job: posts.length };
          }
          assert.equal(path, "installations");
          return { job: { id: posts.length, state: "succeeded", result: posts.length === 1 ? delayed : { delayed: false } } };
        },
      };
      runInNewContext(installer, context);
      if (batch) {
        await elements["batch-update"].onclick({});
        assert.match(elements["batch-status"].textContent, accept ? /已更新 1/ : /已延迟 1/);
      } else {
        assert.equal((await context.startInstallation(payload)).delayed, !accept);
      }
      assert.equal(prompts.length, batch ? 2 : 1);
      assert.match(prompts.at(-1), /是否停止相关插件并立即更新？.*child、sample/);
      const first = { ...payload, background: true };
      assert.deepEqual(posts, accept ? [first, { ...first, stop_update: true, confirmation: delayed.confirmation }] : [first]);
    });
  }
}
