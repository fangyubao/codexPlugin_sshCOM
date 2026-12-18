// Keep Xpra login secrets in memory for one SSH session. A password never goes
// into the desktop URL, host notifications, saved profiles or deployment logs.
import { $, state } from "./state.js";
import { desktopUrl } from "./desktop-url.js";

const tunnels = new WeakMap();
const clients = new WeakMap();
let active, showing;

export function loadDesktopFrame(tab) {
  const link = {id:tab.id, url:tab.url.href};
  const entry = lookup(link);
  clients.delete(tab.frame);
  if (entry) clients.set(tab.frame, {link, entry});
  tab.frame.src = entry ? new URL("/_rda_login", tab.url).href : link.url;
}

function lookup(link) {
  const ws = link?.id && state.workspaces.get(link.id);
  const entry = ws && tunnels.get(ws);
  if (entry && entry.url === link.url && ws.session?.connected &&
      entry.sessionId === ws.session.session_id && entry.token === ws.shellToken) return entry;
}

function addressLink() {
  if (!$("desktop-address").open) return null;
  return { id:$("desktop-device").value, url:$("desktop-url").value };
}

export function rememberDesktopLogin(check, response) {
  const url = desktopUrl(response?.url || "");
  if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.port ||
      url.pathname !== "/" || typeof response.desktop_password !== "string" || !response.desktop_password) {
    throw new Error("未收到有效的本机隧道和桌面密码，请检查 SSH 连接后重试。");
  }
  tunnels.set(check.workspace, {
    url:url.href, sessionId:check.session_id, token:check.panel_token, password:response.desktop_password,
  });
  return url.href;
}

export function refreshDesktopLogin() {
  $("desktop-login-password").hidden = !lookup(addressLink());
  $("desktop-tab-password").hidden = !lookup(active);
  $("desktop-copy-password").hidden = !lookup(active);
  if (!$("desktop-submit").hidden) $("desktop-login-note").textContent = lookup(addressLink()) ?
    "面板会自动填写 Xpra 独立密码。新窗口需要手动复制桌面密码，无需输入 SSH 账号。" :
    "直连需使用该 Xpra 服务的凭据。插件部署的桌面请从已连接终端选择「桌面 → 通过 SSH 连接桌面」自动登录。";
  if (showing && !lookup(showing)) $("xpra-login").close();
}

export function initDesktopLogin() {
  window.addEventListener("message", event => {
    if (event.data !== "rda-xpra-login") return;
    for (const frame of $("desktop-frames").querySelectorAll("iframe")) {
      const client = clients.get(frame);
      if (!client || frame.contentWindow !== event.source || event.origin !== new URL(client.link.url).origin ||
          lookup(client.link) !== client.entry) continue;
      clients.delete(frame);
      event.source.postMessage({rdaPassword:client.entry.password}, event.origin);
    }
  });
  const dialog = document.createElement("dialog");
  dialog.id = "xpra-login";
  dialog.setAttribute("aria-labelledby", "xpra-login-title");
  dialog.innerHTML = `
    <div class="dialog-title">
      <h3 id="xpra-login-title">桌面登录密码</h3>
      <span class="spacer"></span>
      <button id="xpra-login-close" class="icon-button" aria-label="关闭密码窗口">×</button>
    </div>
    <p id="xpra-login-description" class="note"></p>
    <input type="text" id="xpra-login-value" readonly hidden autocomplete="off" spellcheck="false" aria-label="桌面登录密码">
    <p id="xpra-login-notice" class="note" role="status"></p>
    <div class="form-actions">
      <button id="xpra-login-show" aria-controls="xpra-login-value">显示密码</button>
      <button id="xpra-login-copy" class="primary">复制密码</button>
    </div>`;
  document.body.append(dialog);
  const value = $("xpra-login-value");
  const message = $("xpra-login-notice");
  const toggle = $("xpra-login-show");
  const mask = () => {
    value.value = "";
    value.hidden = true;
    toggle.textContent = "显示密码";
    message.textContent = "";
  };
  const reveal = link => {
    if (!lookup(link)) return refreshDesktopLogin();
    showing = link;
    mask();
    const name = state.workspaces.get(link.id).device?.name || link.id;
    $("xpra-login-description").textContent = "「" + name + "」的 Xpra 独立密码，无需 SSH 账号。服务重启后请重新打开 SSH 隧道获取新密码。";
    dialog.showModal();
  };
  toggle.onclick = () => {
    const entry = lookup(showing);
    if (!entry) return dialog.close();
    if (!value.hidden) return mask();
    value.value = entry.password;
    value.hidden = false;
    value.select();
    toggle.textContent = "隐藏密码";
  };
  $("xpra-login-copy").onclick = async () => {
    const entry = lookup(showing);
    if (!entry) return dialog.close();
    try {
      await navigator.clipboard.writeText(entry.password);
      if (lookup(showing) === entry) message.textContent = "已复制，可粘贴到 Xpra 登录页。";
    } catch {
      if (lookup(showing) === entry) message.textContent = "无法写入剪贴板。请点「显示密码」后手动复制。";
    }
  };
  $("xpra-login-close").onclick = () => dialog.close();
  dialog.onclose = () => { showing = null; mask(); };
  $("desktop-login-password").onclick = () => reveal(addressLink());
  $("desktop-tab-password").onclick = () => reveal(active);
  $("desktop-copy-password").onclick = () => {
    reveal(active);
    if (dialog.open) $("xpra-login-copy").click();
  };
  $("desktop-form").addEventListener("input", refreshDesktopLogin);
  $("desktop-form").addEventListener("change", refreshDesktopLogin);
  new MutationObserver(refreshDesktopLogin).observe($("desktop-address"), { attributes:true, attributeFilter:["open"] });
  document.addEventListener("rda-desktop-focus", event => {
    active = event.detail;
    refreshDesktopLogin();
  });
  for (const name of ["rda-disconnect", "rda-desktop-stopped"]) document.addEventListener(name, event => {
    const ws = state.workspaces.get(event.detail);
    if (ws) tunnels.delete(ws);
    refreshDesktopLogin();
  });
}
