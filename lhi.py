#!/usr/bin/env python3
"""Read-only Linux health snapshot. Python 3.9+."""
import argparse
import html
import json
import os
import re
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

VERSION = "0.2.0"
LEVELS = {"OK": 0, "UNKNOWN": 3, "WARN": 1, "CRIT": 2}


def overall(rows):
    states = {row["status"] for row in rows}
    return next(s for s in ("CRIT", "WARN", "UNKNOWN", "OK") if s in states)


def cpu():
    fields = Path("/proc/stat").read_text().splitlines()[0].split()
    if fields[0] != "cpu" or len(fields) < 9:
        raise ValueError("cpu")
    return list(map(int, fields[1:9]))


def usage(start, end):
    delta = [b - a for a, b in zip(start, end)]
    if min(delta) < 0 or sum(delta) == 0:
        raise ValueError("CPU counters")
    scale = 100 / sum(delta)
    return (sum(delta) - delta[3] - delta[4]) * scale, delta[4] * scale


def memory():
    return {p[0].rstrip(":"): int(p[1]) for line in
            Path("/proc/meminfo").read_text().splitlines() if len(p := line.split()) >= 2}


def failed():
    result = subprocess.run(["systemctl", "list-units", "--state=failed",
                             "--no-legend", "--plain", "--no-pager"],
                            capture_output=True, timeout=5, check=True,
                            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    return [line.split()[0] for line in result.stdout.decode(errors="replace").splitlines()
            if line.strip()]


def network():
    stats = {}
    for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
        name, fields = line.rsplit(":", 1)
        data = list(map(int, fields.split()))
        stats[name.strip()] = [data[i] for i in (2, 3, 10, 11)]
    return stats


def net_delta(before, after):
    values = [b - a for a, b in zip(before, after)]
    if min(values) < 0:
        raise ValueError("counter reset")
    return values


def process_states():
    states = {"D": {}, "Z": {}}
    skipped = 0
    for folder in Path("/proc").iterdir():
        if not folder.name.isdigit():
            continue
        try:
            raw = (folder / "stat").read_bytes()
            state = raw.rsplit(b") ", 1)[1].split()[0].decode()
            if state in states:
                states[state][folder.name] = raw.rsplit(b") ", 1)[1].split()[19]
        except (FileNotFoundError, ProcessLookupError):
            continue
        except (OSError, IndexError, UnicodeError):
            skipped += 1
    return states, skipped


def nfs_stats(raw):
    mounts = []
    active = None
    parsing = False
    for line in raw.splitlines():
        if line.startswith("device "):
            active = None
            parsing = False
            if re.search(r" fstype nfs4?( |$)", line):
                path = line.split(" mounted on ", 1)[1].split(" with fstype ")[0]
                active = dict(path=path, ops=0, retries=0, timeouts=0, count=0)
                mounts.append(active)
        elif active is not None:
            if "per-op statistics" in line:
                parsing = True
            elif parsing and ":" in line:
                numbers = line.split(":", 1)[1].split()
                ops, sends, major = map(int, numbers[:3])
                active["count"] += 1
                active["ops"] += ops
                active["retries"] += max(0, sends - ops)
                active["timeouts"] += major
    return mounts


def smart(device):
    result = subprocess.run(["smartctl", "-j", "-H", "-n", "standby", device],
                            timeout=10, capture_output=True,
                            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"})
    rc = result.returncode
    if rc < 0:
        return "UNKNOWN", f"signal {-rc}"
    if rc & 8:
        return "CRIT", f"FAILED · rc={rc}"
    if rc & 7:
        return "UNKNOWN", f"rc={rc}"
    passed = json.loads(result.stdout).get("smart_status", {}).get("passed")
    if passed is False:
        return "CRIT", "FAILED"
    if passed is not True:
        return "UNKNOWN", "No SMART status"
    return ("WARN" if rc else "OK"), f"PASSED · rc={rc}"


def inspect(args):
    rows = []

    def tr(ru, en):
        return ru if args.lang == "ru" else en

    def add(name, status, value, hint=""):
        rows.append(dict(check=name, status=status, value=value,
                         advice=hint if status != "OK" else ""))

    def metric(name, value, warn, crit, hint, unit="%", extra=""):
        status = "CRIT" if value >= crit else "WARN" if value >= warn else "OK"
        add(name, status, f"{value:.2f}{unit}{extra}", hint)
        rows[-1].update(number=value, warn=warn, crit=crit)

    def run(name, fn):
        try:
            fn()
        except (OSError, ValueError, LookupError, ArithmeticError, subprocess.SubprocessError) as err:
            add(name, "UNKNOWN", type(err).__name__,
                tr("Проверьте доступность источника и права.", "Check availability and permissions."))

    def processors():
        start = samples["cpu"]
        busy, wait = usage(start, cpu())
        metric("CPU busy", busy, 85, 95, "top -o %CPU")
        metric("I/O wait", wait, 10, 25, "vmstat 1 5 · iostat -xz 1 5")

    def load():
        count = os.cpu_count() or 1
        value = os.getloadavg()[1]
        metric("Load 5m / CPU", value / count, 1, 2, "vmstat 1 5", "",
               f" ({value:.2f} / {count})")

    def ram():
        m = memory()
        free = m["MemAvailable"]
        metric("RAM", 100 * (m["MemTotal"] - free) / m["MemTotal"], 85, 95,
               "free -h · top -o %MEM", extra=f" ({free/1048576:.2f} GiB MemAvailable)")

    def swap():
        m = memory()
        total = m["SwapTotal"]
        if not total:
            add("Swap", "OK", tr("Не настроен", "Disabled"))
        else:
            metric("Swap", 100 * (total - m["SwapFree"]) / total, 70, 90,
                   tr("Проверьте si/so в vmstat 1 5", "Check si/so in vmstat 1 5"))

    def disk(path):
        st = os.statvfs(path)
        used = st.f_blocks - st.f_bfree
        metric("Disk " + path, 100 * used / (used + st.f_bavail), args.warn, args.crit,
               "df -h", extra=f" ({st.f_bavail * st.f_frsize / 2**30:.2f} GiB avail)")
        if st.f_files:
            metric("Inodes " + path, 100 * (st.f_files - st.f_ffree) / st.f_files,
                   args.warn, args.crit, "df -i")
        else:
            add("Inodes " + path, "UNKNOWN", tr("Нет счётчика", "No counter"))

    def services():
        if not Path("/run/systemd/system").is_dir():
            add("systemd", "UNKNOWN", tr("systemd недоступен", "systemd unavailable"),
                tr("В контейнере можно указать --no-systemd", "In containers use --no-systemd"))
            return
        units = failed()
        add("systemd", "WARN" if units else "OK", f"{len(units)} " + ", ".join(units[:10]),
            "systemctl --failed · journalctl -p err -b")

    def oom():
        counters = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
        number = int(counters["oom_kill"])
        add("OOM kills", "WARN" if number else "OK",
            str(number) + tr(" с загрузки", " since boot"),
            "journalctl -k -b -g 'Killed process|Out of memory'")

    def nfs():
        mounts = nfs_stats(Path("/proc/self/mountstats").read_text(errors="replace"))
        if not mounts:
            add("NFS", "OK", tr("Нет подключений", "No mounts"))
        for m in mounts:
            state = "WARN" if m["timeouts"] else "OK"
            if not m["count"]:
                state = "UNKNOWN"
            value = ("ops={ops} · retrans≈{retries} · major={timeouts}".format(**m)
                     if m["count"] else tr("Нет статистики", "No counters"))
            add("NFS " + m["path"], state, value, "nfsstat -c · nfsiostat 1 3")

    def interfaces():
        final = network()
        if not final:
            raise ValueError("interfaces")
        for name, end in final.items():
            try:
                changes = net_delta(samples["net"][name], end)
            except (KeyError, ValueError):
                add("Net " + name, "UNKNOWN", "reset / new", "ip -s link")
                continue
            value = "Δ RX err/drop {}/{} · TX err/drop {}/{}".format(*changes)
            add("Net " + name, "WARN" if any(changes) else "OK", value, "ip -s link")

    def processes():
        end, skipped = process_states()
        start, missed = samples["ps"]
        for state in ("D", "Z"):
            pids = [pid for pid, born in end[state].items() if start[state].get(pid) == born]
            status = "WARN" if pids else "OK"
            value = str(len(pids)) + (" · PID " + ", ".join(pids[:12]) if pids else "")
            add("Tasks " + state, status, value, "ps -eo pid,ppid,stat,wchan:24,comm")
        if skipped + missed:
            add("Tasks", "UNKNOWN", f"skipped={skipped + missed}", "procfs permissions")

    def check_smart(device):
        try:
            state, value = smart(device)
        except FileNotFoundError:
            add("SMART " + device, "UNKNOWN", "smartctl",
                tr("Установите smartmontools", "Install smartmontools"))
            return
        add("SMART " + device, state, value,
            tr("Проверьте резервные копии и состояние диска" if state == "CRIT" else
               "Проверьте smartctl, права и режим сна",
               "Verify backups and disk health" if state == "CRIT" else
               "Check smartctl, permissions and standby mode"))

    samples = {}
    run("Net", lambda: samples.update(net=network()))
    run("Tasks", lambda: samples.update(ps=process_states()))
    run("CPU", lambda: samples.update(cpu=cpu()))
    time.sleep(args.interval)
    if "cpu" in samples:
        run("CPU / I/O wait", processors)
    if "net" in samples:
        run("Net", interfaces)
    if "ps" in samples:
        run("Tasks", processes)
    run("OOM kills", oom)
    run("NFS", nfs)
    for device in dict.fromkeys(args.smart):
        run("SMART " + device, lambda: check_smart(device))
    run("Load", load)
    run("RAM", ram)
    run("Swap", swap)
    for path in dict.fromkeys(args.path or ["/"]):
        run("Disk " + path, lambda: disk(path))
    if not args.no_systemd:
        run("systemd", services)
    return dict(version=VERSION, utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                kernel=platform.release(), interval=args.interval, lang=args.lang,
                status=overall(rows), checks=rows)


def render(data, fmt):
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2)
    title = "Linux Health Inspector · " + data["status"]
    meta = f'{data["utc"]} · Linux {data["kernel"]} · v{VERSION}'
    if fmt == "text":
        return "\n".join([title, meta] + [
            "{status:7} {check:22} {value}  {advice}".format(**r) for r in data["checks"]])
    labels = (["Проверка", "Статус", "Значение", "Что проверить"] if data["lang"] == "ru"
              else ["Check", "Status", "Value", "Next step"])
    heads = "".join(f"<th>{s}</th>" for s in labels)
    body = ""
    for row in data["checks"]:
        cells = "".join("<td>" + html.escape(row[k]) + "</td>"
                        for k in ("check", "status", "value", "advice"))
        body += f'<tr class="{row["status"]}">{cells}</tr>'
    ru = data["lang"] == "ru"
    buttons = ""
    for key in ["ALL", "CRIT", "WARN", "UNKNOWN", "OK"]:
        count = sum(key == "ALL" or r["status"] == key for r in data["checks"])
        label = "Все" if ru and key == "ALL" else key
        buttons += (f'<button class="{key}" data-level="{key}" '
                    f'aria-pressed="{str(key == "ALL").lower()}">{label} <b>{count}</b></button>')
    search = "Поиск по отчёту" if ru else "Search report"
    print_label = "Печать" if ru else "Print"
    empty = "Совпадений нет" if ru else "No results"
    return f'<!doctype html><html lang="{data["lang"]}">' + """<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Linux Health Inspector</title><style>
*{box-sizing:border-box}body{margin:auto;max-width:1120px;padding:4vw;background:#f2f5f8;
font:15px/1.5 system-ui;color:#17283f}header{background:#10263b;color:white;
padding:26px;border-radius:16px;border-top:5px solid #21bfa6}h1{font-size:clamp(23px,4vw,36px);
margin:0;letter-spacing:-.03em}header p{color:#c1d6e7;margin:8px 0 0}
nav{display:flex;flex-wrap:wrap;gap:8px;margin:20px 0}
button,input{font:inherit;background:white;border:1px solid #ced9e4;padding:9px 13px;border-radius:9px;
color:inherit;min-width:0}button{cursor:pointer;font-weight:600;color:var(--ink,#17283f)}
button[aria-pressed=true]{box-shadow:inset 0 0 0 2px currentColor}b{margin-left:6px}
input{flex:1;min-width:150px}.OK{--ink:#08664c}.WARN{--ink:#965000}
.CRIT{--ink:#b32342}.UNKNOWN{--ink:#565c78}table{width:100%;border-spacing:0;background:white;
border-radius:14px;overflow:hidden}th,td{text-align:left;padding:13px;border-bottom:1px solid #e6ebf0;
overflow-wrap:anywhere}th{background:#e2eaf1;color:#384e65}td:first-child{font-weight:600}
td:nth-child(2){color:var(--ink);font-weight:bold}td:last-child{font-size:14px;color:#40586b}
tr:hover{background:#f4fafb}[hidden]{display:none!important}
@media(max-width:680px){thead{display:none}table,tbody,tr,td{display:block}
tr{padding:10px;border-bottom:2px solid #e2eaf1}td{padding:2px;border:0}td:empty{display:none}
td:nth-child(-n+2){display:inline-block;margin-right:8px}}
@media print{nav{display:none}body{padding:0;background:white}header,header p{color:black}tr{break-inside:avoid}}
</style>""" + f"""<header><h1>{html.escape(title)}</h1>
<p>{html.escape(meta)} · Δ {data['interval']} s</p></header>
<nav>{buttons}<input type="search" aria-label="{search}" placeholder="{search}">
<button onclick="window.print()">{print_label}</button></nav>
<table><thead><tr>{heads}</tr></thead><tbody>{body}</tbody></table>
<p id="empty" hidden>{empty}</p>""" + """
<script>
const buttons=document.querySelectorAll('[data-level]'), search=document.querySelector('input');
function refresh(){
  const level=document.querySelector('[aria-pressed=true]').dataset.level;
  let visible=0;
  for(const row of document.querySelectorAll('tbody tr')){
    row.hidden=(level!=='ALL' && row.className!==level) ||
      !row.textContent.toLowerCase().includes(search.value.trim().toLowerCase());
    if(!row.hidden) visible++;
  }
  document.querySelector('#empty').hidden=visible>0;
}
buttons.forEach(b=>b.onclick=()=>{
  buttons.forEach(x=>x.setAttribute('aria-pressed',String(x===b)));
  refresh();
});
search.oninput=refresh;
</script></html>"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--lang", choices=["ru", "en"], default="ru")
    parser.add_argument("--format", choices=["text", "html", "json"], default="text")
    parser.add_argument("--path", action="append", help="Local path, repeatable. Default /")
    parser.add_argument("--interval", type=float, default=1)
    parser.add_argument("--warn", type=int, default=80, help="Disk and inode warning %%")
    parser.add_argument("--crit", type=int, default=90, help="Disk and inode critical %%")
    parser.add_argument("--no-systemd", action="store_true")
    parser.add_argument("--smart", action="append", default=[], metavar="DEVICE",
                        help="Read SMART health for an explicit /dev device, repeatable")
    args = parser.parse_args(argv)
    for device in args.smart:
        if not re.fullmatch(r"/dev/[a-zA-Z0-9_-]+", device):
            parser.error("--smart requires a direct /dev device")
    if not 0 < args.warn < args.crit <= 100 or not 0.1 <= args.interval <= 60:
        parser.error("0 < warn < crit <= 100, interval 0.1..60")
    if sys.platform != "linux":
        parser.error("Linux required")
    data = inspect(args)
    print(render(data, args.format))
    return LEVELS[data["status"]]


if __name__ == "__main__":
    sys.exit(main())
