// Browser tests with isolated SSH, serial and USB/ADB tool responses.
const { test, before, after } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { chromium } = require(require.resolve("playwright", {paths:[path.resolve(__dirname, "../ui")]}));

let browser;
before(async () => { browser = await chromium.launch({channel:process.env.RDA_BROWSER_CHANNEL || undefined}); });
after(async () => { await browser?.close(); });

const profiles = [
  {id:"board", name:"board", kind:"ssh", host:"board.invalid"},
  {id:"uart", name:"uart", kind:"serial", serial_port:"COM99"},
  {id:"usb", name:"usb", kind:"adb", adb_serial:"test-usb"},
];
const ready = {
  state:"ready", system:"Linux", arch:"aarch64", host:"board.invalid",
  summary:"虚拟桌面依赖齐全", details:["尚未验证服务端登录"], install:null,
  checks:[{label:"Xpra",status:"ok",detail:"6.4"}], instructions:[],
};
const missing = {
  ...ready, state:"missing", summary:"缺少 Xvfb", details:["请安装虚拟显示服务"],
  checks:[{label:"虚拟显示",status:"missing",detail:"未找到 Xvfb"}],
  install:{id:"fixture-plan", command:"apt-get install xvfb", adminRequired:true},
};
const unsupported = {
  ...ready, state:"unsupported", system:"Android", host:"",
  summary:"Android 无法创建独立桌面", details:["此 OTG 连接只提供 Android Shell"],
  checks:[{label:"系统",status:"missing",detail:"Android"}],
};
const failure = error => ({isError:true, structuredContent:{error}});
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return {promise, resolve};
}

async function panel(t, standalone = false) {
  const page = await browser.newPage({viewport:{width:1060, height:700}});
  const errors = [], calls = [], sessions = new Map(), overrides = {};
  page.on("pageerror", err => errors.push(err.message));
  t.after(async () => { await page.close(); assert.deepEqual(errors, []); });
  page.setDefaultTimeout(6500);
  let serial = 0;
  const handle = async (name, args = {}) => {
    calls.push({name, args});
    if (overrides[name]) return overrides[name](args);
    switch (name) {
      case "remote_list_devices": return {devices:profiles.map(d => ({...d,status:sessions.get(d.id) || {connected:false}}))};
      case "remote_connect": {
        const {id, kind} = profiles.find(d => d.id === args.device_id);
        const session = {device_id:id,kind,session_id:"s"+(++serial),connected:true,cwd:"/home"};
        sessions.set(id,session);
        return session;
      }
      case "remote_open_shell": return {structuredContent:{shell_open:true}, _meta:{remote_shell:{panel_token:"panel-"+args.session_id}}};
      case "remote_disconnect":
        for (const [id, session] of sessions) if (session.session_id === args.session_id) sessions.delete(id);
        return {disconnected:true};
      case "remote_shell_read": return {output:""};
      case "remote_shell_write": return {bytes_written:args.data.length};
      case "remote_list_files": return {path:"/home", entries:[]};
      case "remote_proxy_status": return {active:false,status:"stopped"};
      case "remote_elevate": return {admin_active:true};
      case "remote_xpra_check": return args.device_id === "usb" ? unsupported : missing;
      case "remote_xpra_install": return ready;
      default: return {};
    }
  };
  const html = path.resolve(__dirname, "../ui/index.html");
  if (standalone) {
    await page.route("http://127.0.0.1:12345/**", async route => {
      const req = route.request();
      if (req.method() === "GET") return route.fulfill({path:html, contentType:"text/html"});
      assert.equal(req.headers()["x-rda-token"], "fixture");
      const {name,arguments:args} = req.postDataJSON();
      const response = await handle(name,args);
      await route.fulfill({json:{result:response.structuredContent ? response : {structuredContent:response}}});
    });
    await page.goto("http://127.0.0.1:12345/?standalone=1&token=fixture");
  } else {
    await page.exposeFunction("mockTool", handle);
    await page.addInitScript(() => {
      window.receivedChecks = [];
      window.openai = { async callTool(name,args) {
        const result = await window.mockTool(name,args);
        if (name === "remote_xpra_check") window.receivedChecks.push(args.session_id);
        return result;
      }};
    });
    await page.goto(pathToFileURL(html).href);
  }
  const select = id => page.locator(".device .name",{hasText:id}).click();
  const connect = async id => { await select(id); await page.locator("#connect").click(); };
  const argsFor = name => calls.filter(c => c.name === name).map(c => c.args);
  const waitState = state => page.locator('#xpra-check[data-state="'+state+'"]').waitFor();
  return {page, select, connect, argsFor, overrides, waitState};
}

