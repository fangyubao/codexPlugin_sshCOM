import { state } from "./state.js";
import { call } from "./api/client.js";
import { askConfirm } from "./dialogs.js";

function node(parent,tag,text="",cls="") {
  const e=document.createElement(tag);
  e.className=cls; e.textContent=text; parent.append(e); return e;
}
function input(parent,hint,value=""){
  const e=node(parent,"input");
  e.placeholder=hint; e.setAttribute("aria-label",hint);
  e.autocomplete="off"; e.spellcheck=false; e.value=value; return e;
}
function suggest(field,load) {
  const list=node(field.parentNode,"div","","suggestions");
  let generation=0, timer, index=-1;
  const clear=()=>{generation++; clearTimeout(timer);list.replaceChildren();index=-1;};
  const update=()=>{
    clear();
    const id=generation;
    timer=setTimeout(async()=>{
      try {
        const options=await load(field.value);
        if (id!==generation || !field.isConnected) return;
        for (const value of options.slice(0,30)){
          const b=node(list,"button",value);
          b.tabIndex=-1;
          b.onmousedown=e=>e.preventDefault();
          b.onclick=()=>{field.value=value;clear();field.focus();field.dispatchEvent(new Event("input"));};
        }
      } catch { if(id===generation) clear(); }
    },180);
  };
  field.addEventListener("input",update);
  field.onfocus=update;
  field.onblur=clear;
  field.onkeydown=e=>{
    if(e.key==="Escape"){clear();return;}
    const buttons=list.children;
    if(!buttons.length) return;
    if(e.key==="Tab" || e.key==="Enter"){
      if(e.shiftKey) return;
      e.preventDefault();buttons[Math.max(0,index)].click();
    } else if(["ArrowDown","ArrowUp"].includes(e.key)){
      e.preventDefault();
      buttons[index]?.classList.remove("selected");
      index=(index+(e.key==="ArrowDown"?1:-1)+buttons.length)%buttons.length;
      buttons[index].classList.add("selected");
      buttons[index].scrollIntoView({block:"nearest"});
    }
  };
}
export async function settingsPage(root,ctx,live) {
  root.replaceChildren();
  const box=node(root,"div","","settings-box");
  const status=node(box,"p","读取中…","note");
  const body=node(box,"div");
  const valid=()=>live() && box.isConnected;
  const api=async(action,args={})=>{
    if(!valid()) throw new Error("设备已切换");
    const r=await call("remote_workspace_settings",{action,session_id:ctx.id,panel_token:ctx.token,...args});
    if(!valid()) throw new Error("设备已切换");
    return r;
  };
  const button=(parent,label,handler,cls="")=>{
    const b=node(parent,"button",label,cls);
    b.onclick=async()=>{
      b.disabled=true;
      try { await handler(); } catch(e) {status.textContent=e.message;}
      finally {b.disabled=false;}
    };
    return b;
  };
  const paths=async value=>(await api("complete",{value})).options || [];
  let timer;
  function render(items=[],message=""){
    clearTimeout(timer);
    const labels=new Map();
    status.textContent=message;
    body.replaceChildren();
    const bar=node(body,"div","","share-actions");
    node(bar,"b","共享文件夹 · "+items.length);
    button(bar,"＋ 绑定",()=>edit(),"primary");
    if(!items.length) node(body,"p","绑定本机与远端目录，按需推送或拉取。","note");
    for(const item of items){
      const card=node(body,"div","","share-card");
      node(card,"div","本机  "+item.local);
      node(card,"div","远端  "+item.remote);
      const toggle=node(card,"label","","auto-folder");
      const box=node(toggle,"input");
      box.type="checkbox"; box.checked=!!item.auto;
      node(toggle,"span","自动双向同步");
      box.onchange=async()=>{
        const on=box.checked;
        box.disabled=true;
        try {
          if(on && !await askConfirm(ctx.name+"\n"+item.local+" ↔ "+item.remote+"\n连接期间自动复制新增与修改，重连后恢复。双端冲突和单端删除不覆盖。请排除敏感文件。","开启自动同步")) return;
          const result=await api(on?"enable":"disable",{id:item.id,local:item.local,remote:item.remote,approved:true});
          render(result.items);
        }catch(e){status.textContent=e.message;}
        finally{box.disabled=false;box.checked=!!item.auto;}
      };
      if(item.auto) labels.set(item.id,node(card,"div","等待首次同步…","note"));
      const actions=node(card,"div","","share-actions");
      for(const [direction,label] of [["push","推送"],["pull","拉取"]]){
        if(item.auto) continue;
        button(actions,label,async()=>{
          const args={id:item.id,local:item.local,remote:item.remote,direction};
          status.textContent="正在统计…";
          const preview=await api("preview",args);
          status.textContent="待复制 "+preview.files+" 个文件 · 跳过 "+preview.skipped+" 项";
          const pair=[item.local,item.remote];
          if(direction==="pull") pair.reverse();
          if(!await askConfirm(ctx.name+"\n"+pair.join("\n→ ")+"\n"+status.textContent+" · "+preview.bytes+" 字节\n仅复制缺失文件和目录，跳过同名项和链接。",label+"共享文件夹")) return;
          status.textContent="正在复制…";
          const result=await api("sync",{...args,approved:true});
          status.textContent="已复制 "+result.files+" 个文件 · 跳过 "+result.skipped+" 项";
        });
      }
      button(actions,"编辑",()=>edit(item));
      button(actions,"解绑",async()=>{
        if(await askConfirm(item.local+"\n↔ "+item.remote+"\n不会删除任何文件。","解除绑定")) render((await api("remove",{id:item.id,approved:true})).items);
      });
    }
    async function poll(){
      if(!valid() || !labels.size) return;
      try {
        const result=await api("list");
        for(const [id,label] of labels){
          const r=result.status?.[id];
          if(r) label.textContent=r.error?"同步失败 · "+r.error:r.time+(r.count?" · "+r.count+" 项冲突或跳过 · "+r.conflicts.join("、"):" · 已同步");
        }
      }catch(e){status.textContent=e.message;}
      if(valid() && body.contains(labels.values().next().value)) timer=setTimeout(poll,2500);
    }
    if(labels.size) timer=setTimeout(poll,800);
    function edit(item){
      clearTimeout(timer);
      body.replaceChildren();status.textContent="更换路径后需要重新开启自动同步";
      const local=input(body,"本机目录",item?.local);
      button(body,"选择本机文件夹",async()=>{const r=await api("pick");if(r.local)local.value=r.local;});
      const remote=input(body,"远程目录",item?.remote || state.cwd);
      suggest(remote,paths);
      const controls=node(body,"div","","share-actions");
      button(controls,"保存绑定",async()=>render((await api("save",{id:item?.id||"",local:local.value,remote:remote.value,approved:true})).items),"primary");
      button(controls,"取消",()=>render(items));
    }
  }
  async function variables(message=""){
    const {windows,profile,variables:vars}=await api("variables");
    body.replaceChildren();
    status.textContent=message+"保存到 "+profile+" · 新会话加载配置后生效，已有进程不变。值按字面保存。";
    const bar=node(body,"div","","bar");
    button(bar,"＋ 新增变量",()=>edit(),"primary");
    const search=input(body,"按变量名筛选");
    const editor=node(body,"div");
    const entries=node(body,"div");
    const keys=Object.keys(vars).sort();
    function edit(original){
      editor.replaceChildren();
      const key=input(editor,"变量名",original);
      if(!original) suggest(key,async text=>[...new Set([...keys,"PATH","JAVA_HOME","LD_LIBRARY_PATH","PYTHONPATH","CMAKE_PREFIX_PATH","GOPATH","TEMP"])].filter(k=>text && k.toLowerCase().startsWith(text.toLowerCase()) && k!==text));
      const val=input(editor,"变量值或远端路径",original?vars[original]:"");
      node(editor,"p","输入目录前缀，↑ ↓ 选择，Tab 补全。路径列表分隔符为 "+(windows?" ;":" :"),"note");
      suggest(val,async text=>{
        const start=text.lastIndexOf(windows?";":":")+1, tail=text.slice(start);
        if(!/^(\/|~\/|[a-z]:[\\/])/i.test(tail)) return [];
        const options=await paths(tail);
        return options.map(v=>text.slice(0,start)+v);
      });
      const buttons=node(editor,"div","","bar");
      button(buttons,"保存变量",async()=>{
        const name=key.value.trim(), value=val.value;
        if(!/^[a-z_][a-z_0-9]*$/i.test(name)||!value) throw new Error("请填写合法变量名和非空值");
        const exists=keys.some(k=>windows?k.toLowerCase()===name.toLowerCase():k===name);
        if(!await askConfirm(ctx.name+"\n"+profile+"\n"+(exists?"覆盖已有定义 ":"新增 ")+name+"\n配置可能以明文保存，请勿存放密钥。","确认保存环境变量")) return;
        await api("set",{key:name,value,approved:true});
        await variables("已保存 "+name+"。");
      },"primary");
      button(buttons,"取消",()=>editor.replaceChildren());
      key.readOnly=!!original;
      (original?val:key).focus();
    }
    search.oninput=()=>{
      entries.replaceChildren();
      for(const name of keys.filter(k=>k.toLowerCase().includes(search.value.toLowerCase()))){
        const entry=node(entries,"div","","item");
        const line=node(entry,"div","","share-actions");
        node(line,"b",name);
        button(line,"修改",()=>{edit(name); editor.scrollIntoView({block:"nearest"});});
        node(entry,"pre",vars[name]);
      }
    };
    search.oninput();
  }
  try {
    if(ctx.view==="files") render((await api("list")).items);
    else await variables();
  } catch(e){status.textContent=e.message;}
}
