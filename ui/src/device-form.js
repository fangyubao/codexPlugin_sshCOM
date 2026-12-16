import { $, state } from "./state.js";
import { askConfirm, maskPasswords, resetCredentialForm, setPendingCredentials, showError } from "./dialogs.js";
import { closeDrawer } from "./layout.js";
import { call } from "./api/client.js";
import { connect, selectDevice } from "./connection.js";
import { refreshDevices } from "./devices.js";

const profileFields = {
  ssh: ["host", "port", "username", "admin_username", "workspace"],
  serial: ["serial_port", "baud_rate", "data_bits", "parity"],
  adb: ["adb_serial"],
};
const numericFields = new Set(["port", "baud_rate", "data_bits"]);
let editing = null;
let saving = false;
let savedTimer;

function showDialog(kind = "ssh", device = null) {
  if ($("device-dialog").open || saving) return;
  $("device-saved").hidden = true;
  if (!device) closeDrawer();
  state.firstRunPrompted = true;
  const form = $("device-form");
  resetCredentialForm(form);
  editing = device ? { ...device } : null;
  const workspace = device && state.workspaces.get(device.id);
  const live = device && (device.status?.connected || workspace?.session || workspace?.connecting);
  $("device-title").textContent = device ? "编辑设备" : "新建设备";
  $("device-save").textContent = device ? "保存修改" : "保存";
  $("device-close").setAttribute("aria-label", device ? "关闭编辑设备窗口" : "关闭添加设备窗口");
  $("edit-connected").hidden = !live;
  $("edit-password-note").hidden = !device;
  form.elements.kind.disabled = Boolean(device);
  form.elements.kind.value = kind;
  toggleKind();
  for (const key of ["password", "admin_password"]) {
    const saved = Boolean(device?.[key + "_ref"]);
    form.elements[key].placeholder = saved ? "留空保留原密码" : "";
    form.elements[key === "password" ? "remember_password" : "remember_admin"].checked = saved;
  }
  if (device) {
    form.elements.name.value = device.name;
    for (const key of profileFields[kind]) {
      if (device[key] != null) form.elements[key].value = device[key];
      if (live && key !== "workspace") form.elements[key].disabled = true;
    }
    if (live && kind === "adb") $("usb-refresh").disabled = $("usb-devices").disabled = true;
  }
  $("device-dialog").showModal();
  $("device-dialog").scrollTop = 0;
  form.elements.name.focus();
}
let usbScanId = 0;
function toggleKind() {
  const kind = $("device-form").elements.kind.value;
  for (const key of ["ssh", "serial", "adb"]) {
    const group = $(key + "-fields");
    group.hidden = key !== kind;
    for (const input of group.querySelectorAll("input, select")) input.disabled = group.hidden;
  }
  usbScanId++;
  $("usb-refresh").disabled = false;
  $("usb-status").textContent = "";
  $("usb-devices").replaceChildren(new Option("检测后选择设备", ""));
}
$("usb-refresh").onclick = async () => {
  const scan = ++usbScanId;
  const status = $("usb-status"), list = $("usb-devices");
  $("usb-refresh").disabled = true;
  list.replaceChildren(new Option("选择设备或手动填写", ""));
  status.textContent = "正在检测 USB 设备…";
  try {
    const result = await call("remote_list_usb_devices");
    if (scan !== usbScanId || !$("device-dialog").open) return;
    const devices = result.devices || [];
    const notes = devices.length ? [] : ["未检测到 USB ADB 设备。"];
    for (const row of devices) {
      const label = [row.model, row.serial, row.state].filter(Boolean).join(" · ");
      const option = new Option(label, row.serial);
      option.disabled = row.state !== "device";
      list.add(option);
      if (option.disabled) notes.push(label + (row.state === "unauthorized" ? "，请在开发板上允许 USB 调试" : ""));
    }
    status.textContent = [...notes, ...(result.rockchip || []), ...(result.notes || [])].join("\n");
  } catch (error) {
    if (scan === usbScanId) status.textContent = error.message;
  } finally {
    if (scan === usbScanId) $("usb-refresh").disabled = false;
  }
};
$("usb-devices").onchange = event => { $("device-form").elements.adb_serial.value = event.target.value; };
$("device-form").elements.adb_serial.oninput = () => { $("usb-devices").value = ""; };
async function updateDevice(existing, data) {
  const { id, kind } = existing;
  const device = { id, name:data.name };
  for (const key of profileFields[kind]) {
    if (!(key in data)) continue; // Online connection fields are locked.
    const original = existing[key] ?? $("device-form").elements[key].defaultValue ?? "";
    if (data[key] === String(original)) continue;
    device[key] = numericFields.has(key) ? Number(data[key]) : data[key].trim();
  }
  const changedHost = ["host", "port", "username"].some(key => key in device);
  if (changedHost && (existing.password_ref || existing.admin_password_ref || existing.private_key_path)) {
    if (!await askConfirm("连接地址或登录账号已更改。未替换的已保存凭据将用于新目标，请确认该目标可信。", "确认更改 SSH 连接")) return;
  }
  const args = { device, expected_updated_at:existing.updated_at };
  if (data.password && data.remember_password) args.password = data.password;
  if (data.admin_password && data.remember_admin) args.admin_password = data.admin_password;
  const result = await call("remote_update_device", args);
  if (result?.device?.id !== id) throw new Error("服务未确认更新设备，请检查插件版本。");
  setPendingCredentials(id, {
    password: data.password ? (args.password ? null : data.password) : changedHost ? null : undefined,
    adminPassword: data.admin_password ? (args.admin_password ? null : data.admin_password)
      : changedHost || "admin_username" in device ? null : undefined,
  });
  $("device-dialog").close();
  await refreshDevices();
  const notice = $("device-saved");
  notice.textContent = (data.password && !args.password) || (data.admin_password && !args.admin_password)
    ? "配置已保存，未勾选记住的密码仅使用一次"
    : args.password || args.admin_password ? "已保存修改，新密码将在下次认证时使用" : "设备配置已更新";
  notice.hidden = false;
  clearTimeout(savedTimer);
  savedTimer = setTimeout(() => { notice.hidden = true; }, 3500);
}

