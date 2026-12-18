import { $, state } from "./state.js";
import { call } from "./api/client.js";
import { showError } from "./dialogs.js";
import { loadFiles } from "./files.js";
import { renderTransfer, transferSize } from "./transfers.js";

const CHUNK_BYTES = 512 * 1024;

function isLocalDrag(event) {
  const types = Array.from(event.dataTransfer?.types || []);
  return types.includes("Files") && !types.includes("application/x-rda-session");
}

function destination(element) {
  if (!(element instanceof Element)) return null;
  const row = element.closest("#tree .entry");
  if (row) {
    const path = row.dataset.remotePath;
    if (!row.matches(".dir") || !path) return null;
    return { element: row, path };
  }
  const area = element.closest("#tree, #cwd, #upload-drop");
  return area ? { element: area, path: state.cwd } : null;
}

// The drag data store is readable only during drop. Keep the entry handles,
// including every root of a multi-item drag, before starting any async work.
function captureEntries(data) {
  const asEntry = file => ({ name:file.name, isFile:true, file:resolve => resolve(file) });
  const items = Array.from(data.items || []).filter(item => item.kind === "file");
  if (!items.length) return Array.from(data.files, asEntry);
  return items.map(item => {
    const entry = item.webkitGetAsEntry?.();
    if (entry) return entry;
    const file = item.getAsFile();
    if (!file) throw new Error("无法读取拖入的项目，请检查本机文件权限。");
    return asEntry(file);
  });
}

function encodeChunk(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.slice(reader.result.indexOf(",") + 1));
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

export async function uploadProject(files, parent, name) {
  const root = {name, isDirectory:true, children:new Map()};
  for (const file of files) {
    const parts = file.webkitRelativePath.split("/").slice(1);
    if (!parts.length || parts.some(p => !p || p === "." || p === "..")) throw new Error("项目路径无效");
    const leaf = parts.pop();
    let dir = root;
    for (const part of parts) {
      if (!dir.children.has(part)) dir.children.set(part, {name:part,isDirectory:true,children:new Map()});
      dir = dir.children.get(part);
    }
    dir.children.set(leaf,{name:leaf,isFile:true,file:resolve => resolve(file)});
  }
  if (!await uploadDropped(null, {path:parent,element:$("bench")}, root)) throw new Error("项目上传未完成，已停止编译。");
}

async function streamEntry(entry, path, send, check) {
  check();
  if (entry.isDirectory) {
    if (path) await send("directory", { path });
    if (entry.children) {
      for (const child of entry.children.values()) await streamEntry(child, path ? path + "/" + child.name : child.name, send, check);
      return;
    }
    const reader = entry.createReader();
    // Chromium returns up to 100 entries per read and signals EOF with [].
    while (true) {
      check();
      const children = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
      if (!children.length) return;
      for (const child of children) {
        await streamEntry(child, path ? path + "/" + child.name : child.name, send, check);
      }
    }
  }
  if (!entry.isFile) throw new Error("不支持该类型的本机文件。");
  const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
  // An empty file still needs an explicit final chunk.
  let offset = 0;
  do {
    check();
    const end = Math.min(file.size, offset + CHUNK_BYTES);
    const content_base64 = await encodeChunk(file.slice(offset, end));
    await send("chunk", { path, offset, content_base64, final: end === file.size }, end - offset);
    offset = end;
  } while (offset < file.size);
}

