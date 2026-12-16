// Optional integration tests. Exercise both transports with isolated tool responses.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { readFile } = require("node:fs/promises");
const path = require("node:path");
const { chromium } = require(require.resolve("playwright", {paths:[path.resolve(__dirname, "../ui")]}));

async function panel(t, local = false) {
  const browser = await chromium.launch({channel:process.env.RDA_BROWSER_CHANNEL || undefined});
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: {width: 1060, height:700} });
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  t.after(() => assert.deepEqual(errors, []));
  page.setDefaultTimeout(6500);
  const profiles = ["alpha","beta"].map(id => ({id, name:id, kind:"ssh", host:"example.invalid"}));
  const calls = [], sessions = new Set(), proxies = new Set(), settings = {};
  const handle = async (name, args) => {
    calls.push({name, args});
    const session = args.session_id;
    switch (name) {
      case "remote_list_devices": return {devices:profiles.map(d => ({...d,status:{connected:sessions.has(d.id), session_id:d.id}}))};
      case "remote_set_target_selection": return {selection:args};
      case "remote_disconnect": sessions.delete(session); return {disconnected:true};
      case "remote_upsert_device": profiles.push(args.device); return {device:args.device};
      case "remote_list_usb_devices": return {devices:[
        {serial:"locked",state:"unauthorized"}, {serial:"selected",state:"device"}], rockchip:["DevNo=1 Maskrom"]};
      case "remote_connect": {
        sessions.add(args.device_id);
        const d = profiles.find(item => item.id === args.device_id);
        return {session_id:d.id, kind:d.kind, device_id:d.id, connected:true, cwd:"/"+d.id,
          native_file_drag:settings.native === true};
      }
      case "remote_open_shell": return {structuredContent:{shell_open:true},_meta:{remote_shell:{panel_token:"ui-"+session}}};
      case "remote_shell_read": return {output:""};
      case "remote_shell_write": return {bytes_written:args.data.length};
      case "remote_list_files": return {path:"/"+session, entries:[
        {name:"folder-"+session,type:"directory",path:"/"+session+"/folder-"+session},
        {name:"large.bin",type:"file",size:3*1024**3,path:"/"+session+"/large.bin"},
        {name:"样例.bin",type:"file",size:4,path:"/"+session+"/样例.bin"}]};
      case "remote_download": return {filename:"样例.bin",content_base64:"AP+AQQ==",bytes:4};
      case "remote_drag_out": return settings.rejection
        ? {job_id:"native-"+session, status:"cancelled",reason:settings.rejection}
        : {job_id:"native-"+session, status:"choosing",phase:"dragging"};
      case "remote_save_desktop": return {job_id:"desktop-"+session,status:"completed",files_transferred:1};
      case "remote_transfer_start":
        settings.cancelled = false;
        settings.hold = args.direction === "upload";
        return {job_id:"job-"+session, status:"running",bytes_transferred:2*1024**3,files_transferred:18};
      case "remote_transfer_cancel": settings.cancelled = true; return {status:"running"};
      case "remote_transfer_status": return {status:settings.cancelled?"cancelled":settings.hold?"running":"completed",bytes_transferred:3*1024**3,files_transferred:22,skipped_entries:2};
      case "remote_proxy_status": return {active:proxies.has(session),status:proxies.has(session)?"running":"stopped"};
      case "remote_proxy_start":
        if (args.vpn_ip === "invalid") return {isError:true,structuredContent:{error:"本机未绑定此 VPN 地址"}};
        proxies.add(session);
        return {structuredContent:{mode:"ssh",active:true,port:18080,proxy_id:"id-"+session,route:"system"},
          _meta:{remote_proxy:{endpoint:"example",export_command:"export RDA_TEST=1"}}};
      case "remote_proxy_check": return settings.health || {ok:true};
      case "remote_proxy_stop": {
        const result = settings.stop ? await settings.stop() : {stopped:true};
        if (result.stopped) proxies.delete(session);
        return result;
      }
      default: return {};
    }
  };
  if (local) {
    await page.route("http://127.0.0.1:12345/**", async route => {
      const request = route.request();
      if (request.method() === "GET") return route.fulfill({path:path.resolve(__dirname,"../ui/index.html"),contentType:"text/html"});
      assert.equal(request.headers()["x-rda-token"], "fixture");
      const {name,arguments:args} = request.postDataJSON();
      const reply = await handle(name,args);
      return route.fulfill({json:{result:reply.structuredContent ? reply : {structuredContent:reply}}});
    });
    await page.goto("http://127.0.0.1:12345/?standalone=1&token=fixture");
  } else {
    await page.exposeFunction("mockTool",handle);
    await page.addInitScript(() => { window.openai = {callTool:window.mockTool}; });
    await page.goto(require("node:url").pathToFileURL(path.resolve(__dirname,"../ui/index.html")).href);
  }
  const device = name => page.locator(".device .name",{hasText:name});
  async function connect(name) {
    await device(name).click();
    await page.locator("#connect").click();
    await page.locator(".entry.dir",{hasText:"folder-"+name}).waitFor();
  }
  const argsFor = name => calls.filter(call => call.name === name).map(call => call.args);
  return {page, device, settings, connect, argsFor};
}