async function createDevice(data) {
  const id = crypto.randomUUID();
  const rememberPassword = data.remember_password === "on";
  const rememberAdmin = data.remember_admin === "on";
  const device = {
    id, name: data.name, kind: data.kind, host: data.host, port: Number(data.port || 22), username: data.username,
    auth_method: data.password && rememberPassword ? "password" : "agent",
    password_ref: data.password && rememberPassword ? `${id}:password` : null,
    privilege_mode: data.admin_password ? "sudo" : "none",
    admin_username: data.admin_username || null,
    admin_password_ref: data.admin_password && rememberAdmin ? `${id}:admin-password` : null,
    workspace: data.workspace || "~", serial_port: data.serial_port, adb_serial: data.adb_serial, baud_rate: Number(data.baud_rate || 115200),
    data_bits: Number(data.data_bits || 8), parity: data.parity || "N"
  };
  if (data.password && rememberPassword) await call("remote_store_credential", { credential_ref: `${id}:password`, secret: data.password, kind: "password" });
  if (data.admin_password && rememberAdmin) await call("remote_store_credential", { credential_ref: `${id}:admin-password`, secret: data.admin_password, kind: "admin-password" });
  await call("remote_upsert_device", { device });
  setPendingCredentials(id, {
    password: data.password && !rememberPassword ? data.password : null,
    adminPassword: data.admin_password && !rememberAdmin ? data.admin_password : null,
  });
  $("device-dialog").close();
  setSaving(false);
  await refreshDevices();
  const saved = state.devices.find(item => item.id === id);
  const shouldConnect = data.kind !== "ssh" || Boolean(data.password);
  if (saved) {
    await selectDevice(saved);
    if (shouldConnect && state.active?.id === id && !state.session) await connect();
  }
}

function setSaving(value) {
  saving = value;
  for (const id of ["device-save", "device-close", "device-cancel"]) $(id).disabled = value;
}
$("device-dialog").oncancel = event => { if (saving) event.preventDefault(); };
$("device-dialog").addEventListener("close", () => { if (!$("device-dialog").open) editing = null; });
async function saveDevice(event) {
  event.preventDefault();
  if (saving) return;
  const form = event.target;
  const data = Object.fromEntries(new FormData(form).entries());
  data.name = data.name.trim();
  if (!data.name) return showError("请填写设备名称。");
  if (data.name !== editing?.name && state.devices.some(item => item.id !== editing?.id && item.name === data.name)) {
    return showError("已有同名设备。请换一个名称，或点击设备旁的铅笔编辑原配置。");
  }
  setSaving(true);
  maskPasswords(form);
  try {
    if (editing) await updateDevice(editing, data);
    else await createDevice(data);
  } catch (error) {
    showError(error.message, "保存设备失败");
  } finally {
    setSaving(false);
  }
}

export { saveDevice, showDialog, toggleKind };
