// Browser regression tests with isolated local panel and remote HTML5 fixtures.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require(require.resolve("playwright", { paths: [path.resolve(__dirname, "../ui")] }));

async function viewer(t) {
  const browser = await chromium.launch({ channel:process.env.RDA_BROWSER_CHANNEL || undefined });
  t.after(() => browser.close());
  const page = await browser.newPage({ viewport: {width:340, height:520} });
  page.setDefaultTimeout(5000);
  const errors = [], requests = [], calls = [];
  page.on("pageerror", e => errors.push(e.message));
  t.after(() => assert.deepEqual(errors, []));
  await page.route("**/*", async route => {
    const req = route.request();
    const url = new URL(req.url());
    if (url.origin === "http://127.0.0.1:52842") {
      if (url.pathname === "/") return route.fulfill({ path:path.resolve(__dirname, "../ui/index.html"), contentType:"text/html" });
      const { name } = req.postDataJSON();
      calls.push(name);
      return route.fulfill({ json:{ devices:[{ id:"1", kind:"ssh", name:"Board" }] } });
    }
    requests.push({ url:url.href, headers:req.headers() });
    return route.fulfill({ contentType:"text/html", body:'<input id="key"><p>HTML5</p>' });
  });
  await page.goto("http://127.0.0.1:52842/?standalone=1&token=local-example");
  await page.click("#desktop-launch");
  return { page, calls, requests };
}

test("direct desktop works without a device, password or panel token reaching the host", async t => {
  const { page, requests, calls } = await viewer(t);
  await page.fill("#desktop-url", "https://board.example:14500/connect.html");
  assert.equal(requests.length, 0);
  await page.click("#desktop-submit");
  const input = page.frameLocator("#desktop-frames iframe").locator("#key");
  await input.pressSequentially("desktop");
  assert.equal(await input.inputValue(), "desktop");
  assert.equal(requests.length, 1);
  assert.equal(requests[0].headers.referer, undefined);
  assert.equal(requests[0].headers["x-rda-token"], undefined);
  assert.doesNotMatch(JSON.stringify(requests), /local-example/);
  assert.ok(!calls.some(n => /connect|xpra|shell/.test(n)));
  assert.equal(await page.locator("#desktop-popout").getAttribute("rel"), "noopener noreferrer");
  assert.equal(await page.locator("#desktop-popout").getAttribute("href"), requests[0].url);
  await page.click("#desktop-hide");
  await page.click("#desktop-launch");
  assert.equal(await input.inputValue(), "desktop");
  assert.equal(requests.length, 1);
  await page.click("#desktop-close");
  assert.equal(await page.locator("iframe").count(), 0);
  assert.equal(await page.locator("#desktop-view").isVisible(), false);
});

test("unsafe and ambiguous desktop addresses stay local", async t => {
  const { page, requests } = await viewer(t);
  for (const url of ["http://board.example/", "https://u:pass@host/", "javascript:alert(9)", "file:///test",
      "http://127.0.0.1:52842/", "https://example/?password=test", "https://example/#secret", "example:65536"]) {
    await page.fill("#desktop-url", url);
    await page.click("#desktop-submit");
    assert.ok(await page.isVisible("#desktop-error"), url);
    assert.equal(await page.getAttribute("#desktop-external", "href"), null);
    assert.equal(await page.locator("iframe").count(), 0);
    assert.equal(requests.length, 0);
  }
  await page.click("#desktop-cancel");
  assert.equal(await page.isVisible("#desktop-address"), false);
});

test("multiple desktop tabs keep separate client state and close individually", async t => {
  const { page, requests } = await viewer(t);
  for (const url of ["board.example:14500", "http://127.0.0.1:19988/", "board.example:14500"]) {
    if (await page.isVisible("#desktop-view")) await page.click("#desktop-new");
    await page.fill("#desktop-url", url);
    await page.click("#desktop-submit");
    await page.frameLocator("iframe:visible").locator("#key").waitFor();
  }
  assert.equal(requests.length, 2);
  assert.equal(await page.locator("#desktop-tabs button").count(), 2);
  assert.equal(await page.locator("iframe:visible").getAttribute("src"), "https://board.example:14500/");
  assert.ok(await page.locator(".desktop-bar").evaluate(el => el.scrollWidth <= el.clientWidth));
  await page.click("#desktop-close");
  assert.equal(await page.locator("iframe:visible").getAttribute("src"), "http://127.0.0.1:19988/");
  await page.click("#desktop-reload");
  await page.frameLocator("iframe:visible").locator("#key").waitFor();
  assert.equal(requests.length, 3);
});
