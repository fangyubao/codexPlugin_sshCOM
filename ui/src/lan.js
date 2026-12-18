import { $, state } from "./state.js";
import { call } from "./api/client.js";

export function initLan(showDialog) {
  const dialog = $("lan-dialog"), filter = $("lan-filter"), refresh = $("lan-refresh");
  const list = $("lan-results"), status = $("lan-count");
  let rows = [], request = 0;
  const adapter = $("lan-interface"), auto = $("lan-auto");
  let timer, seen, known;
  function schedule() {
    clearTimeout(timer);
    if (dialog.open && auto.checked && !refresh.disabled) timer = setTimeout(load, 15000);
  }
  function render() {
    list.replaceChildren();
    const query = filter.value.trim().toLowerCase();
    for (const {ip, mac="", hostname="", sources=[], fresh, moved} of rows) {
      const names = state.devices.filter(d => d.kind === "ssh" && d.host === ip).map(d => d.name).join("、");
      if (![ip, mac, names, hostname].some(value => value.toLowerCase().includes(query))) continue;
      const button = document.createElement("button");
      button.type = "button";
      const detail = document.createElement("small");
      detail.textContent = [hostname,mac,names && "已保存 " + names,moved && "同 MAC 上次为 " + moved].filter(Boolean).join(" · ");
      if (fresh) button.classList.add("lan-new");
      button.append((fresh ? "新发现 · " : "") + ip + " · " + (sources.join(" / ") || "仅缓存"), detail);
      button.title = "填入 SSH 主机地址";
      button.onclick = () => {
        dialog.close();
        if (!$("device-dialog").open) showDialog("ssh");
        const fields = $("device-form").elements;
        if (fields.host.value !== ip) {
          fields.password.value = fields.admin_password.value = "";
          fields.remember_password.checked = fields.remember_admin.checked = false;
        }
        fields.host.value = ip;
        if (!fields.name.value.trim()) fields.name.value = ip;
        fields.username.focus();
      };
      list.append(button);
    }
    status.textContent = !rows.length ? "暂无设备" : list.childElementCount ?
      "本轮响应 " + rows.filter(r => r.sources?.length).length + " · 新发现 " + rows.filter(r => r.fresh).length + " · 显示 " + list.childElementCount + " 条" : "没有匹配的设备";
  }
  async function load() {
    const id = ++request;
    clearTimeout(timer);
    adapter.disabled = refresh.disabled = true;
    status.textContent = "正在搜索局域网…";
    $("lan-warning").textContent = "";
    try {
      const result = await call("remote_lan_neighbors", adapter.value ? {interface:adapter.value} : {});
      if (request !== id) return;
      adapter.replaceChildren(...(result.interfaces || []).map(i => new Option(i.name + " · " + i.ip, i.ip)));
      if (result.selected) adapter.value = result.selected;
      $("lan-warning").textContent = result.warning || "";
      rows = result.neighbors || [];
      const first = !seen;
      seen ||= new Set();
      known ||= new Map();
      for (const row of rows) {
        row.fresh = !first && !!row.sources?.length && !seen.has(row.ip);
        if (row.sources?.length) seen.add(row.ip);
        if (row.mac && row.sources?.length) {
          const previous = known.get(row.mac);
          row.moved = previous !== row.ip && previous;
          known.set(row.mac, row.ip);
        }
      }
      rows.sort((a,b) => Number(b.fresh) - Number(a.fresh));
      render();
    } catch (error) {
      if (id === request) {
        rows = [];
        list.replaceChildren();
        status.textContent = error.message || "读取失败，请刷新重试";
      }
    } finally {
      if (id === request) {
        refresh.disabled = false;
        adapter.disabled = !adapter.options.length;
        schedule();
      }
    }
  }
  function reset() {
    seen = known = null;
    rows = [];
    list.replaceChildren();
    filter.value = "";
    load();
  }
  adapter.onchange = reset;
  auto.onchange = schedule;
  dialog.onclose = () => { ++request; clearTimeout(timer); };
  $("lan-open").onclick = $("lan-pick").onclick = () => {
    filter.value = "";
    dialog.showModal();
    reset();
  };
  $("lan-close").onclick = () => dialog.close();
  refresh.onclick = load;
  filter.oninput = render;
}
