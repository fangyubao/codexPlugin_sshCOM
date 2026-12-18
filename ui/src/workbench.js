import { inventory } from "./hardware-tree.js";
import { settingsPage } from "./settings-page.js";
import { $, state } from "./state.js";
import { call } from "./api/client.js";
import { askConfirm } from "./dialogs.js";
import { uploadProject } from "./drop-upload.js";

const pages = {monitor:"实时监控",hardware:"外设与驱动",environment:"开发环境",variables:"环境变量",deploy:"编译部署"};
const labels = {cpu:"CPU",ram:"内存",disk:"系统盘",rx:"下载",tx:"上传",uptime:"运行时间"};
const templates = {
  "C · GCC":["gcc main.c -o app","./app"],
  "C++ · G++":["g++ main.cpp -o app","./app"],
  CMake:["cmake -S . -B build && cmake --build build","./build/app"],
  Make:["make",""],
  Python:["python3 -m compileall -q .","python3 main.py"],
  "Node.js":["npm run build","npm test"],
  "自定义":["",""]
};
const sessions = new WeakMap();
let active;
function el(parent, tag, text="", cls="") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = cls;
  parent.append(node);
  return node;
}
function format(k,v) {
  if (k==="uptime") return Math.floor(v/3600)+" h "+Math.floor(v/60%60)+" min";
  if (k==="tx" || k==="rx") return (v/1024).toFixed(1)+" KiB/s";
  return ["cpu","ram","disk"].includes(k) ? v+"%" : v;
}
function monitor(body, values, model) {
  body.replaceChildren();
  const tiles = el(body,"div","","tiles");
  for (const [key,val] of Object.entries(values)) {
    const tile = el(tiles,"div",labels[key] || key,"tile");
    el(tile,"strong",format(key,val));
    if (["cpu","ram","disk"].includes(key)) {
      const bar = el(tile,"progress");
      bar.max=100; bar.value=val;
    }
  }
  if (!tiles.children.length) el(body,"p","暂无可用指标，请检查远端权限。","note");
  if (values.cpu != null) {
    model.history.push(values.cpu);
    if (model.history.length>60) model.history.shift();
    el(body,"p","CPU · 最近 "+model.history.length+" 次采样","note");
    const graph=el(body,"div","","bench-graph");
    for (const v of model.history) {
      const point=el(graph,"i");
      point.style.height=Math.max(2,Math.min(100,v))+"%";
      point.title=v+"%";
    }
  }
}
function controls(body, ctx, model) {
  const {id,view,name}=ctx;
  const env=view==="environment";
  const form=el(body,"div");
  const field=(title,value="",tag="input")=>{
    const label=el(form,"label",title);
    const input=el(label,tag);
    input.value=value;
    return input;
  };
  const tools=model.tools;
  let folder,dir,build,run,admin;
  if (env) {
    const sets = {"C / C++":["gcc","g++","make","cmake","git"],Python:["python3","pip3"],"Node.js":["node","npm"],Docker:["docker"]};
    const picker=field("环境模板","","select");
    for (const label in sets) picker.add(new Option(label,label));
    const help=el(form,"p","","note");
    build=field("安装命令 · 仅在确认后执行");
    const manager=["apt-get","dnf","apk","pacman","brew"].find(m=>tools[m]);
    admin=field("使用已激活的管理员权限");
    admin.type="checkbox";
    picker.onchange=()=>{
      const missing=sets[picker.value].filter(t=>!tools[t]);
      help.textContent=missing.length ? "未检测到 "+missing.join("、")+" · 请核对包名及软件源" : "已检测到全部命令";
      const packages=missing.map(t=>({
        "g++":manager==="dnf"?"gcc-c++":manager==="pacman"?"gcc":"g++",
        pip3:manager==="pacman"?"python-pip":manager==="apk"?"py3-pip":"python3-pip",
        node:"nodejs",docker:manager==="apt-get"?"docker.io":"docker"
      }[t]||t));
      const prefix={"apt-get":"apt-get install -y",dnf:"dnf install -y",apk:"apk add",pacman:"pacman -S --needed --noconfirm",brew:"brew install"}[manager];
      build.value=missing.length && prefix && manager!=="brew" ? prefix+" "+[...new Set(packages)].join(" ") : "";
      build.placeholder="请填写适合此系统的安装命令";
    };
    picker.onchange();
  } else {
    const picker=field("构建模板","","select");
    for (const label in templates) picker.add(new Option(label,label));
    picker.value=model.template || (tools.gcc?"C · GCC":"自定义");
    dir=field("远程项目目录 · 选择本地文件夹时作为上传父目录",model.dir || state.cwd || "");
    folder=field("可选 · 选择本地源码文件夹，每次上传到新目录");
    folder.type="file"; folder.webkitdirectory=true;
    folder.disabled=model.system==="Windows" || state.session.sftp_available===false;
    build=field("编译命令",model.build ?? templates[picker.value][0]);
    run=field("运行命令 · 留空仅编译",model.run ?? templates[picker.value][1]);
    const save=()=>Object.assign(model,{template:picker.value,dir:dir.value,build:build.value,run:run.value});
    picker.onchange=()=>{[build.value,run.value]=templates[picker.value];save();};
    for (const f of [dir,build,run]) f.oninput=save;
    el(form,"p","上传所选目录内的全部文件，请先移除密钥等私密文件。每步限时 100 秒。","note");
  }
  const go=el(form,"button",env?"安装并复检":"部署并执行","primary");
  const output=el(body,"pre",model.logs[view] || "等待操作");
  go.disabled=!!model.busy;
  const report=text=>{
    model.logs[view]=text.slice(-32000);
    if (active?.id===id && active.view===view) active.output.textContent=model.logs[view];
  };
  ctx.output=output; ctx.go=go;
  go.onclick=async()=>{
    if (model.busy || active!==ctx) return;
    const files=Array.from(folder?.files||[]);
    const parent=dir?.value.trim()||"";
    const child="rda-"+Date.now();
    const path=files.length?parent.replace(/\/$/,"")+"/"+child:parent;
    const commands=[build.value.trim(),run?.value.trim()].filter(Boolean);
    const elevated=!!admin?.checked;
    if (!commands.length || (!env && !parent)) return report("请先填写目录和命令。");
    if (files.length && !parent.startsWith("/")) return report("请指定绝对路径作为上传父目录。");
    const plan=[name,files.length?"上传 "+files.length+" 个文件":"",path,elevated?"管理员权限":"当前 SSH 账号权限",...commands].filter(Boolean).join("\n");
    if (!await askConfirm(plan,env?"确认修改开发环境":"确认编译部署") || active!==ctx || model.busy) return;
    go.disabled=model.busy=true;
    let log=plan+"\n";
    report(log);
    try {
      if (files.length) await uploadProject(files,parent,child);
      for (const command of commands) {
        if (active?.id!==id) throw new Error("目标已切换，停止后续步骤");
        report(log+="\n$ "+command+"\n");
        const win=model.system==="Windows";
        const script=win && path ? "powershell.exe -NoProfile -EncodedCommand "+encodePS("Set-Location -ErrorAction Stop -LiteralPath '"+path.replaceAll("'","''")+"'\n"+command+"\nif (!$?) {exit 1}") : command;
        const r=await call("remote_exec",{session_id:id,command:script,...(path&&!win?{cwd:path}:{}),timeout:100,approved:true,as_admin:elevated});
        report(log+=[r.stdout,r.stderr,r.reason,"退出码 "+(r.exit_code??"未知")].filter(Boolean).join("\n"));
        if (r.exit_code!==0) throw new Error("执行失败，已停止后续步骤");
      }
      report(log+="\n完成");
      if (env && active===ctx) ctx.refresh();
    } catch(e) { report(log+"\n"+e.message); }
    finally { model.busy=false; if (active?.id===id && active.go) active.go.disabled=false; }
  };
  if (env) for (const [tool,path] of Object.entries(tools)) el(body,"div",tool+" · "+(path||"未检测到"),"item"+(path?" ok":""));
}
function encodePS(text) {
  let bytes="";
  for(let i=0;i<text.length;i++) bytes+=String.fromCharCode(text.charCodeAt(i)&255,text.charCodeAt(i)>>8);
  return btoa(bytes);
}
export function renderBench() {
  const root=$("bench"), session=state.session;
  const id=session?.kind==="ssh"?session.session_id:null;
  const view=state.view, title=pages[view];
  if (active && active.id===id && active.view===view && active.token===state.shellToken) return;
  if (active) clearTimeout(active.timer);
  const ctx=active={id,view,name:state.active?.name+" · "+(state.active?.username?state.active.username+"@":"")+(state.active?.host||"")};
  ctx.token=state.shellToken;
  const shares=$("shares");
  shares.hidden=!id || view!=="files";
  shares.replaceChildren();
  if (!shares.hidden) settingsPage(shares,ctx,()=>active===ctx);
  root.hidden=!id || !title;
  root.replaceChildren();
  $("bench-summary").textContent="";
  if (!id) return;
  const key=state.activeWorkspace || session;
  const old=sessions.get(key);
  const model=old?.id===id ? old : {id,history:[],logs:{}};
  sessions.set(key,model);
  const bar=el(root,"div","","bar");
  el(bar,"h3",title);
  const refresh=el(bar,"button","刷新");
  const info=el(root,"div","正在检测…","note");
  const body=el(root,"div");
  async function query(page) {
    return call("remote_workbench",{session_id:id,page});
  }
  ctx.refresh=async()=>{
    if (!title || active!==ctx || refresh.disabled) return;
    refresh.disabled=true;
    try {
      if (view==="variables") {
        info.textContent=ctx.name;
        await settingsPage(body,ctx,()=>active===ctx);
        return;
      }
      const r=await query(view==="deploy"?"environment":view);
      if (ctx!==active) return;
      model.system=r.system;
      info.textContent=ctx.name+" · "+r.system+" · "+new Date().toLocaleTimeString();
      if (view==="hardware") inventory(body,r.lines);
      else if (view==="monitor") draw(r);
      else { body.replaceChildren(); model.tools=r.tools; controls(body,ctx,model); }
    } catch(e) { if (active===ctx) info.textContent=e.message; }
    finally { refresh.disabled=false; }
  };
  function draw(r) {
    const v=r.values;
    if (!v) return;
    $("bench-summary").textContent=["cpu","ram","disk"].filter(k=>v[k]!=null).map(k=>labels[k]+" "+format(k,v[k])).join(" · ");
    if (view==="monitor") monitor(body,v,model);
  }
  async function tick() {
    if (active!==ctx) return;
    if (!document.hidden) {
      if (view==="monitor") await ctx.refresh();
      else try {
        const r=await query("monitor");
        if (active===ctx) draw(r);
      } catch { if (active===ctx) $("bench-summary").textContent=""; }
    }
    if (active===ctx) ctx.timer=setTimeout(tick,view==="monitor"?2500:10000);
  }
  refresh.onclick=ctx.refresh;
  if (view!=="monitor") ctx.refresh();
  ctx.timer=setTimeout(tick,view==="monitor"?0:1800);
}
