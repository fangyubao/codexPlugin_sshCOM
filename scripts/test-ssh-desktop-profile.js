// All panel requests stay in the browser fixture. No credentials or sockets are used.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require(require.resolve("playwright", {paths:[path.resolve(__dirname, "../ui")]}));

async function panel(t, devices = []) {
  const browser = await chromium.launch({ channel: process.env.RDA_BROWSER_CHANNEL || undefined });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: {width:320, height:540} });
  page.setDefaultTimeout(7000);
  const errors = [], writes = [];
  page.on("pageerror", e => errors.push(e.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.route("**/*", async route => {
    const req = route.request();
    if (req.method() === "GET") {
      return req.isNavigationRequest()
        ? route.fulfill({ path:path.resolve(__dirname, "../ui/index.html"), contentType:"text/html" })
        : route.fulfill({ status:204 });
    }
    const { name, arguments:args } = req.postDataJSON();
    if (["remote_upsert_device", "remote_update_device", "remote_store_credential", "remote_connect", "remote_disconnect"].includes(name)) {
      writes.push({ name, args });
    }
    if (name === "remote_list_devices") return route.fulfill({ json:{ devices, target_selection:{ device_ids:[] } } });
    if (name === "remote_upsert_device") devices.push(args.device);
    if (name === "remote_update_device") {
      const device = devices.find(d => d.id === args.device.id);
      Object.assign(device, args.device);
      return route.fulfill({ json:{ device } });
    }
    return route.fulfill({ json:{} });
  });
  await page.goto("http://127.0.0.1:12345/?standalone=1&token=fixture");
  const field = name => page.locator('#device-form [name="' + name + '"]');
  async function edit(id) {
    if (!await page.isVisible("#sidebar")) await page.click("#toggle-devices");
    await page.locator('.device[data-device-id="' + id + '"] .device-edit').click();
    await page.click("#xpra-settings summary");
  }
  return { page, field, edit, writes };
}

test("new SSH profile enables all three desktop preferences by default, excluding other transports", async t => {
  const { page, field, writes } = await panel(t);
  await page.click("#xpra-settings summary");
  for (const pref of ["xpra_ssh", "xpra_reconnect", "xpra_follow"]) assert.ok(await field(pref).isChecked());
  for (const kind of ["serial", "adb"]) {
    await field("kind").selectOption(kind);
    assert.ok(await page.locator("#xpra-settings").isHidden());
    assert.ok(await field("xpra_ssh").isDisabled());
  }
  await field("kind").selectOption("ssh");
  await field("name").fill("Desktop Board");
  await field("host").fill("board.invalid");
  await page.click("#device-save");
  await page.locator("#device-dialog").waitFor({ state:"hidden" });
  assert.deepEqual(writes.map(w => w.name), ["remote_upsert_device"]);
  assert.deepEqual(writes[0].args.device.metadata.xpra, { url:"", ssh:true, reconnect:true, follow:true });
});

test("connected SSH profile edits desktop options without changing its credentials or session", async t => {
  const { page, field, edit, writes } = await panel(t, [{
    id:"board", name:"Board", kind:"ssh", host:"board.invalid", password_ref:"existing-password-ref",
    status:{ connected:true, device_id:"board", session_id:"ssh-session", kind:"ssh" },
  }]);
  await edit("board");
  assert.ok(await field("host").isDisabled());
  assert.ok(await field("xpra_ssh").isChecked());
  assert.ok(await page.locator("#device-dialog").evaluate(el => el.scrollWidth <= el.clientWidth));
  await field("xpra_url").fill("desktop.invalid:14500");
  await field("xpra_reconnect").uncheck();
  await field("xpra_ssh").uncheck();
  assert.ok(await field("xpra_reconnect").isDisabled());
  assert.ok(await field("xpra_follow").isEnabled());
  await page.click("#device-save");
  await page.locator("#device-dialog").waitFor({state:"hidden"});
  assert.deepEqual(writes.map(w => w.name), ["remote_update_device"]);
  const xpra = { url:"https://desktop.invalid:14500/", ssh:false, reconnect:false, follow:true };
  assert.deepEqual(writes[0].args.device, { id:"board", name:"Board", metadata:{xpra} });
  await edit("board");
  assert.equal(await field("xpra_url").inputValue(), xpra.url);
  assert.equal(await field("xpra_ssh").isChecked(), false);
  assert.equal(await field("xpra_reconnect").isChecked(), false);
});

test("desktop secrets never reach the API, custom desktop URL must be confirmed on SSH host change", async t => {
  const { page, field, edit, writes } = await panel(t, [{
    id:"board", name:"Board", kind:"ssh", host:"board.invalid",
    metadata:{ xpra:{ url:"https://gateway.invalid/desktop/" } },
  }]);
  await edit("board");
  await field("xpra_url").fill("https://login:example-secret@host.invalid/");
  await page.click("#device-save");
  await page.locator("#error-dialog").waitFor();
  assert.doesNotMatch(await page.textContent("#error-text"), /example-secret/);
  await page.click("#error-dialog button");
  await field("xpra_url").fill("https://gateway.invalid/desktop/");
  await field("host").fill("new.invalid");
  await page.click("#device-save");
  await page.locator("#confirm-dialog").waitFor();
  assert.match(await page.textContent("#confirm-text"), /gateway\.invalid/);
  await page.keyboard.press("Escape");
  await page.locator("#confirm-dialog").waitFor({state:"hidden"});
  assert.equal(writes.length, 0);
  await page.click("#device-save");
  await page.click("#confirm-ok");
  await page.locator("#device-dialog").waitFor({state:"hidden"});
  assert.equal(writes[0].args.device.metadata.xpra.url, "https://gateway.invalid/desktop/");
});