test("Standalone SSH proxy handles success, missing curl, rollback and retry without LAN input", async t => {
  const {page,settings,connect,argsFor} = await panel(t,true);
  await connect("alpha");
  const start = page.locator("#proxy-start"), stop = page.locator("#proxy-stop");
  await page.locator("#terminal-ime").press("ArrowUp");
  await start.click();
  await page.locator("#error-dialog").waitFor();
  assert.equal(argsFor("remote_proxy_start").length,0);
  await page.keyboard.press("Escape");
  await page.locator("#terminal-ime").press("Control+c");
  await page.waitForFunction(() => !document.querySelector("#error-dialog").open);
  await start.click();
  await page.getByText("Google 检查通过",{exact:false}).waitFor();
  assert.deepEqual(argsFor("remote_proxy_start")[0],{device_id:"alpha",session_id:"alpha",mode:"ssh"});
  assert.equal(argsFor("remote_shell_write").at(-1).data,"export RDA_TEST=1\r");
  await stop.click();
  await page.locator("#vpn-ip").fill("invalid");
  await start.click();
  await page.locator("#error-dialog").waitFor();
  assert.match(await page.locator("#error-text").innerText(),/未绑定/);
  assert.equal(await stop.isDisabled(),true);
  await page.keyboard.press("Escape");
  await page.locator("#vpn-ip").fill("192.0.2.1");
  settings.health = {ok:false,status:"failed",error:"VPN 连接失败"};
  await start.click();
  await page.locator("#error-dialog").waitFor();
  assert.equal(argsFor("remote_proxy_stop").length,2);
  assert.equal(argsFor("remote_proxy_start").at(-1).vpn_ip,"192.0.2.1");
  await page.keyboard.press("Escape");
  settings.health = {ok:false,status:"unsupported",error:"缺少 curl"};
  await start.click();
  await page.locator("#proxy-warning",{hasText:"curl"}).waitFor();
  assert.equal(await stop.isDisabled(),false);
});

test("A late rollback cannot overwrite another tab's proxy status", async t => {
  const {page,settings,connect,device,argsFor} = await panel(t);
  await connect("beta");
  await connect("alpha");
  settings.health = {ok:false,status:"failed",error:"offline"};
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const stopping = new Promise(resolve => { settings.stop = () => { resolve(); return pending; }; });
  const start = page.locator("#proxy-start");
  await start.click();
  await Promise.race([stopping, new Promise((_, reject) => setTimeout(() => reject(new Error("missing rollback")),5000).unref())]);
  await device("beta").click();
  settings.health = {ok:true};
  await start.click();
  await page.getByText("Google 检查通过",{exact:false}).waitFor();
  release({stopped:true});
  await device("alpha").click();
  await page.locator("#proxy-start:enabled").waitFor();
  await device("beta").click();
  assert.equal(await page.locator("#error-dialog").isVisible(),false);
  assert.equal(await page.locator("#proxy-stop").isEnabled(),true);
  assert.deepEqual(argsFor("remote_proxy_stop").map(args => args.session_id),["alpha"]);
});

