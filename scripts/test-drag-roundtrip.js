// Requires the built panel, Python with the server dependencies, tar and Playwright.
// Run with node --test scripts/test-drag-roundtrip.js from the plugin directory.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const path = require("node:path");
const { createInterface } = require("node:readline");
const { chromium } = require(require.resolve("playwright", { paths:[path.resolve(__dirname, "../ui")] }));

test("drag a large file and nested folder through the local web UI and SSH; verify all SHA-256 hashes", async t => {
  const browser = await chromium.launch({channel:process.env.RDA_BROWSER_CHANNEL || undefined});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:1200, height:760}});
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const child = spawn(process.env.PYTHON || "python", [path.join(__dirname, "drag_transfer_fixture.py")],
    {windowsHide:true, stdio:["pipe", "pipe", "inherit"]});
  const exit = once(child, "close");
  const messages = createInterface({input:child.stdout})[Symbol.asyncIterator]();
  t.after(async () => {
    child.stdin.end();
    assert.equal((await exit)[0], 0, "SSH fixture failed");
  });
  const { url, names } = JSON.parse((await messages.next()).value);
  await page.goto(url);
  for (const [index, name] of names.entries()) {
    if (index === 1) {
      // The narrow sidebar initially shows only the terminal.
      await page.setViewportSize({width:390, height:720});
      await page.locator('#view-tabs [data-view="files"]').click();
    }
    const entry = page.locator("#tree .entry").filter({hasText:name});
    await entry.dragTo(page.locator("#download-drop"));
    child.stdin.write("dropped\n");
    const status = page.locator("#transfer-description");
    await status.filter({hasText:new RegExp(`已完成 · ${index + 1} 个文件|传输异常`)}).waitFor();
    assert.match(await status.innerText(), /^已完成/);
  }
  child.stdin.write("verify\n");
  assert.equal((await messages.next()).value, "verified");
  assert.deepEqual(errors, []);
});
