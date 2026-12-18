import { $, state, text } from "./state.js";

function waitForDialog(dialog, prepare) {
  return new Promise(resolve => {
    // Escape leaves the previous returnValue intact unless we clear it on each open.
    dialog.returnValue = "cancel";
    const finish = () => { dialog.removeEventListener("close", finish); resolve(dialog.returnValue || "cancel"); };
    dialog.addEventListener("close", finish, { once: true });
    prepare();
    if (!dialog.open) dialog.showModal();
  });
}
function askConfirm(message, title = "需要确认") {
  return waitForDialog($("confirm-dialog"), () => {
    $("confirm-title").textContent = title;
    $("confirm-text").textContent = message;
    $("confirm-ok").focus();
  }).then(value => value === "default");
}
function showError(message, title = "操作失败") {
  const dialog = $("error-dialog");
  $("error-title").textContent = title;
  $("error-text").textContent = text(message || "未知错误");
  if (!dialog.open) dialog.showModal();
}
function setPasswordVisible(button, visible) {
  const input = $(button.getAttribute("aria-controls"));
  input.type = visible ? "text" : "password";
  button.textContent = visible ? "隐藏" : "显示";
  button.setAttribute("aria-label", button.textContent + button.dataset.secretLabel);
}
function maskPasswords(form) {
  for (const button of form.querySelectorAll("[data-secret-label]")) setPasswordVisible(button, false);
}
function resetCredentialForm(form) {
  maskPasswords(form);
  form.reset();
}
for (const button of document.querySelectorAll("[data-secret-label]")) {
  setPasswordVisible(button, false);
  button.onclick = () => setPasswordVisible(button, $(button.getAttribute("aria-controls")).type === "password");
}
async function askSecret(title, note, allowRemember = true, remembered = false) {
  const form = $("secret-form");
  const value = await waitForDialog($("secret-dialog"), () => {
    resetCredentialForm(form);
    $("secret-title").textContent = title;
    $("secret-note").textContent = note || "密码只会发送给本地连接服务。";
    $("secret-remember-row").hidden = !allowRemember;
    $("secret-remember").checked = allowRemember && remembered;
  });
  const credentials = value === "default" ? { secret: $("secret-input").value, remember: allowRemember && $("secret-remember").checked } : null;
  resetCredentialForm(form);
  return credentials;
}
function authFailure(error) { return /auth|authentication|password|密码|permission denied/i.test(error?.message || String(error)); }
function hostKeyFailure(error) { return /host key|known_hosts|指纹|信任/i.test(error?.message || String(error)); }
function pendingCredentialsFor(deviceId) {
  if (!deviceId) return null;
  const value = state.pendingCredentials.get(deviceId);
  return value && typeof value === "object" ? value : null;
}
function setPendingCredentials(deviceId, values = {}) {
  if (!deviceId) return;
  const current = pendingCredentialsFor(deviceId) || {};
  const next = { ...current };
  for (const key of ["password", "adminPassword"]) {
    if (values[key] !== undefined) {
      if (values[key]) next[key] = String(values[key]);
      else delete next[key];
    }
  }
  if (Object.keys(next).length) state.pendingCredentials.set(deviceId, next);
  else state.pendingCredentials.delete(deviceId);
}
function clearPendingCredential(deviceId, key) {
  if (!deviceId) return;
  if (!key) { state.pendingCredentials.delete(deviceId); return; }
  setPendingCredentials(deviceId, { [key]: null });
}

export { askConfirm, askSecret, authFailure, clearPendingCredential, hostKeyFailure, maskPasswords, pendingCredentialsFor, resetCredentialForm, setPendingCredentials, showError };
