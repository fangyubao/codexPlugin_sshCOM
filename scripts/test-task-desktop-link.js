// Real stdio MCP, HTTP task panel and two loopback SSH peers. Only HTML5 is a fixture.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const { createInterface } = require("node:readline");
const path = require("node:path");
const { chromium } = require(require.resolve("playwright", {paths:[path.resolve(__dirname, "../ui")]}));

test("desktop switches the MCP task's real SSH sessions and checked devices take precedence", { timeout:90000 }, async t => {
  const python = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");
  const child = spawn(python, ["-u", path.join(__dirname, "task_desktop_fixture.py")], {
    windowsHide:true, stdio:["pipe", "pipe", "ignore"],
  });
  const closed = once(child, "close");
  const lines = createInterface({input:child.stdout})[Symbol.asyncIterator]();
  let id = 0;
  async function call(name, args = {}) {
    const request = {jsonrpc:"2.0", id:++id, method:"tools/call", params:{name, arguments:args}};
    child.stdin.write(JSON.stringify(request) + "\n");
    const {value} = await lines.next();
    assert.ok(value, "Task fixture stopped unexpectedly");
    const reply = JSON.parse(value);
    assert.equal(reply.id, id);
    assert.ok(reply.result && !reply.result.isError, name + " failed");
    return reply.result;
  }
  let browser;
  t.after(async () => {
    await browser?.close();
    child.stdin.end();
    const timeout = setTimeout(() => child.kill(), 5000);
    try { assert.equal((await closed)[0], 0); } finally { clearTimeout(timeout); }
  });

  const url = (await call("remote_open_panel"))._meta.remote_web.url;
  browser = await chromium.launch({channel:process.env.RDA_BROWSER_CHANNEL || undefined});
  const page = await browser.newPage();
  page.setDefaultTimeout(12000);
  await page.route(/^https:\/\/(?:alpha|beta)\.invalid\//, route =>
    route.fulfill({contentType:"text/html", body:'<p id="ready">Desktop</p>'}));
  await page.goto(url).catch(() => { throw new Error("Could not open the task panel"); });
  const check = name => page.locator('[data-device-id="' + name + '"] .device-select');
  const tab = name => page.locator("#desktop-tabs button", {hasText:name});
  async function verifyFocus(name, checked = []) {
    await page.locator('#desktop-link-status[data-state="live"]', {hasText:name}).waitFor();
    const limit = Date.now() + 6000;
    do {
      const {selection} = (await call("remote_get_target_selection")).structuredContent;
      if (selection.active_device_id === name && selection.active_target?.connected &&
          JSON.stringify(checked) === JSON.stringify(selection.device_ids)) {
        assert.equal(selection.agent_scope, checked.length ? "checked" : "focused");
        assert.deepEqual(selection.agent_targets.map(d => d.device_id), checked.length ? checked : [name]);
        assert.equal(selection.agent_session_ids.length, 1);
        return selection.active_target.session_id;
      }
      await new Promise(resolve => setTimeout(resolve, 60));
    } while (Date.now() < limit);
    assert.fail("MCP focus did not follow " + name);
  }

  await check("alpha").waitFor();
  const sessions = {};
  for (const name of ["alpha", "beta"]) {
    await page.click(name === "alpha" ? "#desktop-launch" : "#desktop-new");
    await page.fill("#desktop-url", "https://" + name + ".invalid/");
    assert.equal(await page.inputValue("#desktop-device"), name);
    assert.ok(await page.isChecked("#desktop-ssh"));
    await page.click("#desktop-submit");
    await page.frameLocator("iframe:visible").locator("#ready").waitFor();
    sessions[name] = await verifyFocus(name);
    const result = await call("remote_exec", {session_id:sessions[name], command:"hostname"});
    assert.equal(result.structuredContent.stdout, name);
  }
  assert.notEqual(sessions.alpha, sessions.beta);
  await tab("alpha").click();
  assert.equal(await verifyFocus("alpha"), sessions.alpha);
  await page.click("#desktop-hide");
  await check("alpha").check();
  await check("offline").check();
  await page.click("#desktop-launch");
  await tab("beta").click();
  assert.equal(await verifyFocus("beta", ["alpha", "offline"]), sessions.beta);
  const batch = (await call("remote_exec_batch", {command:"hostname"})).structuredContent;
  assert.deepEqual(batch.results.map(r => [r.device_id, r.status]), [["alpha", "ok"], ["offline", "not_connected"]]);
  assert.equal(batch.results[0].stdout, "alpha");
  await page.click("#desktop-hide");
  await check("offline").uncheck();
  await check("alpha").uncheck();
  await page.click("#desktop-launch");
  assert.equal(await verifyFocus("beta"), sessions.beta);
});
