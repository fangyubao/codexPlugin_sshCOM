"""Fixed read-only SSH collectors. No Python required on the target."""
import shlex
import time
from desktop_protocols import ps

TOOLS = "gcc g++ clang cmake make ninja python3 pip3 git node npm docker pkg-config apt-get dnf apk pacman brew winget".split()
LINUX = r"""
awk '/^cpu /{print "ticks",$2+$3+$4+$5+$6+$7+$8+$9,$5+$6}' /proc/stat
awk '/MemTotal:/{t=$2}/MemAvailable:/{a=$2}END{if(t&&a)print "ram",100*(1-a/t)}' /proc/meminfo
awk '{print "uptime",int($1)}' /proc/uptime
awk -F '[: ]+' '$0~/^ *[^:]+:/ && $0!~/^ *lo:/{sub(/^ +/,"");r+=$2;t+=$10}END{printf "bytes %.0f %.0f\n",r,t}' /proc/net/dev
for z in /sys/class/thermal/thermal_zone*; do
 [ -r "$z/temp" ] && echo temp "$(cat "$z/type")" "$(cat "$z/temp")"
done
for f in /sys/class/devfreq/*gpu*/load /sys/class/devfreq/*npu*/load /sys/kernel/debug/rknpu/load; do
 [ -r "$f" ] && echo load "$f" "$(head -c 180 "$f")"
done
df -Pk / | tail -1 | awk '{print "disk",$5}'
"""
HARDWARE = r"""
for p in /sys/bus/usb/devices/*/product /sys/class/net/* /sys/class/video4linux/* /sys/class/drm/card* /sys/class/sound/card* /sys/class/block/* /sys/class/tty/ttyUSB* /sys/class/tty/ttyACM* /sys/class/tty/ttyS* /sys/class/tty/ttyTHS* /sys/bus/i2c/devices/* /sys/bus/spi/devices/* /dev/gpiochip* /dev/*npu* /dev/nvhost* /dev/mali* /dev/dri/render* /dev/accel/*; do
 [ -e "$p" ] || continue
 case "$p" in */product) echo "USB  $(cat "$p")";; *)
 d=$(readlink "$p/device/driver" || readlink "$p/driver")
 echo "$p  $(basename "$d")";; esac
done
command -v lspci >/dev/null && lspci
exit 0
"""
MAC = r"""
top -l 1 -n 0 | awk '/CPU usage/{print "cpu",100-$7}'
vm_stat | awk 'NR==1{p=$8}/Pages active|Pages wired|Pages occupied by compressor/{n+=$NF}END{print "used",p*n}'
sysctl -n hw.memsize | awk '{print "total",$1}'
df -Pk / | tail -1 | awk '{print "disk",$5}'
"""
WIN = r"""
$o=Get-CimInstance Win32_OperatingSystem
"ram " + [int](100*(1-$o.FreePhysicalMemory/$o.TotalVisibleMemorySize))
"cpu " + [int](Get-CimInstance Win32_Processor | Measure-Object LoadPercentage -Average).Average
$d=Get-CimInstance Win32_LogicalDisk | Where-Object DeviceID -eq $env:SystemDrive
"disk " + [int](100*(1-$d.FreeSpace/$d.Size))
"uptime " + [int]((Get-Date)-$o.LastBootUpTime).TotalSeconds
"""


def command(system, page):
    if page not in ("monitor", "hardware", "environment"):
        raise ValueError("未知工作台视图")
    if system == "Windows":
        script = {"monitor": WIN,
                  "hardware": "Get-CimInstance Win32_PnPEntity | ForEach-Object {\"$($_.Status)  $($_.PNPClass)  $($_.Name)  $($_.Service)\"}",
                  "environment": "foreach($t in '" + "','".join(TOOLS) + "') { $c=Get-Command $t -ErrorAction SilentlyContinue; if($c){\"$t $($c.Source)\"} }"}[page]
        return ps("[Console]::OutputEncoding=[Text.Encoding]::UTF8\n" + script)
    mac = system == "Darwin"
    script = {"monitor": MAC if mac else LINUX,
              "hardware": "system_profiler SPUSBDataType SPDisplaysDataType SPPCIDataType SPAudioDataType SPNetworkDataType -detailLevel mini" if mac else HARDWARE,
              "environment": "for t in " + " ".join(TOOLS) + '; do p=$(command -v "$t") && echo "$t $p"; done; exit 0'}[page]
    return "LC_ALL=C sh -c " + shlex.quote(script)


def metrics(session, output):
    values = {}
    current = {"time": time.monotonic()}
    previous = getattr(session, "_bench_sample", {})
    for line in output.splitlines():
        try:
            key, *fields = line.split()
            if key in ("ram", "cpu", "disk", "uptime"):
                values[key] = round(float(fields[0].rstrip("%")), 1)
            elif key in ("ticks", "bytes"):
                a, b = current[key] = tuple(map(float, fields))
                if key in previous:
                    x, y = previous[key]
                    if key == "ticks" and a > x:
                        values["cpu"] = round(100*(1-(b-y)/(a-x)), 1)
                    elif key == "bytes":
                        dt = current["time"] - previous["time"]
                        values["rx"] = max(0, round((a-x)/dt))
                        values["tx"] = max(0, round((b-y)/dt))
            elif key == "temp":
                values["温度 · " + fields[0]] = str(round(int(fields[-1])/1000, 1)) + " °C"
            elif key == "load":
                values[fields[0].split("/")[-2]] = " ".join(fields[1:])
            elif key == "used":
                current[key] = float(fields[0])
            elif key == "total":
                values["ram"] = round(100*current["used"]/float(fields[0]), 1)
        except (ValueError, KeyError, IndexError, ArithmeticError):
            continue
    session._bench_sample = current
    return values


def platform_name(session):
    if session.kind != "ssh" or not session.connected:
        raise ValueError("请先建立 SSH 连接")
    system = getattr(session, "_bench_os", None)
    if not system:
        system = session.exec("uname -s", "/", 6, omit_cwd=True)["stdout"].strip()
        if system not in ("Darwin", "Linux"):
            win = session.exec(ps("Write-Output 'RDA-Windows'"), "/", 10, omit_cwd=True)
            if "RDA-Windows" not in win["stdout"]:
                raise ValueError("未识别远端操作系统")
            session.windows_shell = True
            system = "Windows"
        session._bench_os = system
    return system


def inspect(session, page):
    system = platform_name(session)
    result = session.exec(command(system, page), "/", 25, omit_cwd=True)
    if result["exit_code"] != 0:
        raise ValueError(result["stderr"][:500] or "远端查询失败")
    output = result["stdout"]
    data = {"system":system, "page":page}
    if page == "monitor":
        data["values"] = metrics(session, output)
    elif page == "environment":
        data["tools"] = {t: "" for t in TOOLS}
        for line in output.splitlines():
            name, _, path = line.partition(" ")
            if name in TOOLS:
                data["tools"][name] = path
    else:
        data["lines"] = output.splitlines()[:600]
    return data
