"use strict";
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require(
  process.env.TASKDOCK_PLAYWRIGHT ||
    (fs.existsSync(path.resolve(__dirname, "../output/tools/node_modules/playwright"))
      ? "../output/tools/node_modules/playwright"
      : "../output/browser-tools/node_modules/playwright"),
);

const REPO_ROOT = path.resolve(__dirname, "../..");
const PYTHON = fs.existsSync(path.join(REPO_ROOT, ".venv/Scripts/python.exe"))
  ? path.join(REPO_ROOT, ".venv/Scripts/python.exe")
  : "python";

const HARNESS_PY = `
import hashlib, json, shutil, socket, sys, tempfile, time, zipfile
from pathlib import Path
from types import SimpleNamespace
from waitress import serve

ROOT = Path(sys.argv[1])
sys.path.insert(0, str(ROOT / "project"))
from app import create_app
from module_runtime import package_path

with tempfile.TemporaryDirectory(prefix="taskdock-sr-ui-") as tmp:
    tmp_path = Path(tmp)
    catalog = tmp_path / "catalog"
    data = tmp_path / "data"
    (catalog / "packages").mkdir(parents=True)

    from module_runtime import package_path, version_tuple

    # Copy latest automation-workspace from real catalog so host dashboard boots cleanly.
    real_catalog = ROOT / "project" / "catalog"
    real_index = json.loads((real_catalog / "catalog.json").read_text(encoding="utf-8"))
    modules = []
    ws_rows = [row for row in real_index["modules"] if row["id"] == "automation-workspace"]
    if ws_rows:
        row = max(ws_rows, key=lambda r: version_tuple(r["version"]))
        rel = package_path(row)
        dest = catalog / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(real_catalog / rel, dest)
        modules.append(row)

    def add_inline(name, version, init_code, requires=()):
        meta = {"id": name, "version": version, "title": name, "api": 1, "requires": list(requires)}
        dest = catalog / package_path(meta)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("module.json", json.dumps(meta))
            zf.writestr("__init__.py", init_code)
        modules.append(dict(meta, sha256=hashlib.sha256(dest.read_bytes()).hexdigest()))

    add_inline("miyoushe-account", "1.1.4", """
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from module_runtime import Addon
import time

@dataclass(frozen=True)
class CollectedCode:
    value: str
    source: str
    expires_at: int | None = None
    title: str = ""
    content: str = ""
    published_at: int | None = None

class FakeAPIError(Exception):
    pass

class FakeClient:
    def live_codes(self, game, now):
        return [
            CollectedCode("SR48LIVE0001", "miyoushe", now + 43200, title="300星琼（前瞻码1）"),
            CollectedCode("SR48LIVE0002", "miyoushe", now + 43200, title=""),
            CollectedCode("SR48LIVE0003", "miyoushe", None, title="100星琼（未标有效期）"),
        ]

@contextmanager
def connect():
    yield FakeClient()

def create(context):
    api = SimpleNamespace(GAMES={"hkrpg_cn": SimpleNamespace(gid=6, name="崩坏：星穹铁道")}, APIError=FakeAPIError)
    return Addon(exports={"api": api, "connect": connect})
""")

    add_inline("mail-delivery", "1.3.12", """
from module_runtime import Addon
SENT = []
def send_v3(subject, content, *, recipients=None):
    SENT.append((subject, content))
    return "sent"
def create(context):
    return Addon(capabilities={"notification.mail.v3": send_v3}, exports={"sent": SENT})
""")

    sr_dir = ROOT / "project" / "modules_src" / "starrail-codes"
    sr_meta = json.loads((sr_dir / "module.json").read_text(encoding="utf-8"))
    sr_dest = catalog / package_path(sr_meta)
    sr_dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(sr_dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(sr_dir.rglob("*")):
            if f.is_file() and f.suffix in {".py", ".json", ".html", ".css", ".js", ".mjs", ".txt"}:
                zf.write(f, f.relative_to(sr_dir).as_posix())
    modules.append(dict(sr_meta, sha256=hashlib.sha256(sr_dest.read_bytes()).hexdigest()))
    (catalog / "catalog.json").write_text(json.dumps({"modules": modules}), encoding="utf-8")

    app = create_app(data, catalog, background=False, local_maintenance=True)
    hub = app.extensions["taskdock"]
    app.extensions["dock_manager"].save_settings({"check": False, "startup_check": False})
    for row in modules:
        hub.install("local", row["id"], row["version"], row["sha256"])
        hub.change(row["id"], "start")

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    print(f"READY {port}", flush=True)
    serve(app, host="127.0.0.1", port=port, threads=4)
`;

