#!/usr/bin/env python3
"""Read-only Linux health snapshot. Python 3.9+."""
import argparse
import ipaddress
import socket
import ssl
from datetime import date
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

VERSION = "0.4.0"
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


def distro(path=Path("/etc/os-release")):
    try:
        values = {}
        for line in path.read_text().splitlines():
            key, _, value = line.partition("=")
            values[key] = value.strip().strip('"').strip("'")
        return values.get("PRETTY_NAME") or values.get("ID", "Linux")
    except (OSError, UnicodeError):
        return "Linux"


def md_health(folder):
    state = (folder / "array_state").read_text().strip()
    if state in ("inactive", "clear", "suspended", "broken"):
        return "WARN", state
    level = (folder / "level").read_text().strip()
    if level in ("raid0", "linear"):
        return "OK", f"{level} · {state}"
    degraded = int((folder / "degraded").read_text())
    action = (folder / "sync_action").read_text().strip()
    status = "CRIT" if degraded else "WARN" if action != "idle" else "OK"
    return status, f"{level} · {state} · degraded={degraded} · {action}"


def temperature(sensor):
    base = str(sensor)[:-5]
    value = int(sensor.read_text()) / 1000
    if not -80 <= value <= 250:
        raise ValueError("invalid temperature")
    limits = []
    for field in ("max", "crit"):
        try:
            n = int(Path(base + field).read_text()) / 1000
            limits.append(n if n > 0 else None)
        except FileNotFoundError:
            limits.append(None)
    warn, crit = limits
    status = "OK" if warn or crit else "UNKNOWN"
    if warn and value >= warn:
        status = "WARN"
    if crit and value >= crit:
        status = "CRIT"
    info = f"{value:g} °C"
    for label, limit in zip(("max", "crit"), limits):
        if limit:
            info += f" · {label} {limit:g} °C"
    return status, info


def query(command, timeout=10):
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
    if command[0] == "podman":
        env.update({k: os.environ[k] for k in ("HOME", "XDG_RUNTIME_DIR", "USER") if k in os.environ})
    return subprocess.run(command, env=env,
                          capture_output=True, timeout=timeout, check=True,
                          text=True, encoding="utf-8", errors="replace").stdout


def duplicate_packages(raw):
    versions = {}
    for line in raw.splitlines():
        name, arch, version = line.split()
        if name.startswith(("kernel-image-", "kernel-modules-")) or name in (
                "kernel", "kernel-core", "kernel-modules", "gpg-pubkey"):
            continue
        versions.setdefault((name, arch), set()).add(version)
    return [f"{n}.{a} ({', '.join(sorted(v))})" for (n, a), v in sorted(versions.items())
            if len(v) > 1]


def kernel_summary(raw):
    categories = {}
    for line in raw.splitlines():
        if not line.strip():
            continue
        msg = json.loads(line).get("MESSAGE", "")
        kind = "other"
        for label, pattern in (("I/O", r"I/O error|blk_update_request|nvme.*timeout"),
                               ("FS", r"ext4-fs|xfs|btrfs|nfs:"),
                               ("OOM", r"out of memory|oom-kill|killed process"),
                               ("hardware", r"hardware error|machine check|edac")):
            if re.search(pattern, str(msg), re.I):
                kind = label
                break
        categories[kind] = categories.get(kind, 0) + 1
    return categories


def fanotify(root=Path("/proc")):
    groups, denied = [], 0
    for proc in root.iterdir():
        if not proc.name.isdigit():
            continue
        try:
            name = (proc / "comm").read_text(errors="replace").strip()
            count = 0
            for fd in (proc / "fd").iterdir():
                try:
                    if os.readlink(fd) in ("anon_inode:[fanotify]", "anon_inode:fanotify"):
                        count += 1
                except FileNotFoundError:
                    continue
            if count or name.lower().startswith(("kesl", "klnagent")):
                groups.append(f"{name} PID {proc.name} · fanotify={count}")
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            denied += 1
    return groups, denied


def disk_sample():
    result = {}
    for line in Path("/proc/diskstats").read_text().splitlines():
        p = line.split()
        if len(p) >= 14 and not re.fullmatch(r"(ram|loop)\d+", p[2]):
            result[p[2]] = tuple(int(p[i]) for i in (3, 5, 6, 7, 9, 10, 12))
    return time.monotonic(), result


def disk_rates(before, after, seconds):
    reads, rs, rt, writes, ws, wt, busy = net_delta(before, after)
    ops = reads + writes
    return dict(iops=round(ops / seconds, 2), read_mib_s=round(rs / 2048 / seconds, 3),
                write_mib_s=round(ws / 2048 / seconds, 3),
                await_ms=round((rt + wt) / ops, 2) if ops else None,
                busy_pct=round(busy / (10 * seconds), 2))


