// Exercise the built panel using a local Web API and remote HTML5 pages intercepted
// by Playwright. No saved devices, credentials or real network sockets are used.
const { test, before, after } = require("node:test");
const assert = require("node:assert/strict");
const { setTimeout: delay } = require("node:timers/promises");
const path = require("node:path");
const { chromium } = require(require.resolve("playwright", {paths:[path.resolve(__dirname, "../ui")]}));

let browser;
before(async () => { browser = await chromium.launch({channel:process.env.RDA_BROWSER_CHANNEL || undefined}); });
after(async () => { await browser?.close(); });

const profiles = [
  {id:"a", name:"Alpha", kind:"ssh", host:"alpha.invalid", username:"alice"},
  {id:"b", name:"Bravo", kind:"ssh", host:"bravo.invalid", username:"bob"},
  {id:"c", name:"Charlie", kind:"ssh", host:"shared.invalid", username:"charlie",
    metadata:{xpra:{url:"https://gateway.invalid/c/", ssh:true, reconnect:false, follow:true}}},
  {id:"d", name:"Delta", kind:"ssh", host:"shared.invalid", username:"delta",
    metadata:{xpra:{url:"https://gateway.invalid/d/", ssh:false, reconnect:false, follow:false}}},
  {id:"uart", name:"Console", kind:"serial", serial_port:"COM99"},
];
const alpha = "https://alpha.invalid:14500/";
const bravo = "https://bravo.invalid:14500/";
const failure = error => ({isError:true, structuredContent:{error}});

async function until(condition, description, timeout = 6500) {
  const end = Date.now() + timeout;
  while (!condition()) {
    if (Date.now() >= end) assert.fail("Timed out waiting for " + description);
    await delay(25);
  }
}

async function fixture(t) {
  const page = await browser.newPage({ viewport:{width:1060,height:700} });
  const origin = "http://127.0.0.1:52842";
  const errors = [], calls = [], frames = [], sessions = new Map(), overrides = {};
  let serial = 0, selection = { device_ids:[], active_device_id:"" };
  const args = name => calls.filter(call => call.name === name).map(call => call.args);
  const connects = () => args("remote_connect").map(a => a.device_id);
  const getSession = id => [...sessions.values()].find(session => session.session_id === id);
  const handle = async (name, params) => {
    calls.push({name, args:params});
    const result = await overrides[name]?.(params);
    if (result !== undefined) return result;
    switch (name) {
      case "remote_list_devices":
        return {devices:profiles.map(profile => ({...profile, status:sessions.get(profile.id) || {connected:false}})),
          target_selection:selection};
      case "remote_get_target_selection": return selection;
      case "remote_set_target_selection":
        selection = {...selection, ...params};
        return {selection};
      case "remote_connect": {
        const {device_id} = params;
        const profile = profiles.find(p => p.id === device_id);
        if (profile?.kind !== "ssh") return failure("Unknown SSH device");
        if (!sessions.has(device_id)) sessions.set(device_id, {
          device_id, kind:"ssh", connected:true, session_id:"ssh-" + device_id + "-" + (++serial), cwd:"/work",
        });
        return sessions.get(device_id);
      }
      case "remote_session_status": return getSession(params.session_id) || {connected:false};
      case "remote_open_shell": return {
        structuredContent:{session_id:params.session_id, shell_open:true},
        _meta:{remote_shell:{panel_token:"panel-"+params.session_id}},
      };
      case "remote_disconnect": {
        const session = getSession(params.session_id);
        if (session) sessions.delete(session.device_id);
        return {session_id:params.session_id, disconnected:true};
      }
      case "remote_shell_read": return getSession(params.session_id) ? {output:""} : failure("session is disconnected");
      case "remote_list_files": return {path:"/work",entries:[]};
      case "remote_proxy_status": return {active:false,status:"stopped"};
      case "remote_xpra_check": return {state:"ready",system:"Linux",summary:"依赖齐全"};
      default: return {};
    }
  };
  page.setDefaultTimeout(6500);
  page.on("pageerror", error => errors.push(error.message));
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  await page.route("**/*", async route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin !== origin) {
      frames.push(url.href);
      if (req.headers()["x-rda-token"] || req.headers().referer) errors.push("Panel data reached desktop");
      return route.fulfill({contentType:"text/html", body:'<input id="remote-key">'});
    }
    if (req.method() === "GET") {
      return route.fulfill({path:path.resolve(__dirname, "../ui/index.html"), contentType:"text/html"});
    }
    if (req.headers()["x-rda-token"] !== "fixture") errors.push("Missing panel capability");
    const {name, arguments:params} = req.postDataJSON();
    const payload = await handle(name, params || {});
    await route.fulfill({json:{result:payload.structuredContent ? payload : {structuredContent:payload}}});
  });
  await page.goto(origin + "/?standalone=1&task=1&token=fixture");
  await page.locator('.device[data-device-id="a"]').waitFor();
  const form = async () => {
    await page.click(await page.isVisible("#desktop-view") ? "#desktop-new" : "#desktop-launch");
    await page.locator("#desktop-address").waitFor();
  };
  const submit = async () => {
    await page.click("#desktop-submit");
    await page.locator("#desktop-address").waitFor({state:"hidden"});
    await page.frameLocator("#desktop-frames iframe:visible").locator("#remote-key").waitFor();
  };
  const open = async url => {
    await form();
    await page.fill("#desktop-url", url);
    await submit();
  };
  const tab = n => page.locator("#desktop-tabs button").nth(n).click();
  const linked = async id => {
    const name = profiles.find(profile => profile.id === id).name;
    await until(() => selection.active_device_id === id && sessions.has(id) &&
      args("remote_open_shell").some(a => a.session_id === sessions.get(id).session_id), "SSH focus for " + name);
    if (!selection.device_ids.length) await page.locator("#desktop-agent", {hasText:name}).waitFor();
  };
  return { page, args, connects, frames, sessions, overrides, form, submit, open, tab, linked,
    selection:() => selection };
}

