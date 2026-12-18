// The server supplies its own Xpra client. No desktop pixels, passwords or
// key events pass through MCP, and no page-load event is treated as a login.
import { $ } from "./state.js";
import { getTaskPanelUrl, standalone } from "./api/client.js";
import { desktopUrl } from "./desktop-url.js";
import { loadDesktopFrame } from "./xpra-credentials.js";
import {
  activateLink, desktopOptions, dropLink, initDesktopLink, matchDesktop, prepareDesktop,
  reconnectTab, releaseFocus,
} from "./desktop-link.js";

const tabs = new Map();
let active;
const hint = "若页面空白或拒绝嵌入，请在新窗口打开";

function validate(showError = true) {
  const external = $("desktop-external");
  const error = $("desktop-error");
  try {
    const url = desktopUrl($("desktop-url").value);
    external.href = url.href;
    error.hidden = true;
    return url;
  } catch (e) {
    external.removeAttribute("href");
    error.textContent = e instanceof TypeError ? "地址或端口无效，请检查后重试。" : e.message;
    error.hidden = !showError;
  }
}

export function openViewer(host = "", id = "", tunnel = "") {
  prepareDesktop(host, id);
  if (tunnel) {
    const target = desktopUrl(tunnel);
    if (target.hostname !== "127.0.0.1" || target.protocol !== "http:" || !target.port) throw new Error("无效的 SSH 隧道地址。");
    $("desktop-url").value = target.href;
  }
  const taskUrl = getTaskPanelUrl();
  $("desktop-task-panel").hidden = !taskUrl;
  if (taskUrl) $("desktop-task-panel").href = taskUrl;
  validate(false);
  $("desktop-address").showModal();
  $("desktop-url").select();
}

function selectTab(tab) {
  active = tab;
  document.dispatchEvent(new CustomEvent("rda-desktop-focus", {detail:{id:tab.id, url:tab.url.href}}));
  for (const item of tabs.values()) {
    item.button.setAttribute("aria-selected", item === tab ? "true" : "false");
    item.frame.hidden = item !== tab;
  }
  $("desktop-hint").textContent = $("desktop-tab-password").hidden ? "直连需 Xpra 凭据" : "自动填写桌面密码";
  $("desktop-hint").title = hint;
  $("desktop-popout").href = tab.url.href;
  if (!$("desktop-view").open) $("desktop-view").showModal();
  tab.button.scrollIntoView({ block:"nearest", inline:"nearest" });
  tab.frame.focus();
  void activateLink(tab);
}

function updateCount() {
  const badge = $("desktop-launch").querySelector("b");
  badge.hidden = tabs.size === 0;
  badge.textContent = String(tabs.size);
}

function attach(url) {
  const options = desktopOptions();
  const key = JSON.stringify([url.href, options.identity]);
  if (tabs.has(key)) {
    const existing = tabs.get(key);
    Object.assign(existing, options);
    if (existing.frame.src.endsWith("/_rda_login")) loadDesktopFrame(existing);
    return selectTab(existing);
  }
  const button = document.createElement("button");
  button.setAttribute("role", "tab");
  button.textContent = options.name || (url.host + (url.pathname === "/" ? "" : url.pathname));
  button.title = url.href;
  const frame = document.createElement("iframe");
  frame.title = "Xpra · " + button.textContent;
  frame.referrerPolicy = "no-referrer";
  frame.setAttribute("sandbox", "allow-scripts allow-same-origin allow-forms allow-pointer-lock");
  const tab = { ...options, key, url, button, frame };
  loadDesktopFrame(tab);
  tabs.set(key, tab);
  button.onclick = () => selectTab(tab);
  $("desktop-tabs").append(button);
  $("desktop-frames").append(frame);
  updateCount();
  selectTab(tab);
}

async function exitScreen() {
  if (document.fullscreenElement === $("desktop-screen")) await document.exitFullscreen().catch(() => {});
}

function removeTabs(items, disconnected = false) {
  for (const tab of items) {
    dropLink(tab, disconnected);
    tabs.delete(tab.key);
    tab.frame.remove();
    tab.button.remove();
  }
  updateCount();
  if (!active || !items.includes(active)) return;
  active = Array.from(tabs.values()).pop();
  if (!active) document.dispatchEvent(new CustomEvent("rda-desktop-focus"));
  if (!$("desktop-view").open) return;
  if (active) selectTab(active);
  else $("desktop-view").close();
}

export function desktopConnectionLost(id) {
  const matching = [...tabs.values()].filter(t => t.id === id);
  reconnectTab(matching.find(t => t.reconnect) || matching[0]);
}

export function initXpraViewer() {
  initDesktopLink();
  const view = $("desktop-view");
  const address = $("desktop-address");
  const embedded = standalone || window.parent === window;
  // MCP Apps have a fixed resource allowlist. Do not weaken it for arbitrary hosts.
  $("desktop-submit").hidden = !embedded;
  if (!embedded) {
    $("desktop-login-note").textContent = "此宿主限制内嵌远程网页。请打开当前任务的联动面板使用桌面标签，或仅在新窗口中查看网页。";
    $("desktop-options").style.display = "none";
    $("desktop-task-panel").onclick = () => {
      // Keep only one reader for each interactive SSH channel while the
      // companion handles terminal output in its own browser tab.
      document.dispatchEvent(new Event("rda-task-handoff"));
      address.close();
    };
  }
  $("desktop-external").classList.toggle("external-only", !embedded);
  $("desktop-launch").onclick = () => active ? selectTab(active) : openViewer();
  $("desktop-cancel").onclick = () => address.close();
  $("desktop-url").oninput = () => {
    const url = validate(false);
    matchDesktop(url);
    // A gateway URL without a unique match can be bound to an account
    // manually without losing its custom path or port.
    $("desktop-url").dataset.custom = url && !$("desktop-device").value ? "1" : "";
  };
  $("desktop-url").onchange = () => validate(false);
  $("desktop-external").onclick = event => {
    if (!validate()) event.preventDefault();
  };
  $("desktop-form").onsubmit = event => {
    event.preventDefault();
    const url = validate();
    if (!url) return;
    if (!embedded) return $("desktop-external").click();
    address.close();
    attach(url);
  };
  $("desktop-new").onclick = async () => { await exitScreen(); openViewer(); };
  $("desktop-hide").onclick = async () => { await exitScreen(); view.close(); };
  view.onclose = () => {
    if (!view.open) releaseFocus();
    void exitScreen();
  };
  $("desktop-close").onclick = () => removeTabs([active]);
  document.addEventListener("rda-desktop-stopped", event => {
    removeTabs([...tabs.values()].filter(tab => tab.id === event.detail && tab.frame.src.endsWith("/_rda_login")), true);
  });
  document.addEventListener("rda-disconnect", event => {
    removeTabs([...tabs.values()].filter(tab => tab.id === event.detail), true);
  });
  $("desktop-reload").onclick = () => loadDesktopFrame(active);
  const full = $("desktop-full");
  full.hidden = !document.fullscreenEnabled;
  full.onclick = async () => {
    try {
      if (document.fullscreenElement) await exitScreen();
      else await $("desktop-screen").requestFullscreen();
    } catch { $("desktop-hint").textContent = "当前面板不支持全屏，可在新窗口打开。"; }
  };
  document.addEventListener("fullscreenchange", () => {
    full.title = document.fullscreenElement === $("desktop-screen") ? "退出全屏" : "全屏";
    full.setAttribute("aria-label", full.title);
  });
}
