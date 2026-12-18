// Run with Node.js and Playwright installed: node --test scripts/test-device-dialog.js
// All tool calls are intercepted inside the page. No device, VPN or keyring is used.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { pathToFileURL } = require("node:url");
const path = require("node:path");
const { chromium } = require(require.resolve("playwright", {paths:[path.resolve(__dirname, "../ui")]}));

test("LAN picker filters, returns to SSH draft and never logs in", async t => {
  const page = await openPanel(t, {width:390,height:760});
  await page.fill("#device-password","test");
  await page.click("#lan-pick");
  await page.fill("#lan-filter","0.3");
  assert.equal(await page.locator("#lan-results button").count(),1);
  await page.click("#lan-results button");
  assert.equal(await page.inputValue('[name="host"]'),"10.0.0.3");
  assert.equal(await page.inputValue("#device-password"),"");
  await page.click("#device-close");
  await page.click("#toggle-devices");
  await page.click("#lan-open");
  await page.click("#lan-refresh");
  await page.locator("#lan-results button.lan-new").click();
  assert.equal(await page.inputValue('[name="host"]'),"10.0.0.9");
  assert.equal(await page.evaluate(() => window.calls.includes("remote_connect")),false);
});

async function newPage(t, viewport) {
  const browser = await chromium.launch({ channel: process.env.RDA_BROWSER_CHANNEL || undefined });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport });
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  return page;
}

async function openPanel(t, viewport) {
  const page = await newPage(t, viewport);
  await page.addInitScript(() => {
    window.calls = [];
    const devices = [];
    window.openai = {
      async callTool(name, args) {
        window.calls.push(name);
        if (name === "remote_lan_neighbors") {
          const neighbors = ["10.0.0.2","10.0.0.3"].map(ip => ({ip,mac:"02:01:02:03:04:05"}));
          if (window.calls.filter(n => n === name).length === 3) neighbors.push({ip:"10.0.0.9",sources:["mDNS"],hostname:"board.local"});
          return {neighbors};
        }
        if (name === "remote_list_devices") return { devices: [...devices] };
        if (name === "remote_upsert_device") devices.push(args.device);
        if (name === "remote_connect") throw new Error("authentication failed");
        return {};
      },
    };
  });
  await page.goto(pathToFileURL(path.resolve(__dirname, "../ui/index.html")).href);
  await page.locator("#device-dialog").waitFor();
  return page;
}

async function toggle(page, id) {
  const input = page.locator("#" + id);
  const button = page.locator('[aria-controls="' + id + '"]');
  assert.equal(await input.getAttribute("type"), "password");
  await input.fill("example-only");
  await button.click();
  assert.equal(await input.getAttribute("type"), "text");
  assert.equal(await input.inputValue(), "example-only");
  assert.equal(await button.textContent(), "隐藏");
  await button.click();
  assert.equal(await input.getAttribute("type"), "password");
  assert.equal(await input.inputValue(), "example-only");
  await button.click();
}

async function expectCleared(page, id) {
  await page.waitForFunction(field => {
    const input = document.getElementById(field);
    return input.type === "password" && !input.value;
  }, id);
  assert.equal(await page.locator('[aria-controls="' + id + '"]').textContent(), "显示");
}

test("Cancel, close and Escape discard new profiles even with missing required fields", async t => {
  const page = await openPanel(t, { width: 320, height: 330 });
  const dialog = page.locator("#device-dialog");
  assert.equal(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth), true);
  await page.locator("#device-cancel").click();
  await dialog.waitFor({ state: "hidden" });
  await page.locator("#add").click();
  await page.locator('[name="name"]').fill("example");
  await page.locator("#device-cancel").click();
  await dialog.waitFor({ state: "hidden" });
  await page.locator("#add").click();
  await page.locator('[name="name"]').fill("example");
  await toggle(page, "device-password");
  await toggle(page, "device-admin-password");
  await page.locator('[name="remember_password"]').check();
  await page.locator('[name="workspace"]').focus();
  const bounds = await dialog.boundingBox();
  for (const id of ["device-close", "device-cancel"]) {
    const rect = await page.locator("#" + id).boundingBox();
    assert.ok(rect.y >= bounds.y && rect.y + rect.height <= bounds.y + bounds.height);
  }
  await page.locator("#device-close").click();
  await expectCleared(page, "device-password");
  await expectCleared(page, "device-admin-password");
  await page.locator("#add").click();
  assert.equal(await page.locator('[name="remember_password"]').isChecked(), false);
  await page.locator('[name="kind"]').selectOption("serial");
  await page.locator('[name="name"]').fill("example-serial");
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  await page.locator("#refresh").click();
  await page.waitForFunction(() => window.calls.filter(name => name === "remote_list_devices").length >= 2);
  assert.equal(await dialog.isVisible(), false);
  assert.deepEqual(await page.evaluate(() => window.calls.filter(name =>
    ["remote_upsert_device", "remote_store_credential", "remote_connect"].includes(name))), []);
});