test("folder pairs, hardware hierarchy and private variable completion", async t=>{
  const {page,connect,overrides}=await panel(t);
  const saved=[];
  overrides.remote_workbench=()=>({system:"Linux",lines:["USB fixture","/sys/class/net/eth0"]});
  overrides.remote_workspace_settings=a=>{
    assert.ok(a.panel_token);
    if(a.action==="variables") return {variables:{HOME:"/secret-home"},profile:".bashrc"};
    if(a.action==="complete") return {options:["/usr/local/"]};
    if(a.action==="set" || a.action==="save" || a.action==="remove") saved.push(a);
    return {items:["save","enable","disable"].includes(a.action)?[{local:a.local,remote:a.remote,id:"one",auto:a.action==="enable"}]:[]};
  };
  await connect("board");
  await page.locator("#toolbar").waitFor();
  await page.setViewportSize({width:390,height:730});
  const view=v=>page.click('[data-view="'+v+'"]');
  await view("files");
  await page.getByText("＋ 绑定",{exact:true}).click();
  await page.fill('#shares input[placeholder="本机目录"]',"C:/sample");
  await page.fill('#shares input[placeholder="远程目录"]',"/work");
  await page.getByText("保存绑定",{exact:true}).click();
  await page.locator("#shares .share-card").waitFor();
  await page.click("#shares input[type=checkbox]");
  await page.click("#confirm-ok");
  await page.waitForFunction(()=>document.querySelector("#shares input[type=checkbox]")?.checked && !document.querySelector("#shares input[type=checkbox]").disabled);
  assert.equal(await page.locator("#shares button",{hasText:"推送"}).count(),0);
  await page.click("#shares input[type=checkbox]");
  await page.locator("#shares button",{hasText:"推送"}).waitFor();
  await page.locator("#shares button",{hasText:"编辑"}).click();
  await page.fill('#shares input[placeholder="远程目录"]',"/work2");
  await page.getByText("保存绑定",{exact:true}).click();
  await page.getByText("解绑",{exact:true}).click();
  await page.click("#confirm-ok");
  await page.locator("#shares .share-card").waitFor({state:"detached"});
  await view("hardware");
  await page.fill("#bench input","fixture");
  await page.locator("#bench details details .item").waitFor();
  await view("variables");
  await page.locator("#bench .item").waitFor();
  assert.ok((await page.textContent("#bench")).includes("/secret-home"));
  assert.equal(await page.locator("#bench button",{hasText:"隐藏"}).count(),0);
  await page.getByText("＋ 新增变量",{exact:true}).click();
  await page.fill('#bench input[placeholder="变量名"]',"SDK_HOME");
  await page.fill('#bench input[placeholder="变量值或远端路径"]',"/usr/l");
  await page.locator("#bench .suggestions button").waitFor();
  await page.keyboard.press("Tab");
  await page.getByText("保存变量",{exact:true}).click();
  await page.click("#confirm-ok");
  await page.locator("#bench .note",{hasText:"已保存 SDK_HOME"}).waitFor();
  assert.deepEqual(saved.map(a=>a.action),["save","save","remove","set"]);
  assert.equal(saved[3].value,"/usr/local/");
});

test("SSH workbench isolates commands, cancels installs and stops on build failure", async t => {
  const {page,connect,overrides,argsFor}=await panel(t);
  overrides.remote_workbench=({page})=>({system:"Linux",page,values:{cpu:23,ram:42},tools:{gcc:"/bin/gcc","apt-get":"/bin/apt-get"},lines:["USB fixture"]});
  overrides.remote_exec=()=>({exit_code:2,stderr:"build fixture error"});
  await connect("board");
  await page.locator("#toolbar").waitFor();
  await page.setViewportSize({width:390,height:730});
  const view=v=>page.click('[data-view="'+v+'"]');
  await view("monitor");
  await page.locator("#bench .bench-graph i").waitFor();
  assert.match(await page.textContent("#bench-summary"),/23%/);
  await view("hardware");
  await page.locator("#bench .item",{hasText:"USB fixture"}).waitFor();
  await view("environment");
  await page.click("#bench .primary");
  await page.keyboard.press("Escape");
  assert.equal(argsFor("remote_exec").length,0);
  await view("deploy");
  await page.locator("#bench input").first().fill("/home/example");
  await page.click("#bench .primary");
  await page.click("#confirm-ok");
  await page.locator("#bench pre",{hasText:"build fixture error"}).waitFor();
  assert.equal(argsFor("remote_exec").length,1);
  assert.equal(argsFor("remote_exec")[0].session_id,"s1");
  await view("terminal");
  assert.equal(await page.isVisible("#bench"),false);
});

test("Xpra is hidden until both the connection and interactive shell have succeeded", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t);
  const button = page.locator("#xpra-check");
  overrides.remote_connect = () => failure("连接被拒绝");
  await connect("board");
  await page.locator("#connection-error",{hasText:"连接被拒绝"}).waitFor();
  assert.equal(await button.isVisible(), false);
  delete overrides.remote_connect;
  const shell = deferred();
  overrides.remote_open_shell = () => shell.promise;
  await page.locator("#connect").click();
  await page.locator("#toolbar").waitFor();
  assert.equal(await button.isVisible(), false);
  shell.resolve(failure("终端不可用"));
  await page.locator("#error-dialog").waitFor();
  assert.deepEqual(argsFor("remote_xpra_check"), []);
  await page.keyboard.press("Escape");
  delete overrides.remote_open_shell;
  await page.locator("#connect").click();
  await waitState("missing");
  const [probe] = argsFor("remote_xpra_check");
  assert.equal(probe.device_id, "board");
  assert.equal(probe.session_id, "s2");
  assert.equal(probe.panel_token, "panel-s2");
  await page.locator("#disconnect").click();
  await button.waitFor({state:"hidden"});
  assert.equal(argsFor("remote_xpra_check").length, 1);
});