test("unique address links SSH by default, switching and closing desktop clients reuse live sessions", async t => {
  const {page, form, submit, open, linked, tab, connects, args, frames} = await fixture(t);
  await form();
  await page.fill("#desktop-url", alpha);
  assert.equal(await page.inputValue("#desktop-device"), "a");
  for (const option of ["ssh","reconnect","follow"]) assert.ok(await page.isChecked("#desktop-" + option));
  assert.deepEqual(connects(), []);
  await submit();
  await linked("a");
  await page.locator("#desktop-link-status", {hasText:/已连接|在线/}).waitFor();
  await open(bravo);
  await linked("b");
  await tab(0);
  await linked("a");
  await page.click("#desktop-close");
  await linked("b");
  await page.click("#desktop-close");
  await page.locator("#desktop-view").waitFor({state:"hidden"});
  assert.deepEqual(connects(), ["a","b"]);
  assert.deepEqual(args("remote_disconnect"), []);
  assert.deepEqual(frames, [alpha, bravo]);
  assert.equal(await page.locator(".session-tab .dot.good").count(), 2);
});

test("saved endpoint and settings are reused, while aliases and opt-out never guess an SSH identity", async t => {
  const {page, form, submit, open, linked, selection, connects} = await fixture(t);
  await form();
  assert.equal(await page.locator('#desktop-device option[value="uart"]').count(), 0);
  await page.selectOption("#desktop-device", "d");
  assert.equal(await page.inputValue("#desktop-url"), "https://gateway.invalid/d/");
  for (const option of ["ssh","reconnect","follow"]) assert.equal(await page.isChecked("#desktop-" + option), false);
  await submit();
  await open("https://gateway.invalid/c/");
  await linked("c");
  assert.deepEqual(connects(), ["c"]);
  await form();
  await page.fill("#desktop-url", "https://shared.invalid:14500/");
  assert.equal(await page.inputValue("#desktop-device"), "");
  await submit();
  await until(() => !selection().active_device_id, "ambiguous address to clear stale target");
  await open("https://unknown.invalid/");
  await form();
  await page.selectOption("#desktop-device", "b");
  await page.uncheck("#desktop-ssh");
  await submit();
  assert.deepEqual(connects(), ["c"]);
  assert.notEqual(selection().active_device_id, "c");
});