for (const local of [true, false]) {
  test(`${local ? "Standalone" : "Embedded bridge"}: drag a small file in the narrow file view and verify the saved bytes`, async t => {
    const { page, connect, argsFor } = await panel(t, local);
    await connect("alpha");
    await page.setViewportSize({width:390,height:720});
    await page.locator('#view-tabs [data-view="files"]').click();
    const file = page.locator("#tree .entry .name", {hasText:"样例.bin"});
    const [download] = await Promise.all([
      page.waitForEvent("download"),
      file.dragTo(page.locator("#download-drop")),
    ]);
    assert.equal(download.suggestedFilename(), "样例.bin");
    assert.deepEqual(await readFile(await download.path()), Buffer.from([0, 255, 128, 65]));
    assert.deepEqual(argsFor("remote_download"), [
      {session_id:"alpha",remote_path:"/alpha/样例.bin",as_base64:true},
    ]);
    assert.equal(argsFor("remote_transfer_start").length, 0);
    assert.equal(argsFor("remote_upload").length, 0);
  });
}

test("Windows desktop drag cancels the browser drag and starts one copy on the right SSH session", async t => {
  const {page,connect,device,argsFor,settings} = await panel(t,true);
  settings.native = true;
  await connect("beta");
  await connect("alpha");
  await page.setViewportSize({width:390,height:720});
  await page.locator('#view-tabs [data-view="files"]').click();
  assert.equal(await page.locator("#download-drop").isVisible(),false);
  await page.evaluate(() => {
    document.addEventListener("dragstart", e => {
      e.preventDefault();
      e.stopImmediatePropagation();
    }, true);
  });
  for (const name of ["folder-alpha", "样例.bin"]) {
    const entry = page.locator("#tree .entry .name",{hasText:name});
    const point = await entry.boundingBox();
    await page.mouse.move(point.x+8,point.y+6);
    await page.mouse.down();
    await page.mouse.move(point.x+9,point.y+6);
    assert.equal(argsFor("remote_drag_out").length, name === "folder-alpha" ? 0 : 1);
    await page.mouse.move(point.x+60,point.y+6,{steps:5});
    await page.locator("#tree .entry.outgoing").waitFor();
    await page.locator("#transfer-description",{hasText:"松开"}).waitFor();
    await page.mouse.up();
    await page.locator("#transfer-description",{hasText:"已交给 Windows"}).waitFor();
  }
  assert.deepEqual(argsFor("remote_drag_out"),["folder-alpha","样例.bin"].map((name,i)=>({
    session_id:"alpha",panel_token:"ui-alpha",remote_path:"/alpha/"+name,kind:i?"file":"directory"
  })));
  assert.equal(argsFor("remote_transfer_start").length,0);
  assert.equal(argsFor("remote_change_directory").length,0);
  assert.equal(argsFor("remote_download").length,0);
  assert.equal(argsFor("remote_drop_upload").length,0);
  await page.setViewportSize({width:1060,height:700});
  await device("beta").click();
  await page.locator(".entry.dir .entry-download").click();
  await page.locator("#transfer-description",{hasText:"已完成"}).waitFor();
  assert.equal(argsFor("remote_transfer_start")[0].remote_path,"/beta/folder-beta");
});

test("A rejected drop shows a manual desktop retry for the original file only", async t => {
  const {page,connect,device,argsFor,settings} = await panel(t,true);
  settings.native = true;
  settings.rejection = "rejected";
  await connect("beta");
  await connect("alpha");
  const file = page.locator("#tree .entry .name",{hasText:"样例.bin"});
  const point = await file.boundingBox();
  await page.mouse.move(point.x+10,point.y+5);
  await page.mouse.down();
  await page.mouse.move(point.x+45,point.y+10);
  await page.mouse.up();
  await page.locator("#save-desktop").waitFor();
  assert.match(await page.locator("#transfer-description").innerText(), /Windows 未接收.*样例.bin/);
  assert.equal(argsFor("remote_save_desktop").length,0);
  await device("beta").click();
  assert.equal(await page.locator("#save-desktop").isVisible(),false);
  await device("alpha").click();
  await page.locator("#save-desktop").click();
  await page.locator("#transfer-description",{hasText:"已保存到桌面"}).waitFor();
  assert.deepEqual(argsFor("remote_save_desktop"),[
    {session_id:"alpha",panel_token:"ui-alpha",remote_path:"/alpha/样例.bin",kind:"file"}
  ]);
  assert.equal(await page.locator("#save-desktop").isVisible(),false);
});