test("A late SSH response cannot change USB status or a replacement SSH session", async t => {
  const {page, select, connect, argsFor, overrides, waitState} = await panel(t);
  const first = deferred(), retry = deferred();
  overrides.remote_xpra_check = ({device_id,session_id}) => {
    if (device_id === "usb") return unsupported;
    if (session_id !== "s1") return ready;
    return argsFor("remote_xpra_check").length === 1 ? first.promise : retry.promise;
  };
  await connect("board");
  await waitState("checking");
  await connect("usb");
  await waitState("unsupported");
  first.resolve(missing);
  await page.waitForFunction(() => window.receivedChecks.includes("s1"));
  await page.locator("#xpra-check").click();
  assert.equal(await page.locator("#xpra-summary").innerText(), unsupported.summary);
  assert.equal(await page.locator("#xpra-install").isVisible(), false);
  assert.equal(await page.locator("#xpra-open-viewer").isVisible(), false);
  await page.locator("#xpra-check-close").click();
  await select("board");
  await waitState("missing");
  assert.deepEqual(argsFor("remote_xpra_check").map(a => a.session_id), ["s1","s2"]);
  await page.locator("#xpra-check").click();
  await page.locator("#xpra-recheck").click();
  await page.locator("#xpra-check-close").click();
  await page.locator("#disconnect").click();
  await page.locator("#connect").click();
  await waitState("ready");
  retry.resolve(unsupported);
  await page.waitForFunction(() => window.receivedChecks.length === 4);
  await page.locator("#xpra-check").click();
  assert.equal(await page.locator("#xpra-summary").innerText(), ready.summary);
  assert.equal(await page.locator("#xpra-open-viewer").isVisible(), true);
  assert.deepEqual(argsFor("remote_xpra_check").map(a => a.panel_token), ["panel-s1","panel-s2","panel-s1","panel-s3"]);
});

test("A serial port never sends an automatic command and requires explicit Linux shell confirmation each time", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t,true);
  overrides.remote_xpra_check = () => ({...missing, install:null});
  await connect("uart");
  await waitState("idle");
  await page.locator("#xpra-check").click();
  await page.locator("#xpra-recheck").click();
  await page.locator("#confirm-text",{hasText:"Linux"}).waitFor();
  await page.keyboard.press("Escape");
  await page.locator("#confirm-dialog").waitFor({state:"hidden"});
  assert.deepEqual(argsFor("remote_xpra_check"), []);
  assert.deepEqual(argsFor("remote_shell_write"), []);
  await page.locator("#xpra-recheck").click();
  await page.locator("#confirm-ok").click();
  await waitState("missing");
  assert.equal(await page.locator("#xpra-install").isVisible(), false);
  await page.locator("#xpra-recheck").click();
  await page.locator('#confirm-dialog [value="cancel"]').click();
  // History recall may have inserted a command without the panel knowing its contents.
  await page.locator("#xpra-check-close").click();
  await page.locator("#terminal-ime").press("ArrowUp");
  await page.locator("#xpra-check").click();
  await page.locator("#xpra-recheck").click();
  await page.locator("#confirm-ok").click();
  await waitState("unknown");
  assert.match(await page.locator("#xpra-summary").innerText(),/输入|命令提示符/);
  assert.deepEqual(argsFor("remote_shell_write").map(a => a.data), ["\x1b[A"]);
  assert.deepEqual(argsFor("remote_xpra_check"), [
    {session_id:"s1",device_id:"uart",panel_token:"panel-s1",confirm_serial:true},
  ]);
  assert.deepEqual(argsFor("remote_xpra_install"), []);
});

test("Narrow panel previews the install plan and asks for session privilege only after confirmation", async t => {
  const {page, connect, argsFor, waitState} = await panel(t,true);
  await connect("board");
  await waitState("missing");
  await page.setViewportSize({width:320, height:480});
  await page.locator("#xpra-check").click();
  await page.locator("#xpra-summary",{hasText:missing.summary}).waitFor();
  for (const selector of ["#toolbar","#xpra-check-dialog"]) {
    assert.ok(await page.locator(selector).evaluate(el => el.scrollWidth <= el.clientWidth+1), selector);
  }
  const install = page.locator("#xpra-install");
  await install.click();
  await page.locator("#confirm-text",{hasText:missing.install.command}).waitFor();
  await page.keyboard.press("Escape");
  await install.click();
  await page.locator("#confirm-ok").click();
  await page.locator("#secret-cancel").click();
  await page.locator("#xpra-feedback").waitFor();
  assert.deepEqual(argsFor("remote_elevate"), []);
  assert.deepEqual(argsFor("remote_xpra_install"), []);
  await install.click();
  await page.locator("#confirm-ok").click();
  await page.locator("#secret-input").fill("fixture-secret");
  await page.locator("#secret-form [type=submit]").click();
  await waitState("ready");
  assert.equal(argsFor("remote_elevate").length, 1);
  assert.equal(argsFor("remote_elevate")[0].session_id, "s1");
  assert.deepEqual(argsFor("remote_xpra_install"), [
    {session_id:"s1",device_id:"board",panel_token:"panel-s1",plan_id:missing.install.id,confirmed:true},
  ]);
  assert.equal(await install.isVisible(), false);
  await page.locator("#xpra-open-viewer").click();
  await page.locator("#desktop-address").waitFor();
  assert.equal(await page.locator("#desktop-url").inputValue(), "https://board.invalid:14500/");
  assert.equal(await page.locator("#desktop-frames iframe").count(), 0);
});

test("An installation failure displays the reason and allows a fresh device check", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t);
  overrides.remote_xpra_check = () => ({...missing,install:{...missing.install,adminRequired:false}});
  overrides.remote_xpra_install = () => failure("安装失败 <b>软件源不可用</b>");
  await connect("board");
  await waitState("missing");
  await page.locator("#xpra-check").click();
  await page.locator("#xpra-install").click();
  await page.locator("#confirm-ok").click();
  await waitState("unknown");
  assert.match(await page.locator("#xpra-summary").innerText(), /<b>软件源不可用<\/b>/);
  assert.deepEqual(argsFor("remote_elevate"), []);
  await page.locator("#xpra-recheck").click();
  await waitState("missing");
  assert.equal(argsFor("remote_xpra_install").length, 1);
  assert.equal(argsFor("remote_xpra_check").length, 2);
});

