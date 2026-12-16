import { state, text } from "../state.js";

function demoCall(name, args) {
  if (name === "remote_update_device") {
    const item = state.devices.find(device => device.id === args.device.id);
    if (!item) throw new Error("设备已删除");
    return { device: Object.assign(item, args.device) };
  }
  if (name === "remote_list_devices") return { devices: state.devices.length ? state.devices : [{ id:"demo-board", name:"Demo ARM Board", kind:"ssh", host:"board.example", port:22, username:"developer", status:{connected:false} }] };
  if (name === "remote_connect") {
    const device = state.devices.find(item => item.id === args.device_id);
    return { session_id:`demo-session-${args.device_id}`, device_id:args.device_id, kind:device?.kind || "ssh", connected:true, cwd:"/home/developer", sftp_available:device?.kind !== "serial" };
  }
  if (name === "remote_list_files") return { path:args.path || "/home/developer", entries:[{name:"project",path:"/home/developer/project",type:"directory",size:0},{name:"README.md",path:"/home/developer/README.md",type:"file",size:512}] };
  if (name === "remote_open_shell") return { shell_open:true };
  if (name === "remote_shell_read") return { output:"" };
  if (name === "remote_shell_write") return { bytes_written:text(args.data).length };
  if (name === "remote_remove_device") return { device_id:args.device_id, removed:true };
  if (name === "remote_set_target_selection") return { device_ids:[...(args.device_ids || [])], active_device_id:args.active_device_id || null };
  if (name === "remote_get_target_selection") return { device_ids:[...state.selectedIds], active_device_id:state.active?.id || null };
  if (name === "remote_exec_batch") return { results:[...state.selectedIds].map(device_id => ({ device_id, exit_code:0, stdout:`demo batch: ${args.command}\n`, stderr:"" })) };
  if (name === "remote_proxy_status") return state.proxy.active ? { ...state.proxy, running:true, status:"running" } : { active:false, running:false, status:"stopped", proxy_id:null };
  if (name === "remote_proxy_start") {
    const port = Number(args.listen_port || args.local_port || 1080);
    const host = args.listen_host || "127.0.0.1";
    const endpoint = `socks5h://rda:example-token@${host}:${port}`;
    return { active:true, running:true, status:"running", proxy_id:"demo-proxy", listen_host:host, port, local_port:port, mode:"socks5", protocol:"socks5", endpoint, export_command:`export ALL_PROXY=${endpoint}`, token:"example-token" };
  }
  if (name === "remote_proxy_stop") return { active:false, running:false, status:"stopped", proxy_id:args.proxy_id || "demo-proxy" };
  if (name === "remote_change_directory") return { cwd:args.path };
  if (name === "remote_download") return { content_base64:btoa("demo file\n"), filename:"README.md", bytes:10 };
  return { ok:true };
}

export { demoCall };