async function uploadDropped(data, target, project = null) {
  const workspace = state.activeWorkspace;
  const sessionId = state.session?.session_id;
  const token = state.shellToken;
  if (!workspace || !sessionId || !token || state.session.kind !== "ssh" || state.session.sftp_available === false) {
    return showError("请先连接支持 SFTP 的 SSH 设备。");
  }
  if (workspace.transfer?.active && workspace.transfer.sessionId === sessionId) {
    return showError("请等待当前设备的传输完成或先取消。");
  }
  const remotePath = target.path;
  if (!remotePath?.startsWith("/") || workspace.cwdSyncPending ||
      (target.element.matches(".entry") && !state.files.some(f => f.type === "directory" && f.path === remotePath))) {
    return showError("远程目录已变化，请刷新文件列表后重试。");
  }

  // A tab change may hide this job but must never redirect it to another session.
  const auth = { session_id:sessionId, panel_token:token };
  const job = { active:true, sessionId, message:"正在读取本机文件…" };
  workspace.transfer = job;
  const valid = () => workspace.transfer === job && workspace.session?.session_id === sessionId && workspace.shellToken === token;
  const visible = () => valid() && state.activeWorkspace === workspace;
  const check = () => {
    if (!valid() || job.cancelling) throw new Error("传输已取消");
  };
  const update = message => {
    job.message = message;
    if (visible()) renderTransfer();
  };
  let completed = 0;
  let bytes = 0;
  let label;
  async function send(action, args = {}, chunkSize = 0) {
    check();
    const request = { ...auth, action, ...args };
    if (action !== "begin") request.job_id = job.id;
    const result = await call("remote_drop_upload", request);
    if (action === "begin") {
      if (!result.job_id) throw new Error("当前服务不支持拖拽上传，请更新插件。");
      job.id = result.job_id;
    }
    if (result.status === "failed") throw new Error(result.error || "传输失败");
    if (result.status === "cancelled") job.cancelling = true;
    if (action !== "finish") {
      check();
      bytes += chunkSize;
      update(`上传中 · ${label} · ${transferSize(bytes)}`);
    }
    return result;
  }

  renderTransfer();
  try {
    const entries = project ? [project] : captureEntries(data);
    if (!entries.length) throw new Error("未读取到拖入的文件或文件夹。");
    for (const entry of entries) {
      label = (entries.length > 1 ? `${completed + 1}/${entries.length} · ` : "") + entry.name;
      await send("begin", { remote_path:remotePath, name:entry.name, kind:entry.isDirectory ? "directory" : "file" });
      await streamEntry(entry, "", send, check);
      let result = await send("finish");
      while (result.status === "running") {
        await new Promise(resolve => setTimeout(resolve, 400));
        check();
        result = await call("remote_transfer_status", { ...auth, job_id:job.id });
      }
      if (result.status === "cancelled") job.cancelling = true;
      if (result.status !== "completed") throw new Error(result.error || "服务未确认上传完成。");
      completed++;
      delete job.id;
    }
    update(`已上传 ${completed} 项 · ${transferSize(bytes)} → ${remotePath}`);
    return true;
  } catch (error) {
    if (job.id && !job.cancelling) {
      await call("remote_transfer_cancel", { ...auth, job_id:job.id }).catch(() => {});
    }
    const prior = completed ? `已上传 ${completed} 项 · ` : "";
    if (job.cancelling || !valid()) update(prior + "传输已取消");
    else {
      update(prior + "上传失败 · " + error.message);
      if (visible()) showError(job.message, "拖拽上传失败");
    }
  } finally {
    job.active = false;
    if (visible()) {
      renderTransfer();
      if (completed && state.cwd === remotePath && !workspace.cwdSyncPending) await loadFiles(remotePath);
    } else if (completed && valid() && workspace.cwd === remotePath) {
      workspace.files = [];
    }
  }
}

export function installDropUpload() {
  let highlighted;
  const highlight = element => {
    if (element === highlighted) return;
    highlighted?.classList.remove("upload-target");
    highlighted = element;
    highlighted?.classList.add("upload-target");
  };
  function handleDrag(event) {
    if (!isLocalDrag(event)) return;
    // A file released outside the tree must not navigate away from the terminal.
    event.preventDefault();
    event.stopPropagation();
    // Don't re-upload our own native Windows drag if it passes over this pane.
    const outgoing = [...state.workspaces.values()].some(w => w.transfer?.nativeDrag && w.transfer.active);
    const target = outgoing ? null : destination(event.target);
    event.dataTransfer.dropEffect = target ? "copy" : "none";
    highlight(target?.element);
    if (event.type === "drop") {
      highlight(null);
      if (target) void uploadDropped(event.dataTransfer, target);
    }
  }
  for (const type of ["dragenter", "dragover", "drop"]) document.addEventListener(type, handleDrag, true);
  document.addEventListener("dragleave", event => {
    if (highlighted?.contains(event.target) && !highlighted.contains(event.relatedTarget)) highlight(null);
  }, true);
  window.addEventListener("blur", () => highlight(null));
  document.addEventListener("dragend", () => highlight(null), true);
}