const fresh = {
  ...missing, distro:"rocky", release:"8.10", manager:"dnf", arch:"x86_64", install:null,
  deploy:{
    id:"fixture-deploy", command:"/usr/bin/dnf -y install xorg-x11-server-Xvfb", asset:"下载官方 Xpra HTML5",
    blocked:"", adminRequired:true, packages:["xorg-x11-server-Xvfb"],
    service:{ supported:true, configured:false, active:false, enabled:false, adminRequired:true, port:14500 },
  },
};
const live = {
  ...ready, distro:"rocky", release:"8.10", manager:"dnf", arch:"x86_64",
  deploy:{ ...fresh.deploy, id:"live", command:"", asset:"", packages:[],
    service:{...fresh.deploy.service, configured:true, active:true, adminRequired:false} },
};
const done = { id:"fixture-job", status:"succeeded", progress:100, logs:["复检完成"], report:live };

test("Windows RDP provisioning, launch and tunnel disconnect keep SSH", async t => {
  const {page,connect,argsFor,overrides,waitState} = await panel(t,true);
  const native = {protocol:"rdp",local:true,port:3389,ready:false,action:"enable_rdp"};
  const host = {...ready,system:"Windows",native,protocol:"rdp",state:"missing",agent:{supported:true}};
  overrides.remote_xpra_check = () => host;
  overrides.remote_xpra_agent = () => ({job:{...done,agent:true,report:{...host,state:"ready",agent:{supported:false},native:{...native,ready:true,action:""}}}});
  overrides.remote_xpra_native = a => ({opened:a.operation==="connect",tunnel:a.operation==="connect"});
  await connect("board");
  await waitState("missing");
  await page.click("#xpra-check");
  await page.click("#xpra-agent");
  assert.match(await page.innerText("#confirm-text"), /NLA/);
  await page.click("#confirm-ok");
  await page.locator("#xpra-native",{hasText:"打开 RDP"}).waitFor();
  assert.equal(argsFor("remote_xpra_agent")[0].native_action,"enable_rdp");
  assert.ok(await page.isHidden("#xpra-open-viewer"));
  for(const label of ["打开 RDP","断开 RDP 隧道"]) {
    await page.locator("#xpra-native",{hasText:label}).click();
    await page.click("#confirm-ok");
  }
  await page.locator("#xpra-native",{hasText:"打开 RDP"}).waitFor();
  assert.deepEqual(argsFor("remote_xpra_native").map(a=>[a.operation,a.session_id]),[["connect","s1"],["disconnect","s1"]]);
  assert.deepEqual(argsFor("remote_disconnect"),[]);
});

test("macOS Shadow uses the selected SSH device and supports cancellation", async t => {
  const {page,connect,argsFor,overrides,waitState} = await panel(t,true);
  overrides.remote_xpra_check = () => ({...ready,system:"macOS",protocol:"shadow",agent:{supported:false},
    native:{ready:true,local:true,protocol:"shadow",port:0}});
  overrides.remote_xpra_native = () => ({opened:true});
  await connect("board");
  await waitState("ready");
  await page.click("#xpra-check");
  await page.click("#xpra-native");
  await page.click('#confirm-dialog [value="cancel"]');
  assert.deepEqual(argsFor("remote_xpra_native"),[]);
  await page.click("#xpra-native");
  await page.click("#confirm-ok");
  await page.locator("#xpra-feedback",{hasText:"本机客户端"}).waitFor();
  assert.equal(argsFor("remote_xpra_native")[0].device_id,"board");
});

test("stop verifies target, allows cancellation and keeps the SSH workspace", async t => {
  const {page,connect,argsFor,overrides,waitState} = await panel(t,true);
  overrides.remote_xpra_check = () => live;
  overrides.remote_xpra_stop = () => ({stopped:true});
  await connect("board");
  await waitState("ready");
  await page.click("#xpra-check");
  await page.click("#xpra-stop");
  assert.match(await page.innerText("#confirm-text"), /\/run\/rda-xpra/);
  await page.click('#confirm-dialog [value="cancel"]');
  assert.deepEqual(argsFor("remote_xpra_stop"),[]);
  overrides.remote_xpra_check = () => ({...live,listener:"idle",deploy:{...live.deploy,service:{...live.deploy.service,active:false}}});
  await page.click("#xpra-stop");
  await page.click("#confirm-ok");
  await page.locator("#xpra-label",{hasText:"已停止"}).waitFor();
  assert.deepEqual(argsFor("remote_xpra_stop"),[{device_id:"board",session_id:"s1",panel_token:"panel-s1",approved:true}]);
  assert.ok(await page.isHidden("#xpra-stop"));
  assert.deepEqual(argsFor("remote_disconnect"),[]);
});

const agentReady = { ...fresh, uid:"1000", agent:{supported:true}, deploy:{...fresh.deploy,blocked:"软件包索引异常"} };
const agentJob = {id:"agent-job", agent:true, status:"running", progress:20, logs:["Agent 正在分析依赖"]};
const agentDone = { ...done, id:agentJob.id, agent:true, report:{ ...ready, agent:{supported:true, service:live.deploy.service} } };
const agentOptions = {allow_assets:true,allow_repo:true,autostart:false};