test("Folder transfers use the right session across tabs and do not send bulk data through the web UI", async t => {
  const {page,connect,device,argsFor} = await panel(t,true);
  await connect("alpha");
  await page.locator("#upload-directory").click();
  await page.locator("#transfer-cancel").click();
  await page.locator("#transfer-description",{hasText:"已取消"}).waitFor();
  assert.equal(argsFor("remote_transfer_cancel")[0].job_id,"job-alpha");
  await connect("beta");
  await device("alpha").click();
  await page.locator(".entry.dir",{hasText:"folder-alpha"}).locator("button").click();
  await page.locator("#transfer-description",{hasText:"跳过 2"}).waitFor();
  const [upload,download] = argsFor("remote_transfer_start");
  assert.deepEqual(upload,{session_id:"alpha",direction:"upload",remote_path:"/alpha",panel_token:"ui-alpha",kind:"directory"});
  assert.equal(download.remote_path,"/alpha/folder-alpha");
  assert.equal(download.direction,"download");
  assert.equal(download.panel_token,"ui-alpha");
  assert.equal(argsFor("remote_download").length,0);
  assert.equal(argsFor("remote_upload").length,0);
});

test("ADB selection excludes SSH credentials and keeps USB separate from flashing", async t => {
  const {page,argsFor} = await panel(t);
  await page.locator("#add").click();
  await page.locator('[name="name"]').fill("board");
  await page.locator('[name="password"]').fill("fixture");
  await page.locator('[name="remember_password"]').check();
  await page.locator('[name="kind"]').selectOption("adb");
  await page.locator("#usb-refresh").click();
  await page.locator("#usb-status",{hasText:"Maskrom"}).waitFor();
  assert.equal(await page.locator('#usb-devices option[value="locked"]').evaluate(option => option.disabled),true);
  await page.locator("#usb-devices").selectOption("selected");
  await page.locator("#device-form button[type=submit]").click();
  await page.locator("#session-status",{hasText:"USB ADB"}).waitFor();
  assert.equal(argsFor("remote_store_credential").length,0);
  assert.equal(argsFor("remote_upsert_device")[0].device.adb_serial,"selected");
  assert.equal(argsFor("remote_connect")[0].password,undefined);
  assert.equal(await page.locator("#explorer").isVisible(),false);
  assert.equal(await page.locator("#proxy-start").isDisabled(),true);
});

test("Responsive panel preserves PTY focus, targets and files across drawer and focus mode", async t => {
  const {page,connect,argsFor} = await panel(t,true);
  await connect("alpha");
  const terminal = page.locator("#terminal");
  for (const [width,height] of [[1440,860],[991,560],[990,480],[761,440],[760,490],[390,640],[320,330]]) {
    await page.setViewportSize({width,height});
    await page.waitForFunction(w => innerWidth === w, width);
    const rect = await terminal.boundingBox();
    assert.ok(rect && rect.width >= Math.min(width-2,380) && rect.height >= height-190, JSON.stringify({width,height,rect}));
    for (const selector of ["header","#toolbar","footer","#app"]) {
      assert.ok(await page.locator(selector).evaluate(el => el.scrollWidth <= el.clientWidth + 1), width + " " + selector);
    }
    assert.equal(await page.locator("#explorer").isVisible(), width > 990);
    assert.equal(await page.locator("#sidebar").isVisible(), width > 760);
  }
  await page.locator("#toggle-devices").click();
  await page.locator("#device-search").fill("beta");
  assert.equal(await page.locator(".device:visible").count(),1);
  await page.locator("#select-all").check();
  assert.equal(await page.locator(".device input:checked").count(),1);
  assert.match(await page.locator("#agent-scope").innerText(), /已勾选 1 台.*在线 0 台/);
  await page.locator("#device-search").fill("alpha");
  assert.match(await page.locator("#agent-scope").innerText(), /隐藏 1 台/);
  assert.equal(await page.locator("#select-all").isChecked(),false);
  await page.locator("#device-search").fill("");
  await page.keyboard.press("Escape");
  assert.equal(await page.locator("#sidebar").isVisible(),false);
  await page.locator('button[data-view="files"]').click();
  await page.locator(".entry.dir").waitFor();
  assert.equal(await terminal.isVisible(),false);
  await page.locator("#focus-mode").click();
  assert.equal(await terminal.isVisible(),true);
  await page.locator('button[data-view="files"]').click();
  assert.equal(await page.locator("#explorer").isVisible(),true);
  await page.locator('button[data-view="terminal"]').click();
  await page.keyboard.type("pwd");
  await page.keyboard.press("Enter");
  await page.locator("#network-link").click();
  await page.locator("#vpn-ip").waitFor();
  assert.equal(await page.locator("#vpn-ip").evaluate(e=>document.activeElement===e),true);
  await page.locator("#dismiss").click();
  await page.locator("#theme").click();
  assert.equal(await page.locator("html").getAttribute("data-theme"),"light");
  assert.equal(argsFor("remote_shell_write").map(a=>a.data).join(""),"pwd\r");
  assert.equal(argsFor("remote_shell_write").every(a=>a.session_id==="alpha"),true);
  await page.locator(".tab-close").click();
  await page.locator("#welcome-title").waitFor();
  await page.waitForTimeout(250);
  assert.deepEqual(argsFor("remote_set_target_selection").at(-1),{active_device_id:"",device_ids:["beta"]});
  assert.equal(argsFor("remote_connect").length,1);
  await page.locator('[data-kind="serial"]').click();
  assert.equal(await page.locator('[name="kind"]').inputValue(),"serial");
  await page.keyboard.press("Escape");
  await page.locator('[data-kind="adb"]').click();
  assert.equal(await page.locator("#adb-fields").isVisible(),true);
});

