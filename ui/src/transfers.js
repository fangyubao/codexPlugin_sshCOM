import { $, state } from "./state.js";
import { call } from "./api/client.js";
import { loadFiles } from "./files.js";
import { log } from "./workspace.js";
import { showError } from "./dialogs.js";

function transferSize(bytes) {
  const value = Math.max(0, Number(bytes) || 0);
  const unit = Math.max(0, Math.min(3, Math.floor(Math.log2(value || 1) / 10)));
  return (value / 1024 ** unit).toFixed(unit ? 1 : 0) + " " + ["B", "KiB", "MiB", "GiB"][unit];
}
function renderTransfer() {
  const session = state.session;
  const available = session?.kind === "ssh" && session.sftp_available !== false && state.shellToken;
  const current = state.activeWorkspace?.transfer;
  const job = current?.sessionId === session?.session_id ? current : null;
  $("upload-file").disabled = $("upload-directory").disabled = !available || Boolean(job?.active);
  $("transfer-cancel").hidden = !job?.active;
  $("transfer-cancel").disabled = !job?.id || job.cancelling || job.copying;
  const native = session?.native_file_drag === true;
  $("download-retry").hidden = !available || !job?.retry || job.active;
  $("save-desktop").title = job?.retry?.path || "";
  $("download-drop").hidden = native && !state.dragPath;
  $("transfer-description").textContent = job?.message || (native ? "拖到桌面下载 · 拖到文件夹上传" : "大文件和目录使用 SSH 流式传输");
}
async function startTransfer(direction, kind, remotePath, mode = false) {
  const nativeDrag = mode === true;
  const desktop = mode === "desktop";
  const workspace = state.activeWorkspace;
  const sessionId = state.session?.session_id;
  if (!sessionId || !state.shellToken || state.session.kind !== "ssh" || !workspace) {
    return showError("当前 SSH 面板未取得文件传输权限，请重新连接设备。");
  }
  if (workspace.transfer?.active && workspace.transfer.sessionId === sessionId) {
    showError("请等待当前设备的传输完成或先取消。");
    return;
  }
  if (!remotePath?.startsWith("/")) return showError("请先在文件大纲中打开有效的远程目录。");
  const args = { session_id: sessionId, panel_token: state.shellToken };
  const choosing = nativeDrag ? "拖到桌面或文件夹空白处松开" : desktop ? "正在保存到桌面…" : "等待选择本地路径…";
  const job = { active:true, nativeDrag, sessionId, message:choosing };
  workspace.transfer = job;
  const valid = () => workspace.transfer === job && workspace.session?.session_id === sessionId;
  const visible = () => valid() && workspace === state.activeWorkspace;
  renderTransfer();
  let started = 0;
  try {
    const request = { ...args, kind, remote_path: remotePath };
    let result = desktop ? await call("remote_save_desktop", request)
      : nativeDrag ? await call("remote_drag_out", request)
      : await call("remote_transfer_start", { ...request, direction });
    if (!result.job_id) throw new Error("当前服务未返回传输任务，请检查插件版本。");
    job.id = result.job_id;
    while (valid()) {
      const bytes = result.bytes_transferred || 0;
      const summary = `${result.files_transferred || 0} 个文件 · ${transferSize(bytes)}`;
      if (result.status === "completed") {
        const outcome = desktop ? "已保存到桌面" : result.saved ? "已保存" : nativeDrag ? "已交给 Windows" : "已完成";
        job.message = outcome + " · " + summary + (result.skipped_entries ? ` · 跳过 ${result.skipped_entries} 项` : "");
        if (direction === "upload") {
          if (visible() && state.cwd === remotePath) await loadFiles(remotePath);
          else if (!visible()) workspace.files = [];
        }
        break;
      }
      if (result.status === "cancelled") {
        job.message = !nativeDrag || job.cancelling || result.reason === "cancelled" ? "传输已取消"
          : result.reason === "released" ? "鼠标已提前松开，请按住文件名拖至桌面"
          : "Windows 未接收，请拖到桌面或文件夹空白处";
        if (nativeDrag && !job.cancelling && result.reason !== "cancelled") {
          job.retry = { path:remotePath, kind };
          job.message += " · " + remotePath.split("/").pop();
        }
        break;
      }
      if (result.status === "failed") throw new Error(result.error || "传输失败");
      if (!["choosing", "running"].includes(result.status)) throw new Error("未知传输状态");
      if (result.status === "running" && !started) started = performance.now();
      const elapsed = (performance.now() - started) / 1000;
      job.copying = result.phase === "copying";
      job.message = job.cancelling ? "正在取消…" : job.copying ? "Windows 正在复制…"
        : result.phase === "locating" ? "正在确认保存位置…" : !started ? choosing
        : (direction === "upload" ? "上传中 · " : "下载中 · ") + summary + (elapsed >= 1 ? " · " + transferSize(bytes / elapsed) + "/s" : "");
      if (visible()) renderTransfer();
      await new Promise(resolve => setTimeout(resolve, nativeDrag && !started ? 150 : 500));
      if (!valid()) return;
      result = await call("remote_transfer_status", { ...args, job_id:job.id });
    }
  } catch (error) {
    job.message = "传输异常 · " + error.message;
    if (visible()) showError(error.message, "文件传输异常");
  } finally {
    job.active = false;
    if (visible()) renderTransfer();
  }
}
$("upload-file").onclick = () => startTransfer("upload", "file", state.cwd);
$("upload-directory").onclick = () => startTransfer("upload", "directory", state.cwd);
function retryDownload(mode) {
  const job = state.activeWorkspace?.transfer;
  if (!job?.retry || job.active || job.sessionId !== state.session?.session_id) return;
  return startTransfer("download", job.retry.kind, job.retry.path, mode);
}
$("save-desktop").onclick = () => retryDownload("desktop");
$("save-elsewhere").onclick = () => retryDownload(false);
$("transfer-cancel").onclick = async () => {
  const job = state.activeWorkspace?.transfer;
  if (!job?.active || !job.id || job.sessionId !== state.session?.session_id) return;
  job.cancelling = true;
  renderTransfer();
  try {
    await call("remote_transfer_cancel", { session_id: job.sessionId, panel_token: state.shellToken, job_id:job.id });
  } catch (error) {
    job.cancelling = false;
    if (state.activeWorkspace?.transfer === job) showError(error.message, "取消失败");
    renderTransfer();
  }
};
async function downloadDragged() {
  const remotePath = state.dragPath?.path;
  const session = state.session;
  const generation = state.generation;
  const sessionId = session?.session_id;
  state.dragPath = null;
  if (!remotePath || !session || session.kind !== "ssh") return;
  const file = state.files.find(entry => entry.path === remotePath);
  if (!file) return;
  if (file.type === "directory" || file.size > 1024 * 1024) return startTransfer("download", file.type, remotePath);
  try {
    const result = await call("remote_download", { session_id: sessionId, remote_path: remotePath, as_base64: true });
    if (state.generation !== generation || state.session?.session_id !== sessionId) return;
    const bytes = Uint8Array.from(atob(result.content_base64), c => c.charCodeAt(0));
    const url = URL.createObjectURL(new Blob([bytes]));
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = result.filename || remotePath.split("/").pop();
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    log(`已交给浏览器下载：${anchor.download}`, "info");
  } catch (error) {
    if (state.generation === generation && state.session?.session_id === sessionId) log(`下载失败：${error.message}`, "err");
  }
}

export { downloadDragged, renderTransfer, startTransfer, transferSize };