test("Agent deployment targets the active SSH session despite a blocked local plan, with explicit consent before sudo", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t,true);
  overrides.remote_xpra_check = () => agentReady;
  overrides.remote_xpra_agent = () => ({job:agentJob});
  overrides.remote_xpra_progress = () => ({job:{...agentDone, report:{ ...live, agent:{supported:true} }}});
  await connect("board");
  await waitState("missing");
  await page.setViewportSize({width:320, height:480});
  await page.click("#xpra-check");
  assert.match(await page.innerText("#xpra-device"),/board · SSH/);
  assert.ok(await page.isHidden("#xpra-deploy"));
  assert.ok(await page.locator("#xpra-check-dialog").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  await page.click("#xpra-agent");
  const text = await page.innerText("#confirm-text");
  for (const part of ["board.invalid","SSH","联网","Codex CLI","脱敏","开机","临时","PowerTools","SHA-256","管理员权限","127.0.0.1"]) {
    assert.ok(text.includes(part), part);
  }
  await page.keyboard.press("Escape");
  assert.deepEqual(argsFor("remote_elevate"),[]);
  assert.deepEqual(argsFor("remote_xpra_agent"),[]);
  await page.click("#xpra-agent");
  await page.click("#confirm-ok");
  await page.click("#secret-cancel");
  await page.locator("#xpra-feedback",{hasText:"管理员权限"}).waitFor();
  assert.deepEqual(argsFor("remote_xpra_agent"),[]);
  await page.click("#xpra-agent");
  await page.click("#confirm-ok");
  await page.fill("#secret-input","fixture-secret");
  await page.click("#secret-form [type=submit]");
  await page.locator("#xpra-progress-text",{hasText:"Agent · 执行中"}).waitFor();
  assert.ok(await page.isDisabled("#xpra-recheck"));
  assert.deepEqual(argsFor("remote_xpra_agent"),[{
    session_id:"s1",device_id:"board",panel_token:"panel-s1",approved:true,options:agentOptions,
  }]);
  await page.click("#xpra-check-close");
  await waitState("ready");
  await page.click("#xpra-check");
  await page.locator("#xpra-tunnel").waitFor();
  assert.ok(await page.isHidden("#xpra-agent"));
  assert.deepEqual(argsFor("remote_xpra_deploy"),[]);
  assert.equal(argsFor("remote_elevate").length,1);
});

test("Agent uses only the connected Linux USB ADB transport and selected permissions, then explains SSH viewing", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t);
  overrides.remote_xpra_check = () => ({...missing,uid:"0",agent:{supported:true}});
  overrides.remote_xpra_agent = () => ({job:agentDone});
  await connect("usb");
  await waitState("missing");
  await page.click("#xpra-check");
  assert.ok(await page.isHidden("#xpra-install"));
  assert.ok(await page.isHidden("#xpra-local"));
  await page.click("#xpra-agent-permissions summary");
  await page.uncheck("#xpra-agent-repo");
  await page.uncheck("#xpra-agent-assets");
  await page.check("#xpra-agent-autostart");
  await page.click("#xpra-agent");
  const summary = await page.innerText("#confirm-text");
  assert.match(summary,/USB ADB · test-usb/);
  assert.match(summary,/启用开机自启/);
  assert.doesNotMatch(summary,/SHA-256|刷新软件包索引|PowerTools/);
  await page.click("#confirm-ok");
  await page.locator("#xpra-progress-text",{hasText:"Agent · 执行完成"}).waitFor();
  await page.locator("#xpra-service",{hasText:"SSH"}).waitFor();
  assert.ok(await page.isHidden("#xpra-agent"));
  assert.ok(await page.isHidden("#xpra-tunnel"));
  assert.deepEqual(argsFor("remote_xpra_agent"),[{
    session_id:"s1",device_id:"usb",panel_token:"panel-s1",approved:true,
    options:{allow_assets:false,allow_repo:false,autostart:true},
  }]);
  assert.deepEqual(argsFor("remote_elevate"),[]);
  assert.deepEqual(argsFor("remote_connect").map(a=>a.device_id),["usb"]);
  overrides.remote_xpra_check = () => ({ ...unsupported,agent:{supported:false,reason:"不支持 Android Shell"} });
  await page.click("#xpra-recheck");
  await waitState("unsupported");
  assert.match(await page.innerText("#xpra-agent-description"), /Android/);
  assert.ok(await page.isHidden("#xpra-agent"));
});

test("UART Agent waits for explicit idle Linux root confirmation and suspends polling until completion", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t,true);
  const pending = deferred();
  overrides.remote_xpra_agent = () => ({job:agentJob});
  overrides.remote_xpra_progress = () => pending.promise;
  await connect("uart");
  await waitState("idle");
  await page.click("#xpra-check");
  await page.click("#xpra-agent");
  const summary = await page.innerText("#confirm-text");
  assert.match(summary,/UART · COM99/);
  assert.match(summary,/空闲的 Linux root/);
  await page.keyboard.press("Escape");
  assert.deepEqual(argsFor("remote_xpra_agent"),[]);
  assert.deepEqual(argsFor("remote_xpra_check"),[]);
  await page.click("#xpra-agent");
  await page.click("#confirm-ok");
  await page.locator("#xpra-log",{hasText:agentJob.logs[0]}).waitFor();
  assert.ok(await page.isDisabled("#xpra-check-close"));
  await page.keyboard.press("Escape");
  assert.ok(await page.isVisible("#xpra-check-dialog"));
  assert.deepEqual(argsFor("remote_xpra_agent"),[{
    session_id:"s1", device_id:"uart",panel_token:"panel-s1",approved:true,confirm_serial:true,options:agentOptions,
  }]);
  const reads = argsFor("remote_shell_read").length;
  await page.waitForTimeout(280);
  assert.equal(argsFor("remote_shell_read").length,reads);
  assert.deepEqual(argsFor("remote_shell_write"),[]);
  pending.resolve({job:agentDone});
  await waitState("ready");
  await page.click("#xpra-check-close");
  await page.locator("#terminal-ime").press("Enter");
  await page.waitForTimeout(300);
  assert.ok(argsFor("remote_shell_read").length>reads);
  assert.ok(argsFor("remote_shell_write").length>0);
  assert.deepEqual(argsFor("remote_elevate"),[]);
});