function startServer() {
  return new Promise((resolve, reject) => {
    const child = spawn(PYTHON, ["-X", "utf8", "-B", "-u", "-c", HARNESS_PY, REPO_ROOT], {
      cwd: REPO_ROOT,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stderr = "";
    const timer = setTimeout(() => {
      child.kill();
      reject(new Error("Harness server start timeout: " + stderr));
    }, 15000);
    child.stderr.on("data", (chunk) => {
      stderr += chunk.toString("utf8");
    });
    child.stdout.on("data", (chunk) => {
      const text = chunk.toString("utf8");
      const match = text.match(/READY (\d+)/);
      if (match) {
        clearTimeout(timer);
        resolve({ child, port: Number(match[1]) });
      }
    });
    child.on("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`Harness exited early (${code}): ${stderr}`));
    });
  });
}

async function main() {
  const { child, port } = await startServer();
  const base = `http://127.0.0.1:${port}`;
  const browser = await chromium.launch({ channel: "msedge", headless: true });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1000 },
    permissions: ["clipboard-read", "clipboard-write"],
  });
  const page = await context.newPage();
  page.setDefaultTimeout(15000);
  const errors = [];
  const passed = [];
  page.on("pageerror", (error) => errors.push(error.message));
  page.on("console", (message) => {
    if (message.type() === "error") errors.push(message.text());
  });
  const check = (name) => {
    passed.push(name);
    console.log("PASS", name);
  };
  const frame = () => page.frameLocator("#workspace");

  try {
    await page.goto(base + "/#plugin:starrail-codes");
    const miyousheGroup = page.locator('.navigation-group[data-group="miyoushe"]');
    await miyousheGroup.locator('[data-route="plugin:starrail-codes"][aria-current="page"]').waitFor();
    assert.deepEqual(
      await miyousheGroup.locator(".navigation-children button").allTextContents(),
      ["账号管理", "统计与日志", "星铁兑换码"],
    );
    assert.equal(await page.locator('#navigation > [data-route="stats"]').count(), 0);
    await frame().locator("#active-codes .codes-empty").waitFor();
    assert.equal(await frame().locator("#available-count").innerText(), "0");
    assert.match(await frame().locator("#active-codes").innerText(), /暂无可用兑换码/);
    check("empty state renders cleanly");

    // Manual check pulls 3 live codes and merges into 1 notification.
    await frame().locator("#check-now").click();
    await frame().locator("#active-codes .code-card").first().waitFor();
    assert.equal(await frame().locator("#active-codes .code-card").count(), 3);
    assert.equal(await frame().locator("#available-count").innerText(), "3");
    assert.match(await frame().locator("#active-codes").innerText(), /SR48LIVE0001/);
    assert.match(await frame().locator("#active-codes").innerText(), /前瞻兑换码/);
    assert.match(await frame().locator("#active-codes").innerText(), /未标注有效期/);
    check("manual check renders 3 codes with fallback title and expiry");

    // Copy button feedback + clipboard value check, plus fallback path check.
    const firstCard = frame().locator("#active-codes .code-card").filter({ hasText: "SR48LIVE0001" });
    await firstCard.getByRole("button", { name: "复制", exact: true }).click();
    await firstCard.getByRole("button", { name: "已复制" }).waitFor();
    const copiedText = await page.evaluate(() => navigator.clipboard.readText());
    assert.equal(copiedText, "SR48LIVE0001");

    const secondCard = frame().locator("#active-codes .code-card").filter({ hasText: "SR48LIVE0002" });
    await secondCard.evaluate(() => {
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: { writeText: () => Promise.reject(new Error("blocked")) },
      });
    });
    await secondCard.getByRole("button", { name: "复制", exact: true }).click();
    await secondCard.getByRole("button", { name: "已复制" }).waitFor();
    check("copy button updates feedback on both clipboard and fallback paths");

    // Claim moves code to archive; unclaim restores it.
    await firstCard.getByRole("button", { name: "标记已领" }).click();
    await frame().locator("#available-count").filter({ hasText: "2" }).waitFor();
    assert.equal(await frame().locator("#active-codes .code-card").count(), 2);
    assert.equal(await frame().locator("#archive-count").innerText(), "1");
    await frame().locator("#archive-details summary").click();
    const archivedCard = frame().locator("#archive-codes .code-card").filter({ hasText: "SR48LIVE0001" });
    await archivedCard.waitFor();
    await archivedCard.getByRole("button", { name: "撤销已领" }).click();
    await frame().locator("#available-count").filter({ hasText: "3" }).waitFor();
    assert.equal(await frame().locator("#archive-count").innerText(), "0");
    check("claim moves code to archive and unclaim restores it");

    // View switch + dirty form protection + settings save and reload persistence.
    await frame().getByRole("button", { name: "设置", exact: true }).click();
    await frame().locator("#settings-form").waitFor();
    await frame().locator('#settings-form [name="interval_hours"]').fill("24");
    // Trigger background status fetch via visibilitychange; dirty input must remain untouched.
    await frame().locator("html").evaluate(() => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await page.waitForTimeout(150);
    assert.equal(await frame().locator('#settings-form [name="interval_hours"]').inputValue(), "24");

    await frame().locator('#settings-form [name="interval_hours"]').fill("12");
    await frame().locator('#settings-form [name="email_enabled"]').uncheck();
    await frame().getByRole("button", { name: "保存设置" }).click();
    await frame().locator("#settings-status").filter({ hasText: /设置已保存/ }).waitFor();

    await page.reload();
    await frame().getByRole("button", { name: "设置", exact: true }).click();
    assert.equal(await frame().locator('#settings-form [name="interval_hours"]').inputValue(), "12");
    assert.equal(await frame().locator('#settings-form [name="email_enabled"]').isChecked(), false);
    check("settings switch, dirty protection, save, and reload persistence");

    // Dark theme & responsive viewports (1440, 760, 390) without horizontal overflow.
    await frame().getByRole("button", { name: "日常", exact: true }).click();
    for (const theme of ["dark", "light"]) {
      await frame().locator("html").evaluate((el, mode) => {
        el.dataset.theme = mode;
      }, theme);
      for (const width of [1440, 760, 390]) {
        await page.setViewportSize({ width, height: 900 });
        const overflow = await frame().locator("html").evaluate(
          (el) => el.scrollWidth > el.clientWidth + 1,
        );
        assert.equal(overflow, false, `horizontal overflow at ${theme} ${width}px`);
      }
    }
    check("dark/light themes and responsive viewports without overflow");

    assert.deepEqual(errors, []);
    console.log("ALL PASSED:", passed.length);
  } finally {
    await browser.close();
    child.kill();
  }
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
