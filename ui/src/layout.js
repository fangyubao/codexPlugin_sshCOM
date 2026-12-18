import { $, state } from "./state.js";
import { renderXpraCheck } from "./xpra-check.js";

// These paths are authored locally. Device names and terminal output always use textContent.
const paths = {
  desktop: "M4 3h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V5q0-2 2-2 M12 17v4 M7 21h10",
  terminal: "M4 5l7 7-7 7 M13 19h7",
  sidebar: "M4 3h16q2 0 2 2v14q0 2-2 2H4q-2 0-2-2V5q0-2 2-2 M9 3v18",
  refresh: "M20 11a8 8 0 1 0-2 7 M20 4v7h-7",
  expand: "M9 4H4v5 M15 4h5v5 M4 15v5h5 M15 20h5v-5",
  restore: "M4 9h5V4 M20 9h-5V4 M9 20v-5H4 M15 20v-5h5",
  plus: "M5 12h14 M12 5v14",
  close: "M6 6l12 12 M18 6 6 18",
  search: "M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0 M16 16l5 5",
  layers: "M12 2l10 5-10 5L2 7z M2 12l10 5 10-5 M2 17l10 5 10-5",
  focus: "M8 3H4v5 M16 3h4v5 M20 16v5h-4 M4 16v5h4 M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0",
  network: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M3 12h18 M12 3c-5 5-5 13 0 18 5-5 5-13 0-18",
  power: "M12 2v9 M6.3 5.8a9 9 0 1 0 11.4 0",
  folder: "M2 7V5a1 1 0 0 1 1-1h6l3 3h9a1 1 0 0 1 1 1v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2z M2 10h20",
  file: "M5 2h9l5 5v15H5z M14 2v6h5 M9 13h6 M9 17h4",
  server: "M3 3h18v7H3z M3 14h18v7H3z M7 6.5h1 M7 17.5h1",
  plug: "M8 3v5m8-5v5M5 8h14v3a7 7 0 0 1-14 0z M12 18v4",
  usb: "M12 20V3l-2 3m2-3 2 3 M12 17l6-5V9h-2v2h2 M12 15l-6-4V8 M10 20a2 2 0 1 1 4 0 2 2 0 1 1-4 0",
  trash: "M3 6h18 M9 6V3h6v3 M5 6l1 15h12l1-15 M10 10v7 M14 10v7",
  edit: "M15 5l4 4M4 16 16.5 3.5a2.8 2.8 0 0 1 4 4L8 20l-5 1z",
  up: "M12 20V4m-7 7 7-7 7 7",
  upload: "M12 16V3 M6 9l6-6 6 6 M3 16v5h18v-5",
  download: "M12 3v13 M6 10l6 6 6-6 M3 16v5h18v-5",
  sun: "M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0 M12 1v2m0 18v2 M1 12h2m18 0h2 M4 4l2 2m12 12 2 2 M4 20l2-2M18 6l2-2",
  moon: "M21 14A9.5 9.5 0 0 1 10 3a9.5 9.5 0 1 0 11 11Z",
};
export function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const path = document.createElementNS(svg.namespaceURI, "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  svg.classList.add("icon");
  path.setAttribute("d", paths[name]);
  svg.append(path);
  return svg;
}

const compact = matchMedia("(max-width: 760px)");
const app = $("app");
function setSidebar(open) {
  app.classList.toggle("drawer", compact.matches && open);
  app.classList.toggle("collapsed", !compact.matches && !open);
  $("toggle-devices").setAttribute("aria-expanded", String(open));
  $("sidebar").inert = !open;
  document.querySelector("main").inert = compact.matches && open;
}
export function closeDrawer() {
  if (app.classList.contains("drawer")) setSidebar(false);
}

export function deviceAddress(device) {
  if (device.kind === "adb") return "USB · " + device.adb_serial;
  if (device.kind === "serial") return device.serial_port + " · " + (device.baud_rate || 115200);
  return (device.username ? device.username + "@" : "") + (device.host || "未配置") +
    (device.port && device.port !== 22 ? ":" + device.port : "");
}

export function filterDevices() {
  const query = $("device-search").value.trim().toLowerCase();
  const list = $("device-list");
  let count = 0;
  for (const row of list.querySelectorAll(".device")) {
    row.hidden = !row.textContent.toLowerCase().includes(query);
    if (!row.hidden) count++;
  }
  list.classList.toggle("no-match", !!state.devices.length && !count);
}