test("A refreshed UART panel restores a cached Agent job without issuing a console probe or resubmitting", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t);
  overrides.remote_connect = () => ({device_id:"uart",kind:"serial",session_id:"s9",connected:true,xpra_agent_busy:true});
  overrides.remote_xpra_check = () => ({state:"unknown",summary:"读取进度",deploy:{job:agentJob},agent:{supported:true}});
  overrides.remote_xpra_progress = () => failure("进度读取超时");
  await connect("uart");
  await waitState("deploying");
  await page.click("#xpra-check");
  await page.locator("#xpra-recheck",{hasText:"恢复进度"}).waitFor();
  assert.deepEqual(argsFor("remote_shell_read"),[]);
  overrides.remote_xpra_progress = () => ({job:{ ...agentJob,status:"failed",error:"软件包索引不可用" }});
  await page.click("#xpra-recheck");
  await page.locator("#xpra-job-error",{hasText:"软件包索引不可用"}).waitFor();
  const expected = {session_id:"s9",device_id:"uart",panel_token:"panel-s9"};
  assert.deepEqual(argsFor("remote_xpra_check"),[expected,expected]);
  assert.deepEqual(argsFor("remote_xpra_progress"),[expected,expected].map(args=>({...args,job_id:agentJob.id})));
  assert.deepEqual(argsFor("remote_xpra_agent"),[]);
  assert.deepEqual(argsFor("remote_shell_write"),[]);
  assert.ok(await page.isEnabled("#xpra-recheck"));
  assert.ok(await page.isEnabled("#xpra-check-close"));
});

test("A recalled UART command blocks the Agent before it can touch the console", async t => {
  const {page, connect, argsFor, waitState} = await panel(t,true);
  await connect("uart");
  await waitState("idle");
  await page.locator("#terminal-ime").press("ArrowUp");
  await page.click("#xpra-check");
  await page.click("#xpra-agent");
  await page.click("#confirm-ok");
  await page.locator("#xpra-feedback",{hasText:"未提交的输入"}).waitFor();
  assert.deepEqual(argsFor("remote_xpra_agent"),[]);
  assert.deepEqual(argsFor("remote_xpra_check"),[]);
  assert.ok(await page.isVisible("#xpra-agent"));
  assert.ok(await page.isEnabled("#xpra-check-close"));
});

test("An unavailable CLI explains the reason and keeps the local plan under advanced options", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t);
  const pending = deferred();
  overrides.remote_xpra_check = () => pending.promise;
  await connect("board");
  await waitState("checking");
  await page.click("#xpra-check");
  pending.resolve({ ...fresh, agent:{supported:false,reason:"本机未找到 Codex CLI"} });
  await waitState("missing");
  assert.match(await page.innerText("#xpra-agent-description"),/未找到 Codex CLI/);
  assert.ok(await page.isHidden("#xpra-agent"));
  assert.ok(await page.isHidden("#xpra-deploy"));
  await page.click("#xpra-local summary");
  await page.check("#xpra-option-asset");
  assert.ok(await page.isVisible("#xpra-deploy"));
  assert.ok(await page.isEnabled("#xpra-deploy"));
  assert.deepEqual(argsFor("remote_xpra_agent"),[]);
});

