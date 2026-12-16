import { $, state } from "./state.js";
import { call } from "./api/client.js";
import { fileClassForName } from "./terminal/screen.js";
import { log } from "./workspace.js";
import { icon as createIcon } from "./layout.js";

let downloadEntry;
function setFileDownloadHandler(handler) { downloadEntry = handler; }

async function loadFiles(path, options = {}) {
  const session = state.session;
  const generation = state.generation;
  const sessionId = session?.session_id;
  const request = Number.isInteger(options.request) ? options.request : ++state.cwdRequest;
  if (!session || session.kind !== "ssh" || session.sftp_available === false) return false;
  if (request !== state.cwdRequest) return false;
  try {
    const result = await call("remote_list_files", { session_id: sessionId, path });
    if (state.generation !== generation || state.session?.session_id !== sessionId || state.cwdRequest !== request) return false;
    state.cwd = result.path || path;
    state.files = result.entries || [];
    $("cwd").textContent = state.cwd;
    renderFiles();
    return true;
  } catch (error) {
    if (state.generation === generation && state.session?.session_id === sessionId && state.cwdRequest === request) log(`读取文件目录失败：${error.message}`, "err");
    return false;
  }
}
function remoteFileClass(file) {
  if (file.type === "directory") return "dir";
  const token = fileClassForName(file.name || "").replace(/^token-file-/, "");
  return token || "file";
}
function renderFiles() {
  const tree = $("tree");
  tree.replaceChildren();
  if (!state.session) { tree.innerHTML = '<div class="empty">SSH 连接后显示文件目录</div>'; return; }
  if (!state.files.length) { tree.innerHTML = '<div class="empty">目录为空</div>'; return; }
  state.files.forEach(file => {
    const row = document.createElement("div");
    row.className = `entry ${remoteFileClass(file)}`;
    if (file.type === "directory") row.dataset.remotePath = file.path;
    const icon = createIcon(file.type === "directory" ? "folder" : "file");
    const name = document.createElement("span");
    name.className = "name";
    name.textContent = file.name;
    const download = document.createElement("button");
    download.type = "button";
    download.className = "entry-download ghost";
    download.title = "下载到本机 · " + file.name;
    download.setAttribute("aria-label", download.title);
    download.append(createIcon("download"));
    const sessionId = state.session.session_id;
    const native = state.session.native_file_drag === true;
    row.draggable = !native;
    row.title = native ? file.name + " · 拖至桌面或资源管理器" : file.name;
    download.onclick = event => {
      event.stopPropagation();
      downloadEntry(file);
    };
    row.append(icon, name, download);
    let dragged = false, press = null;
    const current = () => row.isConnected && state.session?.session_id === sessionId && state.files.includes(file);
    function resetPress() {
      if (!press) return;
      const id = press.id;
      press = null;
      if (row.hasPointerCapture(id)) row.releasePointerCapture(id);
    }
    row.onpointerdown = event => {
      if (!event.isTrusted || !event.isPrimary || event.button !== 0) return;
      dragged = false;
      resetPress();
      row.draggable = !native || event.shiftKey;
      if (row.draggable || event.target.closest("button") || event.pointerType !== "mouse" || !current()) return;
      // Begin before the browser can consume the gesture. Capture just the
      // initial movement, then release the pointer for the Windows receiver.
      press = { id:event.pointerId, x:event.clientX, y:event.clientY };
      row.setPointerCapture(press.id);
    };
    row.onpointermove = event => {
      if (!event.isTrusted || !press || event.pointerId !== press.id) return;
      if (!(event.buttons & 1) || !current()) return resetPress();
      if (Math.hypot(event.clientX - press.x, event.clientY - press.y) < 4) return;
      dragged = true;
      resetPress();
      event.preventDefault();
      row.classList.add("outgoing");
      void Promise.resolve(downloadEntry(file, true)).finally(() => row.classList.remove("outgoing"));
    };
    row.onpointerup = row.onpointercancel = row.onlostpointercapture = resetPress;
    row.onclick = () => {
      if (dragged || sessionId !== state.session?.session_id) return;
      if (file.type === "directory") changeDir(file.path);
      else log(`已选择 ${file.path}`);
    };
    row.ondragstart = event => {
      dragged = true;
      if (!current() || (native && !event.shiftKey)) return event.preventDefault();
      const key = Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-");
      state.dragPath = { path:file.path, key, sessionId };
      event.dataTransfer.effectAllowed = "copy";
      event.dataTransfer.setData("application/x-rda-session", key);
      $("download-drop").hidden = false;
    };
    row.ondragend = () => {
      row.draggable = !native;
      state.dragPath = null;
      $("download-drop").classList.remove("over");
      $("download-drop").hidden = state.session?.native_file_drag === true;
    };
    tree.appendChild(row);
  });
}
async function changeDir(path, options = {}) {
  const session = state.session;
  const workspace = state.activeWorkspace;
  const generation = state.generation;
  const sessionId = session?.session_id;
  const request = ++state.cwdRequest;
  if (!session || session.kind !== "ssh") return false;
  if (workspace) {
    workspace.cwdRequest = request;
    workspace.cwdSyncPending = true;
  }
  try {
    const result = await call("remote_change_directory", { session_id: sessionId, path, sync_shell: options.syncShell !== false });
    if (state.generation !== generation || state.session?.session_id !== sessionId || state.cwdRequest !== request) return false;
    state.cwd = result.cwd || path;
    return await loadFiles(state.cwd, { request });
  } catch (error) {
    if (state.generation === generation && state.session?.session_id === sessionId && state.cwdRequest === request) log(`切换目录失败：${error.message}`, "err");
    return false;
  } finally {
    // A newer directory request may already belong to this workspace.  Only clear the
    // marker for the request that started this operation; otherwise a refresh could race
    // the newer request and replace its path/file list.
    if (workspace && workspace.cwdRequest === request) workspace.cwdSyncPending = false;
  }
}

function syncRawCdLine(line, sessionId) {
  if (state.session?.session_id !== sessionId || state.session?.kind !== "ssh") return;
  const match = String(line || "").trim().match(/^cd(?:\s+(.+))?$/);
  if (!match) return;
  const path = (match[1] || "~").trim().replace(/^['"]|['"]$/g, "");
  changeDir(path, { syncShell: false });
}

export { changeDir, loadFiles, renderFiles, setFileDownloadHandler, syncRawCdLine };
