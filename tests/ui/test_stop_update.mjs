import test from "node:test";
import assert from "node:assert/strict";
import { createInstallations } from "../../project/static/console/installations.js";

for (const batch of [false, true]) {
  for (const accept of [false, true]) {
    test(`${batch ? "batch" : "single"} update: ${accept ? "confirm" : "cancel"} group stop`, async () => {
      const payload = { action: "install", id: "sample", version: "2", source: "local", sha256: "abc" };
      const candidate = { ...payload, title: "Sample" };
      const delayed = { delayed: true, can_stop_update: true, reason_code: "missing_update_guard",
        affected: ["child", "sample"], confirmation: "one-shot" };
      const prompts = [], posts = [], elements = {};
      const { install } = createInstallations({
        $: id => elements[id] ??= { setAttribute() {}, removeAttribute() {} },
        state: { modules: { installed: [{ id: "sample", version: "1" }], updates: [candidate] } },
        run: (_, action) => action(),
        notice: message => assert.fail(message),
        confirmAction: async (title, detail) => {
          prompts.push({ title, detail });
          return prompts.length === 1 || accept;
        },
        api: async (path, body) => {
          if (path === "modules") {
            posts.push({ ...body });
            return { job: posts.length };
          }
          assert.equal(path, "installations");
          return { job: {
            id: posts.length, state: "succeeded", module: payload.id, version: payload.version,
            phase: "完成", logs: [], result: posts.length === 1 ? delayed : { delayed: false },
          } };
        },
      });
      if (batch) {
        await elements["batch-update"].onclick({});
        assert.match(elements["batch-status"].textContent, accept ? /已更新 1/ : /已延迟 1/);
      } else {
        assert.equal((await install(candidate)).delayed, !accept);
      }
      assert.deepEqual(prompts.map(prompt => prompt.title), [
        batch ? "更新全部插件" : "升级插件", "停止并更新插件：sample",
      ]);
      assert.match(prompts.at(-1).detail, /是否停止相关插件并立即更新？.*child、sample/);
      const first = { ...payload, background: true };
      assert.deepEqual(posts, accept ? [first, { ...first, stop_update: true, confirmation: delayed.confirmation }] : [first]);
    });
  }
}