test("Rocky deployment requires HTML5 approval, review and elevation, tracks progress, and opens only its private tunnel", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t,true);
  overrides.remote_xpra_check = () => fresh;
  overrides.remote_xpra_deploy = () => ({job:{id:"fixture-job", status:"running", progress:28, logs:["安装 Xvfb…"]}});
  const finish = deferred();
  overrides.remote_xpra_progress = () => finish.promise;
  const tunnel = "http://127.0.0.1:46783/";
  const secret = "abc123".repeat(8);
  overrides.remote_xpra_tunnel = () => ({ structuredContent:{url:tunnel}, _meta:{remote_desktop:{desktop_password:secret}} });
  const helper = require("node:child_process").execFileSync("python", ["-c","import xpra_tunnel;print(xpra_tunnel._LOGIN.decode())"],
    {cwd:path.resolve(__dirname,"../mcp-server"),encoding:"utf8"});
  await page.route(tunnel+"_rda_login", route => route.fulfill({contentType:"text/html",body:helper}));
  await page.route(tunnel, route => route.fulfill({contentType:"text/html",body:
    `<div id="login-overlay"><input type="password" id="password"><button id="login_connect"
     onclick="if(document.querySelector('#password').value==='${secret}')document.body.textContent='authenticated'">Connect</button></div>`}));
  await connect("board");
  await waitState("missing");
  await page.setViewportSize({width:320,height:480});
  await page.click("#desktop-launch");
  await page.click("#desktop-configure");
  await page.locator("#xpra-device",{hasText:"Rocky Linux 8.10 · x86_64 · DNF"}).waitFor();
  assert.ok(await page.isChecked("#xpra-option-install"));
  assert.ok(await page.isChecked("#xpra-option-configure"));
  assert.ok(await page.isChecked("#xpra-option-start"));
  assert.ok(!await page.isChecked("#xpra-option-autostart"));
  assert.ok(await page.isDisabled("#xpra-deploy"));
  assert.ok(!await page.isVisible("#xpra-install"));
  assert.ok(await page.locator("#xpra-check-dialog").evaluate(d => d.scrollWidth <= d.clientWidth+1));
  await page.uncheck("#xpra-option-install");
  assert.ok(await page.isDisabled("#xpra-option-configure"));
  assert.ok(await page.isDisabled("#xpra-option-start"));
  assert.ok(await page.isDisabled("#xpra-deploy"));
  await page.check("#xpra-option-install");
  await page.check("#xpra-option-autostart");
  await page.check("#xpra-option-asset");
  await page.click("#xpra-deploy");
  const summary = await page.innerText("#confirm-text");
  for (const part of ["board", "dnf", "开机", "rda-xpra.service", "/run/rda-xpra", "127.0.0.1:14500", "HTML5"]) {
    assert.ok(summary.includes(part),part);
  }
  await page.keyboard.press("Escape");
  assert.deepEqual(argsFor("remote_xpra_deploy"), []);
  assert.deepEqual(argsFor("remote_elevate"), []);
  await page.click("#xpra-deploy");
  await page.click("#confirm-ok");
  await page.click("#secret-cancel");
  await page.locator("#xpra-feedback",{hasText:"管理员权限"}).waitFor();
  assert.deepEqual(argsFor("remote_xpra_deploy"), []);
  await page.click("#xpra-deploy");
  await page.click("#confirm-ok");
  await page.fill("#secret-input","admin-test");
  await page.click("#secret-form [type=submit]");
  await page.locator("#xpra-log",{hasText:"安装 Xvfb…"}).waitFor();
  assert.equal(await page.getAttribute("#xpra-progress","value"), "28");
  assert.ok(await page.isDisabled("#xpra-recheck"));
  assert.deepEqual(argsFor("remote_xpra_deploy"), [{
    session_id:"s1",device_id:"board",panel_token:"panel-s1",plan_id:"fixture-deploy",asset_approved:true,approved:true,
    options:{install:true,configure:true,start:true,autostart:true},
  }]);
  await page.click("#xpra-check-close");
  finish.resolve({job:done});
  await page.click("#desktop-configure");
  await page.locator("#xpra-log",{hasText:"复检完成"}).waitFor();
  assert.deepEqual(argsFor("remote_xpra_progress"), [
    {session_id:"s1",device_id:"board",panel_token:"panel-s1",job_id:"fixture-job"},
  ]);
  assert.ok(!await page.isVisible("#xpra-open-viewer"));
  await page.click("#xpra-tunnel");
  await page.locator("#desktop-login-password").waitFor();
  assert.equal(await page.inputValue("#desktop-url"),tunnel);
  assert.equal(await page.inputValue("#desktop-device"),"board");
  assert.ok(!await page.isVisible("#desktop-configure"));
  assert.ok(!await page.evaluate(s => document.body.textContent.includes(s), secret));
  assert.ok(!JSON.stringify(argsFor("remote_xpra_tunnel")).includes(secret));
  await page.click("#desktop-login-password");
  assert.equal(await page.inputValue("#xpra-login-value"),"");
  await page.click("#xpra-login-show");
  assert.equal(await page.inputValue("#xpra-login-value"),secret);
  await page.click("#xpra-login-close");
  await page.waitForFunction(() => !document.querySelector("#xpra-login-value").value);
  await page.click("#desktop-submit");
  await page.locator("#desktop-tab-password").waitFor();
  assert.equal(await page.locator("#desktop-frames iframe").getAttribute("src"),tunnel+"_rda_login");
  const client = page.frameLocator("#desktop-frames iframe").frameLocator("iframe");
  await client.getByText("authenticated").waitFor({timeout:5000});
  assert.ok(await page.isVisible("#desktop-copy-password"));
  assert.ok(!page.frames().some(f=>f.url().includes(secret)));
  await page.click("#desktop-tab-password");
  await page.click("#xpra-login-show");
  assert.equal(await page.inputValue("#xpra-login-value"),secret);
  await page.keyboard.press("Escape");
  await page.click("#desktop-close");
  assert.ok(await page.isHidden("#desktop-tab-password"));
});

test("Software source approval is independent from deployment and never triggers package installation by itself", async t => {
  const {page, connect, argsFor, overrides, waitState} = await panel(t);
  const source = {id:"source-plan",adminRequired:false,description:"检查 EPEL 软件源",command:"dnf makecache"};
  overrides.remote_xpra_check = () => ({ ...fresh, deploy:{ ...fresh.deploy, source, blocked:"缺少 EPEL" } });
  overrides.remote_xpra_deploy = () => ({job:{...done,report:fresh}});
  await connect("board");
  await waitState("missing");
  await page.click("#xpra-check");
  assert.ok(await page.isHidden("#xpra-deploy"));
  await page.click("#xpra-source");
  await page.locator("#confirm-text",{hasText:"dnf makecache"}).waitFor();
  assert.doesNotMatch(await page.innerText("#confirm-text"), /安装软件包|Xvfb|rda-xpra\.service/);
  await page.keyboard.press("Escape");
  assert.deepEqual(argsFor("remote_xpra_deploy"), []);
  await page.click("#xpra-source");
  await page.click("#confirm-ok");
  await page.locator("#xpra-asset").waitFor();
  assert.deepEqual(argsFor("remote_xpra_deploy"), [{
    session_id:"s1",device_id:"board",panel_token:"panel-s1",plan_id:"source-plan",approved:true,options:{source:true},
  }]);
  assert.ok(await page.isHidden("#xpra-source"));
  assert.ok(await page.isDisabled("#xpra-deploy"));
});