export function renderScope() {
  const targets = state.devices.filter(device => state.selectedIds.has(device.id));
  const count = targets.length;
  const active = state.active;
  const online = targets.filter(device => device.status?.connected).length;
  $("selection-actions").hidden = !count;
  const hiddenTargets = [...document.querySelectorAll(".device[hidden]")].filter(row =>
    state.selectedIds.has(row.dataset.deviceId)).length;
  const pending = state.selectionApiSupported === false ? " · 未同步" :
    hiddenTargets ? " · 隐藏 " + hiddenTargets + " 台" : "";
  $("agent-scope").textContent = (count ? "已勾选 " + count + " 台 · 在线 " + online + " 台"
    : active ? "当前标签 · " + active.name : "未选择设备") + pending;
  $("agent-scope").title = targets.map(d => d.name).join("、") || active?.name || "未选择设备";
  $("scope-summary").textContent = state.selectionApiSupported === false ? "未同步" : count ? "已选 " + count : "当前标签";
  $("scope-link").title = $("agent-scope").textContent;
  $("scope-link").hidden = !active && !count && state.selectionApiSupported !== false;
  for (const row of $("device-list").querySelectorAll(".device")) {
    const checked = state.selectedIds.has(row.dataset.deviceId);
    row.querySelector("input").checked = checked;
    row.classList.toggle("selected", checked);
  }
}

function focusMode(on) {
  app.classList.toggle("focused", on);
  const button = $("focus-mode");
  button.replaceChildren(icon(on ? "restore" : "expand"));
  button.title = on ? "退出专注" : "专注终端";
  button.setAttribute("aria-label", button.title);
  button.setAttribute("aria-pressed", String(on));
  if (on) closeDrawer();
}

export function renderLayout() {
  const device = state.active;
  const live = !!state.session;
  const ssh = state.session?.kind === "ssh";
  app.classList.toggle("live", live);
  $("landing").hidden = live;
  $("workspace").hidden = $("toolbar").hidden = !live;
  renderXpraCheck();
  $("focus-mode").disabled = !live;
  if (!live) focusMode(false);
  $("explorer").classList.toggle("hidden", !ssh);
  $("privilege").hidden = $("view-tabs").hidden = !ssh;
  $("privilege").classList.toggle("elevated", !!state.session?.admin_active);
  $("target").textContent = device ? deviceAddress(device) : "";
  $("target").title = $("target").textContent;
  $("welcome-title").textContent = device?.name || "连接远程设备";
  $("welcome-note").textContent = device ? deviceAddress(device) : "选择已保存的设备，或新建连接";
  $("connect").hidden = !device || live;
  $("connect").textContent = state.connecting ? "连接中…" : "连接";
  $("quick-create").hidden = !!device;
  const error = state.activeWorkspace?.connectionError;
  $("connection-error").hidden = !error;
  $("connection-error").textContent = error || "";
  if (!live) $("terminal-size").textContent = "";
  renderScope();
}

function setTheme(light) {
  document.documentElement.dataset.theme = light ? "light" : "dark";
  $("theme").replaceChildren(icon(light ? "moon" : "sun"));
  $("theme").title = light ? "切换深色" : "切换浅色";
  $("theme").setAttribute("aria-label", $("theme").title);
}

export function initLayout({ showDialog, setView, updateSelectionControls, focusTerminalSurface }) {
  for (const el of document.querySelectorAll("[data-icon]")) el.prepend(icon(el.dataset.icon));
  for (const action of document.querySelectorAll("[data-kind]")) action.onclick = () => showDialog(action.dataset.kind);
  const resetSidebar = () => setSidebar(!compact.matches);
  resetSidebar();
  compact.addEventListener("change", resetSidebar);
  $("toggle-devices").onclick = () => {
    const open = app.classList.contains("focused") || $("sidebar").inert;
    focusMode(false);
    setSidebar(open);
  };
  $("shade").onclick = $("dismiss").onclick = closeDrawer;
  $("browse").onclick = $("scope-link").onclick = () => {
    focusMode(false);
    setSidebar(true);
    $("device-search").focus();
    $("device-search").select();
  };
  $("network-link").onclick = () => {
    focusMode(false);
    setSidebar(true);
    $("proxy-refresh").scrollIntoView({block:"nearest"});
    if (!$("vpn-ip").disabled) $("vpn-ip").focus();
  };
  $("device-search").oninput = () => { filterDevices(); updateSelectionControls(); };
  $("focus-mode").onclick = () => {
    focusMode(!app.classList.contains("focused"));
    if (app.classList.contains("focused")) setView("terminal");
    focusTerminalSurface();
  };
  $("view-tabs").addEventListener("click", event => {
    if (event.target.closest('[data-view="files"]')) focusMode(false);
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && app.classList.contains("drawer") && !document.querySelector("dialog[open]")) {
      closeDrawer();
      $("toggle-devices").focus();
    }
  });
  let light = false;
  try { light = localStorage.getItem("rda-theme") === "light"; } catch {}
  setTheme(light);
  $("theme").onclick = () => {
    light = !light;
    setTheme(light);
    try { localStorage.setItem("rda-theme", light ? "light" : "dark"); } catch {}
  };
  renderLayout();
}
