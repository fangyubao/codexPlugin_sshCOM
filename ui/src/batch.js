import { $, state } from "./state.js";
import { askConfirm, showError } from "./dialogs.js";
import { call } from "./api/client.js";
import { connect, selectDevice } from "./connection.js";
import { ensureWorkspace, log, workspaceForId } from "./workspace.js";
import { renderSessionTabs, scheduleSelectionSync, updateSelectionControls } from "./devices.js";

async function connectSelectedDevices() {
  const devices = state.devices.filter(device => state.selectedIds.has(device.id));
  if (!devices.length) { showError("请先在设备列表勾选至少一台设备。", "没有选中设备"); return; }
  const originalId = state.active?.id || null;
  const connected = [];
  state.batchConnecting = true;
  updateSelectionControls();
  try {
    for (const device of devices) {
      const workspace = ensureWorkspace(device);
      if (workspace.session?.session_id) { connected.push(device.id); continue; }
      if (!await selectDevice(device, { skipSelectionSync: true })) continue;
      if (await connect()) connected.push(device.id);
    }
    const original = originalId && state.devices.find(device => device.id === originalId);
    if (original) await selectDevice(original, { skipSelectionSync: true });
    if (!connected.length) log("所选设备没有连接成功。", "err");
    else log(`已连接所选设备：${connected.length}/${devices.length}`, "info");
  } finally {
    state.batchConnecting = false;
    updateSelectionControls();
    renderSessionTabs();
    scheduleSelectionSync();
  }
}
function openBatchDialog() {
  const devices = state.devices.filter(device => state.selectedIds.has(device.id));
  if (!devices.length) { showError("请先在设备列表勾选目标设备。", "没有选中设备"); return; }
  const connected = devices.filter(device => workspaceForId(device.id)?.session?.session_id);
  $("batch-summary").textContent = `已选择 ${devices.length} 台设备，其中 ${connected.length} 台已连接。批量执行只作用于已连接会话；高风险命令仍会要求确认。`;
  $("batch-command-input").value = "";
  $("batch-results").hidden = true;
  $("batch-results").textContent = "";
  $("batch-run").disabled = false;
  $("batch-dialog").showModal();
  $("batch-command-input").focus();
}
function batchResultRows(result) {
  if (Array.isArray(result?.results)) return result.results;
  if (Array.isArray(result?.devices)) return result.devices;
  if (Array.isArray(result)) return result;
  return [];
}
function unwrapBatchRow(row) {
  const nested = row && row.result && typeof row.result === "object" ? row.result : {};
  return { ...(row || {}), ...nested, device_id: row?.device_id || row?.target_id || row?.id || nested.device_id };
}
function appendBatchResult(row, command) {
  const normalized = unwrapBatchRow(row);
  const deviceId = normalized.device_id;
  const workspace = workspaceForId(deviceId);
  if (!workspace?.renderer) return;
  workspace.renderer.appendCommand(`[批量] ${command}`, false);
  if (normalized.stdout) workspace.renderer.appendLog(normalized.stdout, "output");
  if (normalized.stderr) workspace.renderer.appendLog(normalized.stderr, "err");
  if (normalized.error) workspace.renderer.appendLog(normalized.error, "err");
  if (normalized.needs_privilege) workspace.renderer.appendLog("需要先激活管理员权限。", "err");
  if (normalized.needs_confirmation) workspace.renderer.appendLog("等待高风险命令确认。", "err");
  if (normalized.exit_code != null && Number(normalized.exit_code) !== 0) workspace.renderer.appendLog(`退出码：${normalized.exit_code}`, "err");
}
function formatBatchResults(result, devices) {
  const rows = batchResultRows(result);
  if (!rows.length && result?.error) return String(result.error);
  const names = new Map(devices.map(device => [device.id, device.name || device.id]));
  return rows.map(row => {
    const normalized = unwrapBatchRow(row);
    const id = normalized.device_id || "未知设备";
    const head = `[${names.get(id) || id}]`;
    const body = [normalized.stdout, normalized.stderr, normalized.error, normalized.needs_privilege ? "需要管理员权限" : "", normalized.needs_confirmation ? "等待确认" : ""].filter(Boolean).join("\n").trim();
    const status = normalized.status ? ` ${normalized.status}` : "";
    const code = normalized.exit_code == null ? "" : ` (退出码 ${normalized.exit_code})`;
    return `${head}${status}${code}${body ? `\n${body}` : ""}`;
  }).join("\n\n") || "没有返回结果。";
}
async function runBatchCommand(event) {
  event.preventDefault();
  const command = $("batch-command-input").value.trim();
  if (!command) return;
  const devices = state.devices.filter(device => state.selectedIds.has(device.id));
  const timeout = Math.max(1, Math.min(3600, Number($("batch-timeout").value || 60)));
  const asAdmin = Boolean($("batch-admin").checked);
  const connected = devices.filter(device => workspaceForId(device.id)?.session?.session_id);
  if (!connected.length) { showError("所选设备中没有已连接会话，请先点击“连接所选”。", "无法批量执行"); return; }
  const resultsBox = $("batch-results");
  const runButton = $("batch-run");
  runButton.disabled = true;
  resultsBox.hidden = false;
  resultsBox.textContent = "正在执行…";
  // Freeze the connected target snapshot for this run.  The backend accepts explicit IDs
  // with use_selection=false; this prevents a late checkbox click from changing targets
  // while commands are already in flight.
  const args = {
    // Pass the exact live session snapshot, rather than only profile IDs.  If a device is
    // reconnected or the checkboxes change while this command is in flight, the batch still
    // cannot jump to a different session or silently add a new target.
    use_selection: false,
    session_ids: connected.map(device => workspaceForId(device.id).session.session_id),
    command, timeout, as_admin: asAdmin, approved: false,
  };
  let result = null;
  try {
    try {
      result = await call("remote_exec_batch", args);
    } catch (error) {
      if (!/unknown|not found|未找到|不存在|unsupported|不支持|工具调用失败/i.test(error.message || String(error))) throw error;
      result = null;
    }
    if (result?.needs_confirmation) {
      const names = connected.map(device => device.name || device.id).join("、");
      if (!await askConfirm(`批量命令可能改变或删除远程设备：\n\n${result.reason || "高风险命令"}\n\n目标：${names}\n\n命令：${command}\n\n确认对所有目标继续执行吗？`, "确认批量命令")) { resultsBox.textContent = "已取消。"; return; }
      result = await call("remote_exec_batch", { ...args, approved: true });
    }
    // Compatibility fallback for an older backend.  It intentionally uses session IDs
    // only and never copies passwords, proxy tokens, or other profile secrets.
    if (!result) {
      const rows = [];
      for (const device of connected) {
        const workspace = workspaceForId(device.id);
        let row = { device_id: device.id };
        try {
          const one = await call("remote_exec", { session_id: workspace.session.session_id, command, cwd: workspace.cwd, timeout, as_admin: asAdmin, approved: false });
          if (one?.needs_confirmation) {
            row = { ...one, device_id: device.id };
          } else row = { ...one, device_id: device.id };
        } catch (error) { row = { device_id: device.id, error: error.message || String(error), exit_code: -1 }; }
        rows.push(row);
      }
      const pending = rows.filter(row => row.needs_confirmation);
      if (pending.length) {
        const names = pending.map(row => devices.find(device => device.id === row.device_id)?.name || row.device_id).join("、");
        if (await askConfirm(`以下设备需要高风险命令确认：${names}\n\n命令：${command}\n\n确认继续吗？`, "确认批量命令")) {
          for (const row of pending) {
            const workspace = workspaceForId(row.device_id);
            try { Object.assign(row, await call("remote_exec", { session_id: workspace.session.session_id, command, cwd: workspace.cwd, timeout, as_admin: asAdmin, approved: true })); } catch (error) { row.error = error.message || String(error); row.exit_code = -1; }
          }
        } else pending.forEach(row => { row.error = "用户取消确认"; row.exit_code = -1; });
      }
      result = { results: rows };
    }
    for (const row of batchResultRows(result)) appendBatchResult(row, command);
    resultsBox.textContent = formatBatchResults(result, connected);
  } catch (error) {
    resultsBox.hidden = false;
    resultsBox.textContent = `执行失败：${error.message || error}`;
    showError(error.message || error, "批量命令失败");
  } finally { runButton.disabled = false; }
}

export { connectSelectedDevices, openBatchDialog, runBatchCommand };