test("Tabs created from the plus action route keyboard input and focus to the chosen live profile", async t => {
  const {page,connect,argsFor} = await panel(t);
  await connect("alpha");
  await page.locator("#new-terminal").click();
  await page.locator(".entry.dir",{hasText:"folder-beta"}).waitFor();
  assert.equal(await page.locator(".session-tab").count(),2);
  await page.locator("#focus-mode").click();
  assert.equal(await page.locator("#sidebar").isVisible(),false);
  assert.equal(await page.locator("#explorer").isVisible(),false);
  await page.locator(".session-tab").first().click();
  await page.keyboard.press("Enter");
  await page.locator(".session-tab").last().click();
  await page.keyboard.press("Enter");
  await page.locator("#focus-mode").click();
  assert.equal(await page.locator("#explorer").isVisible(),true);
  assert.deepEqual(argsFor("remote_shell_write").map(x=>x.session_id),["alpha","beta"]);
  await page.locator(".tab-close").last().click();
  await page.locator(".entry.dir",{hasText:"folder-alpha"}).waitFor();
  assert.equal(await page.locator(".session-tab").count(),1);
});

test("Embedded MCP bridge initializes, attaches a live tab and dispatches keyboard input through its own token", async t => {
  const browser = await chromium.launch({channel:process.env.RDA_BROWSER_CHANNEL || undefined});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:520,height:640}});
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(6500);
  const panelHtml = require("node:fs").readFileSync(path.resolve(__dirname, "../ui/index.html"),"utf8");
  await page.evaluate(src => {
    const frame = document.createElement("iframe");
    frame.width = 480;
    frame.height = 600;
    window.messages = [];
    addEventListener("message", event => {
      if (event.source !== frame.contentWindow) return;
      const {method,id,params} = event.data;
      window.messages.push({method,params});
      if (id === undefined) return;
      const profile = {id:"alpha",name:"ARM",host:"example.invalid",kind:"ssh",status:{connected:true,session_id:"s1"}};
      const results = {
        remote_list_devices: {devices:[profile],active_device_id:"alpha",selected_device_ids:[]},
        remote_open_shell: {shell_open:true},
        remote_shell_read: {output:""},
        remote_shell_write: {bytes_written:1},
        remote_list_files: {path:"/home",entries:[]},
      };
      const result = {structuredContent:results[params.name] || {}};
      if (params.name === "remote_open_shell") result._meta = {remote_shell:{panel_token:"panel-alpha"}};
      frame.contentWindow.postMessage({jsonrpc:"2.0",id,result},"*");
    });
    frame.srcdoc = src;
    document.body.append(frame);
  },panelHtml);
  const frame = page.frameLocator("iframe");
  await frame.locator("#terminal").waitFor();
  await page.waitForFunction(() => window.messages.some(item => item.params.name==="remote_list_files"));
  await frame.locator("#terminal-ime").press("x");
  await page.waitForFunction(() => window.messages.some(item => item.params.name==="remote_shell_write"));
  const messages = await page.evaluate(() => window.messages);
  assert.equal(messages[0].method,"ui/initialize");
  assert.equal(messages[1].method,"ui/notifications/initialized");
  const write = messages.find(item => item.params.name==="remote_shell_write");
  assert.deepEqual(write.params.arguments,{session_id:"s1",data:"x",panel_token:"panel-alpha",interactive:true});
  assert.deepEqual(errors,[]);
});