test("Login prompt hides and clears the password, and Escape never repeats a previous submit", async t => {
  const page = await openPanel(t, { width: 960, height: 640 });
  await page.locator('[name="name"]').fill("example");
  await page.locator("#device-form button[type=submit]").click();
  await page.locator("#connect").click();
  await toggle(page, "secret-input");
  await page.locator("#secret-input").press("Enter");
  await expectCleared(page, "secret-input");
  const attempts = () => page.evaluate(() => window.calls.filter(name => name === "remote_connect").length);
  assert.equal(await attempts(), 2);
  await page.locator("#error-title", {hasText:"账号或密码可能有误"}).waitFor();
  await page.keyboard.press("Escape");
  await page.locator("#error-dialog").waitFor({state:"hidden"});
  for (const action of ["Escape", "cancel"]) {
    await page.locator("#connect").click();
    await toggle(page, "secret-input");
    const count = await attempts();
    if (action === "Escape") await page.keyboard.press(action);
    else await page.locator("#secret-cancel").click();
    await expectCleared(page, "secret-input");
    await page.waitForFunction(() => !document.getElementById("connect").disabled);
    assert.equal(await attempts(), count);
  }
});

// The standalone panel runs under a loopback origin. Intercept the entire origin
// before navigation so tests never contact an installed service or OS keyring.
async function editPanel(t, width = 960) {
  const page = await newPage(t, { width, height: 660 });
  const devices = [
    { id: "focus", name: "Active tab", kind: "ssh", host: "live.invalid",
      status: { connected: true, session_id: "live-1", cwd: "/tmp", kind: "ssh" } },
    { id: "stable-id", name: "测试板", kind: "ssh", host: "board.invalid", port: 2222,
      username: "developer", workspace: "/work/example", admin_username: "operator",
      auth_method: "password", privilege_mode: "sudo", password_ref: "login-ref", admin_password_ref: "admin-ref",
      updated_at: "2026-01-01T01:02:03.123456Z" },
    { id: "uart", name: "Serial", kind: "serial", serial_port: "/dev/ttyS3", baud_rate: 921600, data_bits: 7, parity: "E" },
    { id: "usb", name: "USB", kind: "adb", adb_serial: "OTG-302" },
  ];
  for (const device of devices) device.status ??= { kind: device.kind, connected: false };
  const calls = [], settings = {};
  let selection = { active_device_id: "focus", device_ids: ["stable-id"] };
  await page.route("**/*", async route => {
    const request = route.request();
    if (request.method() === "GET") {
      if (!request.isNavigationRequest()) return route.fulfill({ status: 204 });
      return route.fulfill({ path: path.resolve(__dirname, "../ui/index.html"), contentType: "text/html" });
    }
    assert.equal(request.headers()["x-rda-token"], "fixture");
    const { name, arguments: args } = request.postDataJSON();
    calls.push({ name, args });
    const result = (structuredContent, isError = false) => route.fulfill({ json: { result: { structuredContent, isError } } });
    if (name === "remote_list_devices") return result({ devices, target_selection: selection });
    if (name === "remote_set_target_selection") selection = args;
    if (name.endsWith("_target_selection")) return result({ selection });
    if (name === "remote_open_shell") return result({ shell_open: true, panel_token: "fixture-shell" });
    if (name === "remote_list_files") return result({ path: "/tmp", entries: [] });
    if (name === "remote_update_device") {
      if (settings.failure) return result({ error: settings.failure }, true);
      const current = devices.find(item => item.id === args.device.id);
      if (!current) return result({ error: "Unknown device id" }, true);
      Object.assign(current, args.device);
      return result({ device: current });
    }
    return result({});
  });
  await page.goto("http://127.0.0.1:12345/?standalone=1&token=fixture");
  const row = id => page.locator(`.device[data-device-id="${id}"]`);
  const dialog = page.locator("#device-dialog");
  const field = name => page.locator(`#device-form [name="${name}"]`);
  const submit = page.locator("#device-form button[type=submit]");
  const updates = () => calls.filter(call => call.name === "remote_update_device").map(call => call.args);
  const active = page.locator('.session-tab.active[data-device-id="focus"]');
  await active.waitFor();
  const edit = async id => {
    if (await page.locator("#sidebar").isHidden()) await page.locator("#toggle-devices").click();
    const button = row(id).locator(".device-edit");
    assert.match(await button.getAttribute("aria-label"), /编辑/);
    assert.equal(await row(id).evaluate(el => el.scrollWidth <= el.clientWidth), true);
    await button.click();
    await dialog.waitFor();
    assert.equal(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth), true);
    assert.equal(await field("name").inputValue(), devices.find(d => d.id === id).name);
  };
  const save = async () => {
    await submit.click();
    await dialog.waitFor({ state: "hidden" });
    await active.waitFor();
  };
  t.after(() => {
    const forbidden = ["remote_connect", "remote_disconnect", "remote_store_credential", "remote_upsert_device", "remote_remove_device"];
    assert.deepEqual(calls.map(c => c.name).filter(name => forbidden.includes(name)), []);
    assert.deepEqual(selection, { active_device_id: "focus", device_ids: ["stable-id"] });
  });
  return { page, row, dialog, field, submit, updates, edit, save, settings };
}