def certificate(pem):
    result = subprocess.run(["openssl", "x509", "-noout", "-enddate"], input=pem,
                            capture_output=True, timeout=5, check=True,
                            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    expiry = ssl.cert_time_to_seconds(result.stdout.decode().strip().split("=", 1)[1])
    seconds = expiry - time.time()
    state = "CRIT" if seconds <= 7 * 86400 else "WARN" if seconds <= 30 * 86400 else "OK"
    return state, datetime.fromtimestamp(expiry, timezone.utc).isoformat() + f" ({seconds/86400:.1f} d)"


def tls_leaf(endpoint):
    host, sep, port = endpoint.rpartition(":")
    if not sep or not host or not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError("host:port")
    host = host.strip("[]")
    # Read expiry only, including for self-signed internal certificates.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    with socket.create_connection((host, int(port)), timeout=5) as conn:
        with context.wrap_socket(conn, server_hostname=host) as tls:
            return ssl.DER_cert_to_PEM_cert(tls.getpeercert(binary_form=True)).encode()


def password_expiry(raw):
    for line in raw.splitlines():
        key, _, value = line.partition(":")
        if key.strip() != "Password expires":
            continue
        value = value.strip()
        if value == "never":
            return "OK", value
        if "must be changed" in value:
            return "CRIT", value
        try:
            day = date.fromisoformat(value)
        except ValueError:
            month, num, year = value.replace(",", "").split()
            months = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
            day = date(int(year), months.index(month) + 1, int(num))
        left = (day - datetime.now(timezone.utc).date()).days
        return ("CRIT" if left <= 0 else "WARN" if left <= 14 else "OK"), f"{day} ({left} d)"
    raise ValueError("chage output")


def containers(engine):
    command = (["docker", "--host", "unix:///var/run/docker.sock"] if engine == "docker"
               else ["podman", "--remote=false"])
    raw = query(command + ["ps", "-a", "--format", "{{.State}}|{{.Status}}"])
    counts = {}
    issues = 0
    for line in raw.splitlines():
        state, detail = line.lower().split("|", 1)
        counts[state] = counts.get(state, 0) + 1
        if state in ("dead", "restarting", "unknown", "stopping") or re.search(
                r"unhealthy|exited \([1-9]", detail):
            issues += 1
    return ("WARN" if issues else "OK"), " ".join(
        [f"{k}={v}" for k, v in sorted(counts.items())] + [f"issues={issues}"])


def read_snapshot(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
        raise ValueError("Expected LHI JSON")
    result = {}
    for row in data["checks"]:
        if (not isinstance(row, dict) or not all(isinstance(row.get(k), str)
                for k in ("check", "status", "value")) or row["status"] not in LEVELS):
            raise ValueError("Invalid check")
        if row["check"] in result:
            raise ValueError("Repeated check: " + row["check"])
        result[row["check"]] = row
    return result


def compare(before, after, lang):
    rows = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key), after.get(key)
        def describe(row):
            return row["status"] + " " + row["value"] if row else "—"
        if describe(old) == describe(new):
            continue
        state = new["status"] if new else "UNKNOWN"
        delta = ""
        if old and new and all(type(r.get("number")) in (float, int) for r in (old, new)):
            delta = f' · Δ {new["number"] - old["number"]:+.2f}'
        rows.append(dict(check=key, status=state, value=describe(old) + " → " + describe(new) + delta,
                         advice="", before=describe(old), after=describe(new)))
    return dict(version=VERSION, utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                lang=lang, comparison=True, checks=rows,
                status=overall(rows) if rows else "OK")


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
        except subprocess.CalledProcessError as err:
            add(name, "UNKNOWN", f"{err.cmd[0]} · exit {err.returncode}",
                tr("Проверьте права и доступность службы", "Check permissions and service availability"))
        except FileNotFoundError as err:
            add(name, "UNKNOWN", str(err.filename or "FileNotFoundError"),
                tr("Проверьте наличие файла или команды", "Check file or command availability"))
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

    def raid():
        folders = sorted(Path("/sys/block").glob("md*/md"))
        if not folders:
            add("MD RAID", "OK" if Path("/sys/block").is_dir() else "UNKNOWN",
                tr("Нет видимых массивов", "No visible arrays"))
        for folder in folders:
            label = "MD " + folder.parent.name
            def check():
                status, info = md_health(folder)
                add(label, status, info, "cat /proc/mdstat")
            run(label, check)

    def sensors():
        files = sorted(Path("/sys/class/hwmon").glob("hwmon*/temp*_input"))
        if not files:
            add("hwmon", "UNKNOWN", tr("Нет датчиков", "No sensors"), "sensors")
        for sensor in files:
            label = sensor.parent.name + "/" + sensor.stem.split("_")[0]
            def check():
                status, value = temperature(sensor)
                chip = (sensor.parent / "name").read_text().strip()
                add(chip + " " + label, status, value, "sensors")
            run(label, check)

    def packages():
        data = query(["rpm", "-qa", "--qf", "%{NAME} %{ARCH} %{EPOCH}:%{VERSION}-%{RELEASE}\\n"], 30)
        if not data.strip():
            raise ValueError("empty RPM database")
        items = duplicate_packages(data)
        add("RPM", "WARN" if items else "OK", f"{len(items)} " + ", ".join(items[:10]),
            tr("Проверьте допустимость параллельных версий", "Review parallel versions"))

    def journal():
        cmd = ["journalctl", "--no-pager", "-q", "-k", "-b", "-o", "json", "-n"]
        if not query(cmd + ["1"]).strip():
            add("Kernel", "UNKNOWN", tr("Журнал недоступен", "Journal unavailable"), "journalctl -k -b")
            return
        stats = kernel_summary(query(cmd + ["200", "-p", "err"]))
        value = " · ".join(f"{key}={count}" for key, count in stats.items())
        add("Kernel", "WARN" if stats else "OK", value or "0", "journalctl -k -b -p err")

    def watchers():
        groups, denied = fanotify()
        value = "; ".join(groups[:20]) or tr("Не обнаружены", "None observed")
        if denied:
            value += f" · skipped={denied}"
        add("fanotify / KESL", "UNKNOWN" if denied else "OK", value,
            tr("Часть процессов недоступна", "Partial process visibility"))

    run("MD RAID", raid)
    for name, check in (("sensors", sensors), ("rpm", packages),
                        ("journal", journal), ("fanotify", watchers)):
        if getattr(args, name, False):
            run(name, check)
    def disks():
        start, first = samples["disks"]
        stop, last = disk_sample()
        if not (first or last):
            raise ValueError("No visible devices")
        for dev in sorted(first.keys() | last.keys()):
            def rate():
                values = disk_rates(first[dev], last[dev], stop - start)
                wait = values["await_ms"]
                value = ("{iops} IOPS · R/W {read_mib_s}/{write_mib_s} MiB/s · "
                         "{busy_pct}% busy").format(**values)
                if wait is not None:
                    value += f" · await {wait} ms"
                add("I/O " + dev, "WARN" if values["busy_pct"] >= 95 else "OK",
                    value, "iostat -xz 1 5")
                rows[-1]["rates"] = values
            run("I/O " + dev, rate)

    def default_route(family):
        raw = query(["ip", family, "route", "show", "default"])
        add("Default " + family, "OK", raw.strip() or tr("Нет", "None"))

    def routes():
        links = json.loads(query(["ip", "-j", "link", "show"]))
        for link in links:
            mtu = int(link["mtu"])
            add("MTU " + link["ifname"], "WARN" if mtu < 1280 and "UP" in link["flags"] else "OK",
                f"{mtu} · {link['operstate']}", "ip -d link show")

    def resolve(host):
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", host):
            raise ValueError("hostname")
        try:
            raw = query(["getent", "ahosts", host], 6)
        except subprocess.CalledProcessError as err:
            if err.returncode != 2:
                raise
            add("DNS " + host, "WARN", tr("Имя не разрешено", "Unresolved"), "getent ahosts")
            return
        addresses = sorted({line.split()[0] for line in raw.splitlines() if line.strip()})
        add("DNS " + host, "OK" if addresses else "WARN", ", ".join(addresses), "getent ahosts")

    def route(dest):
        ip = str(ipaddress.ip_address(dest))
        try:
            value = query(["ip", "route", "get", ip]).strip().splitlines()[0]
        except subprocess.CalledProcessError as err:
            if "unreachable" not in str(err.stderr).lower():
                raise
            add("Route " + dest, "WARN", tr("Нет маршрута", "Unreachable"), "ip route show")
            return
        add("Route " + dest, "OK", value)

    def account(name):
        if name.startswith("-") or name not in {line.split(":")[0] for line in
                                                Path("/etc/passwd").read_text().splitlines()}:
            raise ValueError("Local account required")
        return password_expiry(query(["chage", "-l", name]))

    if getattr(args, "network", False):
        for family in ("-4", "-6"):
            run("Default " + family, lambda: default_route(family))
        run("MTU", routes)
    for name in dict.fromkeys(getattr(args, "dns", [])):
        run("DNS " + name, lambda: resolve(name))
    for dest in dict.fromkeys(getattr(args, "route", [])):
        run("Route " + dest, lambda: route(dest))
    for flag, prefix, fn, advice in [
            ("cert", "PEM ", lambda p: certificate(Path(p).read_bytes()), "openssl x509 -enddate"),
            ("tls", "TLS ", lambda h: certificate(tls_leaf(h)), "openssl x509 -enddate"),
            ("password", "Password ", account, "chage -l"),
            ("containers", "Containers ", containers, "ps -a")]:
        for item in dict.fromkeys(getattr(args, flag, [])):
            label = prefix + item
            run(label, lambda: add(label, *fn(item), advice))

    samples = {}
    if getattr(args, "io", False):
        run("Disk I/O", lambda: samples.update(disks=disk_sample()))
    run("Net", lambda: samples.update(net=network()))
    run("Tasks", lambda: samples.update(ps=process_states()))
    run("CPU", lambda: samples.update(cpu=cpu()))
    time.sleep(args.interval)
    if "disks" in samples:
        run("Disk I/O", disks)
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
    return dict(distro=distro(), version=VERSION, utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                kernel=platform.release(), interval=args.interval, lang=args.lang,
                status=overall(rows), checks=rows)


def render(data, fmt):
    if fmt == "json":
        return json.dumps(data, ensure_ascii=False, indent=2)
    title = "Linux Health Inspector · " + data["status"]
    if data.get("comparison"):
        meta = ("Было → стало · Изменений" if data["lang"] == "ru" else "Before → after · Changes")
        meta += f': {len(data["checks"])}'
    else:
        meta = f'{data["utc"]} · {data.get("distro","Linux")} · Linux {data["kernel"]} · v{VERSION}'
    if "interval" in data:
        meta += f" · Δ {data['interval']} s"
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
    cards = ""
    for row in data["checks"]:
        if "number" not in row or not row["value"].split(" ")[0].endswith("%"):
            continue
        percent = min(100, max(0, row["number"]))
        cards += (f'<article class="{row["status"]}"><strong>{html.escape(row["check"])}</strong>'
                  f'<b>{percent:.1f}%</b><div><i style="width:{percent:.2f}%"></i></div>'
                  f'<small>WARN ≥ {row["warn"]}% · CRIT ≥ {row["crit"]}%</small></article>')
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
section{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(204px,100%),1fr));gap:12px;margin:18px 0}
article{background:white;padding:16px;border:1px solid #e1e8ed;border-radius:12px;overflow-wrap:anywhere}
article b{float:right;color:var(--ink)}article div{height:7px;background:#edf2f6;margin:13px 0 7px;clear:both}
article i{display:block;height:100%;background:var(--ink)}small{color:#516379}
@media print{article{break-inside:avoid}nav{display:none}body{padding:0;background:white}header,header p{color:black}tr{break-inside:avoid}}
</style>""" + f"""<header><h1>{html.escape(title)}</h1>
<p>{html.escape(meta)}</p></header>
<section>{cards}</section><nav>{buttons}<input type="search" aria-label="{search}" placeholder="{search}">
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
    parser.add_argument("--sensors", action="store_true", help="Read hwmon temperatures")
    parser.add_argument("--rpm", action="store_true", help="Check RPM package versions")
    parser.add_argument("--journal", action="store_true", help="Summarize kernel errors this boot")
    parser.add_argument("--fanotify", action="store_true", help="List visible fanotify FDs and KESL processes")
    parser.add_argument("--network", action="store_true", help="Local default routes and link MTUs")
    parser.add_argument("--route", action="append", default=[], metavar="IP", help="Kernel route lookup")
    parser.add_argument("--dns", action="append", default=[], metavar="NAME", help="Resolve through NSS")
    parser.add_argument("--cert", action="append", default=[], metavar="PEM", help="Local certificate expiry")
    parser.add_argument("--tls", action="append", default=[], metavar="HOST:PORT", help="TLS leaf expiry only")
    parser.add_argument("--containers", action="append", default=[], choices=("docker", "podman"))
    parser.add_argument("--password", action="append", default=[], metavar="USER", help="Local password expiry")
    parser.add_argument("--io", action="store_true", help="Passive disk statistics")
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"), help="Compare two JSON reports")
    args = parser.parse_args(argv)
    if args.compare:
        try:
            result = compare(*(read_snapshot(p) for p in args.compare), args.lang)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(render(result, args.format))
        return LEVELS[result["status"]]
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