test("Install-only deployment works without systemd and failures offer a safe Codex diagnostic", async t => {
  const {page,connect,argsFor,overrides,waitState} = await panel(t);
  const only = {...fresh, deploy:{...fresh.deploy, adminRequired:false, asset:"",
    service:{supported:false, reason:"未找到 systemd", adminRequired:true}}};
  overrides.remote_xpra_check = () => only;
  overrides.remote_xpra_deploy = () => ({job:{id:"fixture-job",status:"failed",progress:36,report:only,
    logs:["日志 <img onerror=alert(42)>"],error:"错误 fixture-password-test"}});
  await connect("board");
  await waitState("missing");
  await page.click("#xpra-check");
  assert.ok(await page.isDisabled("#xpra-option-configure"));
  assert.ok(await page.isDisabled("#xpra-option-start"));
  assert.ok(await page.isDisabled("#xpra-option-autostart"));
  await page.click("#xpra-deploy");
  await page.click("#confirm-ok");
  await page.locator("#xpra-job-error",{hasText:"错误"}).waitFor();
  assert.deepEqual(argsFor("remote_elevate"), []);
  assert.deepEqual(argsFor("remote_xpra_deploy")[0].options,{install:true,configure:false,start:false,autostart:false});
  assert.equal(await page.locator("#xpra-log img").count(),0);
  await page.click("#xpra-help-toggle");
  const prompt = await page.inputValue("#xpra-help-text");
  assert.match(prompt,/dnf.*部署失败/);
  assert.doesNotMatch(prompt,/board|fixture|password|<img|panel-s1/);
  await page.click("#xpra-recheck");
  await page.locator("#xpra-deploy").waitFor();
  assert.equal(argsFor("remote_xpra_deploy").length,1);
  assert.ok(await page.isHidden("#xpra-job"));
});

test("Deployment progress resumes on a recheck without resubmitting; stale job ids are rejected", async t => {
  const {page,connect,argsFor,overrides,waitState} = await panel(t,true);
  const job = {id:"fixture-job",status:"running",progress:53,logs:["部署尚未完成"]};
  overrides.remote_xpra_check = () => ({...fresh,deploy:{...fresh.deploy,job}});
  overrides.remote_xpra_progress = () => ({job:{...done,id:"other-job",logs:["unrelated details"]}});
  await connect("board");
  await waitState("deploying");
  await page.click("#xpra-check");
  await page.locator("#xpra-feedback",{hasText:"部署可能仍在进行"}).waitFor();
  assert.ok(await page.isHidden("#xpra-deploy"));
  assert.doesNotMatch(await page.innerText("#xpra-log"),/unrelated/);
  overrides.remote_xpra_progress = () => ({job:done});
  await page.click("#xpra-recheck");
  await page.locator("#xpra-tunnel").waitFor();
  assert.deepEqual(argsFor("remote_xpra_deploy"),[]);
  assert.deepEqual(argsFor("remote_xpra_progress").map(x=>x.job_id),["fixture-job","fixture-job"]);
});

test("Rechecking a completed job keeps the fresh installation plan; only explicitly approved actions are sent", async t => {
  const {page,connect,argsFor,overrides,waitState} = await panel(t);
  const configured = { ...live, deploy:{ ...live.deploy, service:{...live.deploy.service, active:false},
    job:{id:"old-job",status:"succeeded",logs:["上一次操作已完成"],progress:100} } };
  overrides.remote_xpra_check = () => configured;
  overrides.remote_xpra_deploy = () => ({job:done});
  await connect("board");
  await waitState("ready");
  await page.click("#xpra-check");
  assert.ok(await page.isDisabled("#xpra-option-install"));
  assert.ok(await page.isDisabled("#xpra-option-configure"));
  assert.ok(await page.isChecked("#xpra-option-start"));
  assert.ok(!await page.isChecked("#xpra-option-autostart"));
  await page.click("#xpra-deploy");
  await page.click("#confirm-ok");
  await page.locator("#xpra-tunnel").waitFor();
  assert.deepEqual(argsFor("remote_xpra_progress"),[]);
  assert.deepEqual(argsFor("remote_xpra_deploy")[0].options,{install:false,configure:false,start:true,autostart:false});
  assert.ok(!Object.hasOwn(argsFor("remote_xpra_deploy")[0],"asset_approved"));
  overrides.remote_xpra_tunnel = () => ({ structuredContent:{url:"https://foreign.invalid/"}, _meta:{remote_desktop:{desktop_password:"mock-private"}} });
  await page.click("#xpra-tunnel");
  await page.locator("#xpra-feedback",{hasText:"SSH 隧道连接失败"}).waitFor();
  assert.ok(!await page.isVisible("#desktop-address"));
  assert.ok(!await page.evaluate(() => document.body.textContent.includes("mock-private")));
});

test("A late deployment update cannot overwrite another active workspace", async t => {
  const {page,connect,select,argsFor,overrides,waitState} = await panel(t);
  const pending = deferred();
  overrides.remote_xpra_check = ({ device_id }) => device_id === "usb" ? unsupported : {
    ...fresh, deploy:{ ...fresh.deploy, adminRequired:false, asset:"",service:{ ...fresh.deploy.service, adminRequired:false } },
  };
  overrides.remote_xpra_deploy = () => ({job:{id:"fixture-job",status:"running",progress:20,logs:["下载"]}});
  overrides.remote_xpra_progress = () => pending.promise;
  await connect("board");
  await waitState("missing");
  await page.click("#xpra-check");
  await page.click("#xpra-deploy");
  await page.click("#confirm-ok");
  await page.locator("#xpra-log",{hasText:"下载"}).waitFor();
  await page.click("#xpra-check-close");
  await connect("usb");
  await waitState("unsupported");
  await page.click("#xpra-check");
  pending.resolve({job:done});
  await page.locator("#xpra-summary",{hasText:unsupported.summary}).waitFor();
  assert.ok(await page.isHidden("#xpra-tunnel"));
  assert.ok(await page.isHidden("#xpra-log"));
  await page.click("#xpra-check-close");
  await select("board");
  await waitState("ready");
  await page.click("#xpra-check");
  await page.locator("#xpra-tunnel").waitFor();
  assert.deepEqual(argsFor("remote_xpra_progress").map(x=>x.session_id),["s1"]);
});
