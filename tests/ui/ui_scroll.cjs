"use strict";
// Run against scripts/dev_server.py --demo.
const assert = require("node:assert/strict");
const { chromium } = require(process.env.TASKDOCK_PLAYWRIGHT || "playwright");

async function main() {
  const base = process.env.TASKDOCK_UI_TEST_URL || "http://127.0.0.1:8776";
  assert.match(base, /^http:\/\/127\.0\.0\.1:\d+$/);
  const browser = await chromium.launch({ channel: "msedge", ignoreDefaultArgs: ["--hide-scrollbars"] });
  try {
    for (const width of [1440, 760, 390]) {
      const page = await browser.newPage({ viewport: { width, height: 620 } });
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      await page.goto(base + "/#plugins");
      await page.locator("#installed article").first().waitFor();
      const header = page.locator(".content > header");
      const initial = await header.boundingBox();
      const content = page.locator("#page-content");
      await content.evaluate(element => { element.scrollTop = element.scrollHeight; });
      assert.ok(await content.evaluate(element => element.scrollTop > 0));
      assert.deepEqual(await header.boundingBox(), initial);
      assert.equal(await page.evaluate(() => document.scrollingElement.scrollHeight), 620);
      if (width === 1440) {
        await page.evaluate(() => {
          const extensionStyles = new CSSStyleSheet();
          extensionStyles.replaceSync("@layer darkreader { * { scrollbar-color: #454a4d #202324; } }");
          document.adoptedStyleSheets = [...document.adoptedStyleSheets, extensionStyles];
        });
        await page.locator('nav [data-route="about"]').click();
        await page.locator("#about-events .framework-release").first().waitFor();
        assert.equal(await content.evaluate(element => getComputedStyle(element).scrollbarColor), "auto");
        await content.evaluate(element => { element.scrollTop = element.scrollHeight; });
        const active = page.locator("#page-content.scroll-active");
        const bounds = await content.boundingBox();
        assert.equal(bounds.x + bounds.width, width);
        const clip = { x: width - 7, y: bounds.y, width: 7, height: bounds.height };
        await page.emulateMedia({ reducedMotion: "no-preference" });
        const duration = () => content.evaluate(element => getComputedStyle(element).transitionDuration);
        await active.waitFor();
        assert.equal(await duration(), "0.16s");
        await active.waitFor({ state: "detached", timeout: 2500 });
        assert.equal(await duration(), "0.28s");
        await page.emulateMedia({ reducedMotion: "reduce" });
        await content.evaluate(element => { element.scrollTop = 1; });
        await active.waitFor();
        assert.equal(await duration(), "0s");
        const shown = await page.screenshot({ clip });
        await active.waitFor({ state: "detached", timeout: 2500 });
        const hidden = await page.screenshot({ clip });
        const [visiblePixels, hiddenPixels] = await page.evaluate(async (images) => {
          return Promise.all(images.map(async (bytes) => {
            const bitmap = await createImageBitmap(new Blob([new Uint8Array(bytes)], { type: "image/png" }));
            const canvas = new OffscreenCanvas(bitmap.width, bitmap.height);
            const ctx = canvas.getContext("2d");
            ctx.drawImage(bitmap, 0, 0);
            const pixel = (x, y) => [...ctx.getImageData(x, y, 1, 1).data];
            return {
              topCorner: pixel(0, 0), topMiddle: pixel(3, 2),
              thumbEdge: pixel(6, 20), track: pixel(3, bitmap.height - 20),
              bottom: pixel(3, bitmap.height - 3),
            };
          }));
        }, [Array.from(shown), Array.from(hidden)]);
        assert.ok(Object.values(hiddenPixels).every(pixel => pixel.join() === hiddenPixels.track.join()));
        assert.deepEqual(visiblePixels.topCorner, hiddenPixels.track);
        assert.deepEqual(visiblePixels.track, hiddenPixels.track);
        assert.deepEqual(visiblePixels.bottom, hiddenPixels.track);
        assert.notDeepEqual(visiblePixels.topMiddle, hiddenPixels.track);
        assert.notDeepEqual(visiblePixels.thumbEdge, hiddenPixels.track);
        await page.mouse.move(clip.x - 4, clip.y + 20);
        await active.waitFor();
        await page.mouse.move(clip.x + 5, clip.y + 20);
        await page.mouse.down();
        await page.mouse.move(clip.x + 5, clip.y + 120, { steps: 6 });
        await page.mouse.up();
        assert.ok(await content.evaluate(element => element.scrollTop > 1));
        await page.mouse.move(clip.x - 50, clip.y + 20);
        const dialog = page.locator("#plugin-dialog");
        await dialog.evaluate(element => {
          const fixture = document.createElement("div");
          fixture.style.height = "900px";
          element.append(fixture);
          element.showModal();
          element.scrollTop = 120;
        });
        const dialogActive = page.locator("#plugin-dialog.scroll-active");
        await dialogActive.waitFor();
        await dialogActive.waitFor({ state: "detached", timeout: 2500 });
        await dialog.evaluate(element => {
          element.close();
          element.lastElementChild.remove();
        });
      }

      const mobileMenu = page.locator("#open-navigation");
      if (width <= 760) {
        await mobileMenu.click();
        assert.equal(await mobileMenu.getAttribute("aria-expanded"), "true");
        await page.keyboard.press("Escape");
        assert.equal(await mobileMenu.getAttribute("aria-expanded"), "false");
        await mobileMenu.click();
      }
      const miyoushe = page.locator('.navigation-group[data-group="miyoushe"]');
      await miyoushe.locator(".navigation-toggle").click();
      await miyoushe.locator('[data-route="stats"]').click();
      const frame = page.frameLocator("#workspace");
      await frame.locator("html.taskdock-scrollbar").waitFor({ state: "attached" });
      const frameBounds = await page.locator("#workspace").boundingBox();
      assert.equal(frameBounds.x + frameBounds.width, width);
      await frame.locator('[data-stats-tab="logs"]').click();
      await frame.locator("#activity").evaluate(element => {
        for (let n = 0; n < 70; n++) {
          const row = document.createElement("li");
          row.textContent = "Scroll fixture";
          element.append(row);
        }
        element.lastElementChild.scrollIntoView({ block: "end" });
      });
      const scroll = await frame.locator("#activity").evaluate(element => ({
        overflow: getComputedStyle(element).overflowY,
        top: window.scrollY,
        horizontal: document.scrollingElement.scrollWidth - document.documentElement.clientWidth,
        scrollbar: getComputedStyle(document.documentElement, "::-webkit-scrollbar").width,
      }));
      assert.equal(scroll.overflow, "visible");
      assert.ok(scroll.top > 0);
      await frame.locator("html.taskdock-scrollbar.scroll-active").waitFor({ state: "attached" });
      assert.equal(scroll.horizontal, 0);
      assert.equal(scroll.scrollbar, "7px");
      assert.equal((await header.boundingBox()).y, initial.y);
      assert.equal(await content.evaluate(element => element.scrollTop), 0);

      await page.evaluate(() => { location.hash = "settings/mail"; });
      await frame.locator("#mail").waitFor();
      assert.ok((await page.locator("#workspace").boundingBox()).height > 200);
      assert.deepEqual(errors, []);
      console.log("PASS", width, "fixed header, plugin scroll, navigation and mail settings");
      await page.close();
    }
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
