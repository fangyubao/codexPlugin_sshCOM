const rules=[
  [/nvhost|npu|accel|neural/i,"计算与加速","硬件加速器"],
  [/\/drm\/|vga|display|graphics|mali|\/dri\/|3d controller/i,"显示与多媒体","显示与 GPU"],
  [/video4linux|camera|webcam|imaging/i,"显示与多媒体","摄像头与采集"],
  [/sound|audio|media/i,"显示与多媒体","音频"],
  [/wireless|wi-fi|wlan|\/wl/i,"网络通信","无线网络"],
  [/bluetooth/i,"网络通信","蓝牙"],
  [/\/net\/|ethernet|network|\bnet\b/i,"网络通信","网卡与接口"],
  [/\/block\/|disk|nvme|storage|sata|scsi|volume/i,"存储","磁盘与控制器"],
  [/tty|serial port|uart|\bports\b/i,"总线与接口","串口 UART"],
  [/i2c|smbus/i,"总线与接口","I²C"],
  [/spi\b|\/spi\//i,"总线与接口","SPI"],
  [/gpio/i,"总线与接口","GPIO"],
  [/keyboard|mouse|hidclass/i,"输入设备","键盘与指针"],
  [/usb/i,"总线与接口","USB"],
  [/processor|cpu/i,"计算与加速","处理器"],
  [/pci|bridge|^[\da-f]+:[\da-f]+\./i,"总线与接口","PCI / PCIe"]
];
export function inventory(body,lines) {
  body.replaceChildren();
  const node=(parent,tag,text="")=>{
    const child=document.createElement(tag);
    child.textContent=text;parent.append(child);return child;
  };
  const search=node(body,"input");
  search.placeholder="筛选大类、接口、设备或驱动";
  const tree=node(body,"div");
  tree.className="hardware-tree";
  let section="",device="";
  const rows=[];
  for (const raw of lines) {
    const line=raw.trim();
    if (!line) continue;
    if (/^[^:\s][^:]*:$/.test(raw)) {section=line;device="";continue;}
    if(section && line.endsWith(":")) device=line;
    const [,group,type]=rules.find(([re])=>re.test(section+" "+device+" "+line)) || [null,"系统与其他",section || "其他设备"];
    rows.push({group,type,line:device && line!==device ? device+" "+line : line});
  }
  search.oninput=()=>{
    tree.replaceChildren();
    const q=search.value.trim().toLowerCase(), groups=new Map();
    for(const {group,type,line} of rows){
      if(!(group+" "+type+" "+line).toLowerCase().includes(q)) continue;
      if(!groups.has(group)) groups.set(group,new Map());
      const types=groups.get(group);
      if(!types.has(type)) types.set(type,[]);
      types.get(type).push(line);
    }
    for(const [group,types] of groups){
      const top=node(tree,"details");
      top.open=!!q || groups.size===1;
      node(top,"summary",group+" · "+[...types.values()].flat().length);
      for(const [type,items] of types){
        const branch=node(top,"details");
        branch.open=!!q || (groups.size===1 && types.size===1);
        node(branch,"summary",type+" · "+items.length);
        for(const line of items) node(branch,"div",line).className="item";
      }
    }
    if(!groups.size) node(tree,"p","没有匹配记录");
  };
  search.oninput();
}