test("Narrow device drawer edits the named profile, cancels safely and keeps its identity and credentials on rename", async t => {
  const { page, row, dialog, field, edit, save, updates } = await editPanel(t, 320);
  await edit("stable-id");
  assert.ok(await page.locator("#edit-password-note").isVisible());
  for (const [name, value] of Object.entries({
    kind: "ssh", host: "board.invalid", port: "2222", username: "developer", admin_username: "operator",
    workspace: "/work/example", password: "", admin_password: "",
  })) assert.equal(await field(name).inputValue(), value);
  assert.ok(await field("remember_password").isChecked());
  assert.ok(await field("remember_admin").isChecked());
  await field("name").fill("Unsaved");
  await toggle(page, "device-password");
  await toggle(page, "device-admin-password");
  await page.keyboard.press("Escape");
  await dialog.waitFor({ state: "hidden" });
  await expectCleared(page, "device-password");
  await expectCleared(page, "device-admin-password");
  assert.equal(updates().length, 0);
  await edit("stable-id");
  await field("name").fill("开发板 · 二号");
  await save();
  assert.equal(updates().length, 1);
  const { device, password, admin_password } = updates()[0];
  assert.equal(updates()[0].expected_updated_at, "2026-01-01T01:02:03.123456Z");
  assert.deepEqual(device, { id: "stable-id", name: "开发板 · 二号" });
  assert.ok(!password && !admin_password);
  await row("stable-id").locator(".name", { hasText: "开发板 · 二号" }).waitFor({ state: "attached" });
  assert.equal(await row("stable-id").locator(".device-select").isChecked(), true);
  assert.equal(await page.locator(".device").count(), 4);
  await edit("stable-id");
  assert.ok(await field("remember_password").isChecked());
  assert.ok(await field("remember_admin").isChecked());
  await page.locator("#device-cancel").click();
  await dialog.waitFor({ state: "hidden" });
  await page.locator("#add").click();
  assert.ok(await page.locator("#edit-password-note").isHidden());
  assert.equal(await field("name").inputValue(), "");
  assert.equal(await field("host").inputValue(), "");
  assert.equal(await field("remember_password").isChecked(), false);
});

test("SSH edit retries after an error and submits replacement passwords outside the profile only", async t => {
  const { page, row, edit, save, field, submit, settings, updates } = await editPanel(t);
  await edit("stable-id");
  await field("name").fill("Updated board");
  await field("password").fill("test-login-replacement");
  await field("admin_password").fill("test-admin-replacement");
  settings.failure = "模拟凭据写入失败";
  await submit.click();
  await page.locator("#error-dialog", { hasText: settings.failure }).waitFor();
  await page.locator("#error-dialog button").click();
  assert.ok(await field("name").isVisible());
  assert.equal(await row("stable-id").locator(".name").textContent(), "测试板");
  settings.failure = "";
  await field("password").fill("test-login-replacement");
  await field("admin_password").fill("test-admin-replacement");
  await save();
  assert.equal(updates().length, 2);
  const args = updates().at(-1);
  assert.equal(args.device.id, "stable-id");
  assert.equal(args.password, "test-login-replacement");
  assert.equal(args.admin_password, "test-admin-replacement");
  assert.doesNotMatch(JSON.stringify(args.device), /replacement|"(?:admin_)?password":/);
  await row("stable-id").locator(".name", { hasText: "Updated board" }).waitFor();
  await expectCleared(page, "device-password");
  await expectCleared(page, "device-admin-password");
  await edit("stable-id");
  assert.equal(await field("password").inputValue(), "");
  assert.equal(await field("admin_password").inputValue(), "");
});