test("explicit device checkboxes override desktop focus until cleared", async t => {
  const {page, open, tab, selection, linked, args, sessions} = await fixture(t);
  const checkbox = id => page.locator('.device[data-device-id="'+id+'"] .device-select');
  await checkbox("a").check();
  await checkbox("c").check();
  await until(() => selection().device_ids.length === 2, "multi-selection");
  await page.click("#connect-selected");
  await page.locator("#connect-selected:enabled").waitFor();
  await until(() => sessions.has("a") && sessions.has("c"), "both checked sessions");
  const before = args("remote_set_target_selection").length;
  await open(alpha);
  await open(bravo);
  await linked("b");
  await page.locator("#desktop-agent", {hasText:/多选|所选|批量|2/}).waitFor();
  await tab(0);
  await linked("a");
  await tab(1);
  await linked("b");
  assert.deepEqual(selection().device_ids, ["a","c"]);
  for (const update of args("remote_set_target_selection").slice(before)) {
    assert.deepEqual(update.device_ids, ["a","c"]);
  }
  await page.click("#desktop-hide");
  await page.click("#batch-command");
  await page.fill("#batch-command-input", "uname -s");
  await page.click("#batch-run");
  await until(() => args("remote_exec_batch").length > 0, "frozen session list");
  const [batch] = args("remote_exec_batch");
  assert.deepEqual(batch.session_ids, [sessions.get("a").session_id, sessions.get("c").session_id]);
  await page.click("#batch-close");
  await checkbox("a").uncheck();
  await checkbox("c").uncheck();
  await until(() => !selection().device_ids.length, "clearing selection");
  await page.click("#desktop-launch");
  await linked("b");
  await tab(0);
  await linked("a");
});

test("failed SSH never falls back to a previous session and retry keeps the desktop loaded", async t => {
  const {page, open, linked, overrides, selection, connects, frames} = await fixture(t);
  await open(alpha);
  await linked("a");
  overrides.remote_connect = ({device_id}) => device_id === "b" ? failure("Connection refused") : undefined;
  await open(bravo);
  await page.locator("#desktop-retry").waitFor();
  await until(() => selection().active_device_id === "b", "failed host to replace old focus");
  const input = page.frameLocator("#desktop-frames iframe:visible").locator("#remote-key");
  await input.fill("desktop still works");
  delete overrides.remote_connect;
  await page.click("#desktop-retry");
  await linked("b");
  assert.equal(await input.inputValue(), "desktop still works");
  assert.deepEqual(connects(), ["a","b","b"]);
  assert.deepEqual(frames, [alpha,bravo]);
});

test("saved SSH device connects on click and replaces rejected credential only after success", async t => {
  const original = profiles[0];
  profiles[0] = {...original, password_ref:"fixture-ref", auth_method:"password"};
  t.after(()=>{profiles[0]=original;});
  const {page,args,overrides} = await fixture(t);
  overrides.remote_connect = p => p.password === "new-fixture" ? undefined : failure("Authentication failed");
  overrides.remote_update_device = () => ({device:profiles[0]});
  if (!await page.isVisible("#sidebar")) await page.click("#toggle-devices");
  await page.click('.device[data-device-id="a"] .info');
  await page.locator("#secret-dialog").waitFor();
  assert.match(await page.textContent("#secret-title"), /账号或密码可能有误/);
  assert.match(await page.textContent("#secret-note"), /已自动尝试保存的密码/);
  assert.equal(await page.isChecked("#secret-remember"),true);
  assert.equal(args("remote_connect").length,1);
  assert.equal(args("remote_connect")[0].password,undefined);
  assert.deepEqual(args("remote_update_device"),[]);
  await page.fill("#secret-input","new-fixture");
  await page.click("#secret-form [type=submit]");
  await until(()=>args("remote_open_shell").length===1,"connected");
  assert.deepEqual(args("remote_update_device"),[{device:{id:"a"},password:"new-fixture"}]);
});

