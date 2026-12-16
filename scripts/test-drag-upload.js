// Use Chromium drag events with real temporary paths. Neither the desktop nor a live session is needed.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const path = require("node:path");
const { createInterface } = require("node:readline");
const { chromium } = require(require.resolve("playwright", { paths:[path.resolve(__dirname, "../ui")] }));

async function fixture(t) {
  const browser = await chromium.launch({channel:process.env.RDA_BROWSER_CHANNEL || undefined});
  const child = spawn(process.env.PYTHON || "python", [path.join(__dirname, "drag_upload_fixture.py")],
    {windowsHide:true, stdio:["pipe", "pipe", "inherit"]});
  const exit = once(child, "close");
  const messages = createInterface({input:child.stdout})[Symbol.asyncIterator]();
  const errors = [];
  t.after(async () => {
    await browser.close();
    child.stdin.end();
    assert.equal((await exit)[0], 0, "SFTP peer failed");
    assert.deepEqual(errors, []);
  });
  const { url, paths } = JSON.parse((await messages.next()).value);
  const page = await browser.newPage({viewport:{width:390, height:720}});
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(15000);
  await page.goto(url);
  await page.locator('#view-tabs [data-view="files"]').click();
  const folder = page.locator("#tree .entry.dir");
  await folder.waitFor();
  const calls = [];
  const controls = {};
  await page.route("**/api/tools/call", async route => {
    const {name, arguments:args} = route.request().postDataJSON();
    if (name === "remote_drop_upload" || name === "remote_change_directory" || name === "remote_transfer_cancel") {
      const {panel_token,content_base64,...publicArgs} = args;
      calls.push({tool:name,...publicArgs});
      if (args.action === "chunk" && controls.delayChunk) await controls.delayChunk();
    }
    await route.continue();
  });
  async function verify() {
    child.stdin.write("verify\n");
    assert.equal((await messages.next()).value, "verified");
  }
  const session = await page.context().newCDPSession(page);
  async function drag(locator, paths) {
    const {x,y,width,height} = await locator.boundingBox();
    const dispatch = type => session.send("Input.dispatchDragEvent", {
      type, x:x+width/2, y:y+height/2, data:{items:[],files:paths,dragOperationsMask:1},
    });
    await dispatch("dragEnter");
    await dispatch("dragOver");
    await page.locator("#explorer .upload-target").waitFor();
    await dispatch("drop");
    assert.equal(await page.locator(".upload-target").count(), 0);
  }
  const status = page.locator("#transfer-description");
  return {page,paths,folder,drag,verify,calls,controls,status};
}

function gate(controls) {
  let unblock, seen;
  const pending = new Promise(resolve => { unblock = resolve; });
  const sent = new Promise((resolve, reject) => {
    const timeout = setTimeout(() => reject(new Error("No chunk received")), 30000).unref();
    seen = () => { clearTimeout(timeout); resolve(); };
  });
  controls.delayChunk = async () => {
    controls.delayChunk = null;
    seen();
    await pending;
  };
  return { sent, unblock };
}

test("External folder + file drop preserves names, chunks, 101+ children and the original SSH target on tab switch", async t => {
  const {page,folder,paths,drag,verify,calls,controls,status} = await fixture(t);
  const pause = gate(controls);
  await drag(folder.locator(".name"), paths);
  await page.locator("#transfer-cancel:enabled").waitFor();
  await pause.sent;
  await page.locator('.session-tab[data-device-id="other"]').click();
  await page.locator('#cwd', {hasText:"/other"}).waitFor({state:"attached"});
  pause.unblock();
  await page.locator('.session-tab[data-device-id="target"]').click();
  await status.filter({hasText:/已上传 2 项|上传失败/}).waitFor({timeout:60000});
  assert.match(await status.innerText(), /已上传 2 项.*\/target\/板卡 子目录/);
  assert.equal(await page.locator("#cwd").innerText(), "/target");
  assert.equal(calls.some(c => c.tool === "remote_change_directory"), false);
  assert.ok(calls.every(c => c.session_id === "session-target"));
  const roots = calls.filter(c => c.action === "begin");
  assert.equal(roots.length, 2);
  assert.ok(roots.every(c => !("job_id" in c)));
  assert.ok(roots.every(c => c.remote_path === "/target/板卡 子目录"));
  assert.deepEqual(calls.filter(c => c.action === "chunk" && c.path === "").map(c=>[c.offset,c.final]),
    [[0,false],[512*1024,false],[1024*1024,true]]);
  await verify();
  // A second drop never overwrites the first.
  await drag(folder, [paths[1]]);
  await page.locator("#error-dialog").waitFor();
  assert.match(await page.locator("#error-text").innerText(), /未覆盖/);
  await verify();
});

test("Cancelled drops never publish a partial file. Tree, path and upload area target the current directory", async t => {
  const {page,paths,drag,calls,controls,status} = await fixture(t);
  const pause = gate(controls);
  await drag(page.locator("#cwd"), [paths[1]]);
  await page.locator("#transfer-cancel:enabled").waitFor();
  await pause.sent;
  const cancelled = page.waitForResponse(r=>r.request().method() === "POST" &&
    r.request().postDataJSON()?.name === "remote_transfer_cancel");
  await page.locator("#transfer-cancel").click();
  await cancelled;
  pause.unblock();
  await status.filter({hasText:"已取消"}).waitFor();
  await page.locator("#reload-files").click();
  assert.equal(await page.locator("#error-dialog").isVisible(), false);
  assert.deepEqual(calls.map(c => c.action || c.tool), ["begin","chunk","remote_transfer_cancel"]);
  // Upload with the same name to prove cancellation released the staging job.
  await drag(page.locator("#tree"), [paths[1]]);
  await page.locator("#tree .entry", {hasText:"data file.bin"}).waitFor();
  await page.locator("#upload-drop").drop({
    files:{name:"empty-file",mimeType:"application/octet-stream",buffer:Buffer.alloc(0)},
  });
  await page.locator("#tree .entry", {hasText:"empty-file"}).waitFor();
  const roots = calls.filter(c => c.action === "begin");
  assert.equal(roots.length, 3);
  assert.ok(roots.every(c => c.remote_path === "/target"));
  assert.equal(calls.some(c=>c.tool === "remote_change_directory"), false);
});