test("Serial and USB edits prefill their own fields and never connect or send SSH credentials", async t => {
  const { row, field, edit, save, updates } = await editPanel(t);
  await edit("uart");
  for (const [name, value] of Object.entries({
    kind: "serial", serial_port: "/dev/ttyS3", baud_rate: "921600", data_bits: "7", parity: "E",
  })) assert.equal(await field(name).inputValue(), value);
  assert.ok(await field("password").isHidden());
  await field("serial_port").fill("/dev/ttyS4");
  await field("baud_rate").fill("1500000");
  await save();
  await row("uart").locator(".meta", { hasText: "/dev/ttyS4" }).waitFor();
  await edit("usb");
  assert.equal(await field("kind").inputValue(), "adb");
  assert.equal(await field("adb_serial").inputValue(), "OTG-302");
  assert.ok(await field("serial_port").isHidden());
  await field("adb_serial").fill("OTG-303");
  await save();
  await row("usb").locator(".meta", { hasText: "OTG-303" }).waitFor();
  assert.deepEqual(updates().map(args => args.device.id), ["uart", "usb"]);
  assert.equal(updates()[0].device.baud_rate, 1500000);
  for (const args of updates()) assert.ok(!args.password && !args.admin_password);
});

test("A connected tab can be renamed without changing its target. One-time passwords stay in the panel", async t => {
  const { page, row, edit, field, save, updates } = await editPanel(t);
  await edit("focus");
  assert.ok(await page.locator("#edit-connected").isVisible());
  assert.ok(await field("host").isDisabled());
  assert.ok(await field("kind").isDisabled());
  assert.equal(await field("host").inputValue(), "live.invalid");
  await field("name").fill("在线设备");
  await save();
  await page.locator('.session-tab.active[data-device-id="focus"] .tab-name', { hasText: "在线设备" }).waitFor();
  assert.match(await page.locator("#target").textContent(), /live\.invalid/);
  assert.equal(await page.locator("#welcome-title").textContent(), "在线设备");
  assert.ok(await page.locator("#disconnect").isEnabled());
  assert.equal(updates()[0].device.id, "focus");

  await edit("stable-id");
  assert.ok(await page.locator("#edit-connected").isHidden());
  assert.ok(await field("host").isEnabled());
  await field("name").fill("One-time login");
  await field("password").fill("test-login-once");
  await field("admin_password").fill("test-admin-once");
  await field("remember_password").uncheck();
  await field("remember_admin").uncheck();
  await save();
  await row("stable-id").locator(".name", { hasText: "One-time login" }).waitFor();
  assert.deepEqual(updates().map(args => args.device.id), ["focus", "stable-id"]);
  assert.doesNotMatch(JSON.stringify(updates()), /test-login-once|test-admin-once/);
  await expectCleared(page, "device-password");
  await expectCleared(page, "device-admin-password");
});

test("Renaming to another device is rejected and a new SSH destination needs confirmation", async t => {
  const { page, edit, dialog, field, submit, updates, row } = await editPanel(t);
  await edit("stable-id");
  await field("name").fill("Active tab");
  await submit.click();
  await page.locator("#error-dialog").waitFor();
  await page.locator("#error-dialog button").click();
  assert.equal(updates().length, 0);
  await field("name").fill("新目标");
  await field("host").fill("next.invalid");
  await field("port").fill("2022");
  await submit.click();
  await page.locator("#confirm-dialog").waitFor();
  await page.keyboard.press("Escape");
  await page.locator("#confirm-dialog").waitFor({ state: "hidden" });
  assert.equal(updates().length, 0);
  assert.equal(await field("host").inputValue(), "next.invalid");
  await submit.click();
  await page.locator("#confirm-ok").click();
  await dialog.waitFor({ state: "hidden" });
  await row("stable-id").locator(".meta", { hasText: "next.invalid:2022" }).waitFor();
  assert.equal(updates().length, 1);
  assert.deepEqual(updates()[0].device, { id: "stable-id", name: "新目标", host: "next.invalid", port: 2022 });
});