test("missing keyring entry is distinguished from invalid credentials", async t => {
  const original = profiles[0];
  profiles[0] = {...original, password_ref:"fixture-ref",auth_method:"password"};
  t.after(()=>{profiles[0]=original;});
  const {page,open,overrides} = await fixture(t);
  overrides.remote_connect = () => failure("本机凭据库未能读取已保存的 SSH 密码。");
  await open(alpha);
  await page.locator("#secret-title",{hasText:"无法读取已保存的 SSH 密码"}).waitFor();
  assert.doesNotMatch(await page.textContent("#secret-note"), /未通过服务器验证/);
});

test("first linkage keeps SSH trust and password prompts separate from Xpra", async t => {
  const {page, open, linked, overrides, args, frames} = await fixture(t);
  overrides.remote_connect = params => {
    if (!params.trust_on_first_use) return failure("Unknown SSH host key");
    if (!params.password) return failure("Authentication failed");
  };
  await open(alpha);
  await page.locator("#confirm-text", {hasText:"Alpha"}).waitFor();
  assert.equal(args("remote_connect").length, 1);
  assert.equal(args("remote_connect")[0].trust_on_first_use, false);
  await page.click("#confirm-ok");
  await page.locator("#secret-title", {hasText:"Alpha"}).waitFor();
  await page.fill("#secret-input", "example-only");
  await page.click("#secret-form [type=submit]");
  await linked("a");
  assert.deepEqual(args("remote_connect").map(a => a.device_id), ["a","a","a"]);
  assert.ok(args("remote_connect").slice(1).every(a => a.trust_on_first_use));
  assert.equal(args("remote_connect").at(-1).password, "example-only");
  assert.deepEqual(args("remote_store_credential"), []);
  assert.deepEqual(frames, [alpha]);
  assert.equal(await page.locator("#desktop-frames iframe").getAttribute("src"), alpha);
});

test("failed shell startup releases the new SSH session and retry opens a fresh one", async t => {
  const {page, open, linked, overrides, sessions, args, frames} = await fixture(t);
  await open(alpha);
  await linked("a");
  const existing = sessions.get("a").session_id;
  overrides.remote_open_shell = () => failure("Shell refused");
  await open(bravo);
  await page.locator("#desktop-retry").waitFor();
  const failed = args("remote_open_shell").at(-1).session_id;
  await until(() => !sessions.has("b"), "failed shell session cleanup");
  assert.deepEqual(args("remote_disconnect").map(a => a.session_id), [failed]);
  assert.equal(sessions.get("a").session_id, existing);
  delete overrides.remote_open_shell;
  await page.click("#desktop-retry");
  await linked("b");
  assert.notEqual(sessions.get("b").session_id, failed);
  assert.deepEqual(frames, [alpha,bravo]);
});

test("turning off follow and reconnect still allows an independent SSH login", async t => {
  const {page, open, linked, form, submit, sessions, selection, args, connects} = await fixture(t);
  await open(alpha);
  await linked("a");
  await form();
  await page.selectOption("#desktop-device", "c");
  assert.equal(await page.isChecked("#desktop-reconnect"), false);
  await page.uncheck("#desktop-follow");
  await submit();
  await page.locator("#desktop-link-status", {hasText:"Charlie"}).waitFor();
  await page.locator('#desktop-link-status[data-state="live"]').waitFor();
  await page.locator("#desktop-agent", {hasText:"Alpha"}).waitFor();
  assert.equal(selection().active_device_id, "a");
  const lost = sessions.get("c").session_id;
  sessions.delete("c");
  await until(() => args("remote_session_status").some(a => a.session_id === lost), "detect a background disconnect");
  await page.locator("#desktop-retry").waitFor();
  assert.equal(selection().active_device_id, "a");
  await delay(1650);
  assert.deepEqual(connects(), ["a","c"]);
  assert.equal(await page.isVisible("#secret-dialog"), false);
});

test("automatic retry never shows a password prompt over the active desktop", async t => {
  const {page, open, linked, overrides, sessions, connects} = await fixture(t);
  await open(alpha);
  await linked("a");
  overrides.remote_connect = () => failure("Authentication failed");
  sessions.delete("a");
  await until(() => connects().length === 2, "silent reconnection", 14000);
  await page.locator("#desktop-retry").waitFor();
  assert.equal(await page.isVisible("#secret-dialog"), false);
  assert.deepEqual(connects(), ["a","a"]);
});

test("a late SSH reply cannot take back Agent focus after a switch", async t => {
  const {page, open, linked, overrides, selection, tab, connects} = await fixture(t);
  await open(alpha);
  await linked("a");
  let release;
  const suspended = new Promise(resolve => { release = resolve; });
  overrides.remote_connect = ({device_id}) => device_id === "b" ? suspended : undefined;
  try {
    await open(bravo);
    await until(() => connects().includes("b"), "pending Bravo request");
    await tab(0);
  } finally {
    release();
  }
  await linked("a");
  // Allow the delayed response and the ordinary debounced target write to settle.
  await delay(300);
  assert.equal(selection().active_device_id, "a");
  assert.equal(await page.locator("#desktop-frames iframe:visible").getAttribute("src"), alpha);
  assert.deepEqual(connects(), ["a","b"]);
});

test("a slow target update cannot overwrite a more recent desktop switch", async t => {
  const {open, linked, overrides, selection, tab} = await fixture(t);
  await open(alpha);
  await linked("a");
  let release, pending = false;
  const suspended = new Promise(resolve => { release = resolve; });
  const writes = [];
  overrides.remote_set_target_selection = async ({active_device_id:id}) => {
    if (id === "b") {
      pending = true;
      await suspended;
    }
    writes.push(id);
  };
  try {
    await open(bravo);
    await until(() => pending, "pending Bravo target update");
    await tab(0);
  } finally {
    release();
  }
  await until(() => writes.includes("b") && writes.at(-1) === "a", "latest target write after Bravo");
  await linked("a");
  assert.equal(selection().active_device_id, "a");
});

test("unexpected SSH loss reconnects once, explicit device disconnect only closes its own viewers", async t => {
  const {page, open, linked, sessions, args, connects, frames} = await fixture(t);
  await open(alpha);
  await linked("a");
  await open(bravo);
  await linked("b");
  const old = sessions.get("b").session_id;
  sessions.delete("b");
  await until(() => sessions.has("b") && sessions.get("b").session_id !== old, "automatic reconnect", 14000);
  await linked("b");
  const renewed = sessions.get("b").session_id;
  assert.deepEqual(frames, [alpha,bravo]);
  await page.click("#desktop-hide");
  await page.click("#disconnect");
  await until(() => args("remote_disconnect").some(a => a.session_id === renewed), "manual disconnect");
  await page.click("#desktop-launch");
  await linked("a");
  assert.equal(await page.locator("#desktop-tabs button").count(), 1);
  assert.equal(await page.locator("#desktop-frames iframe").getAttribute("src"), alpha);
  assert.deepEqual(connects(), ["a","b","b"]);
  assert.ok(sessions.has("a"));
  assert.ok(!sessions.has("b"));
});
