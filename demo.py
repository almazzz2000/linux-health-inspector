"""Generate a synthetic report. No system data is read."""
import lhi


def demo():
    rows = [
        ("MD md0","CRIT","raid1 · active · degraded=1 · recover","cat /proc/mdstat"),
        ("coretemp hwmon0/temp1","OK","56 °C · max 85 °C · crit 100 °C",""),
        ("Kernel","WARN","I/O=3 · FS=1","journalctl -k -b -p err"),
        ("RPM","WARN","1 demo.x86_64 (1.0, 1.1)","rpm -q demo"),
        ("fanotify / KESL","OK","kesl PID 730 · fanotify=1",""),
        ("CPU busy","OK","32.10%",""),
        ("I/O wait","WARN","14.50%","vmstat 1 5 · iostat -xz 1 5"),
        ("Net eth0","OK","Δ RX err/drop 0/0 · TX err/drop 0/0",""),
        ("Tasks D","WARN","2 · PID 231, 425","ps -eo pid,ppid,stat,wchan:24,comm"),
        ("Tasks Z","OK","0",""),
        ("OOM kills","OK","0 с загрузки",""),
        ("NFS /data","WARN","ops=46500 · retrans≈28 · major=2","nfsstat -c · nfsiostat 1 3"),
        ("SMART /dev/sda","UNKNOWN","rc=2","Проверьте права и режим сна"),
        ("Load 5m / CPU","OK","0.40 (3.20 / 8)",""),
        ("RAM","OK","43.75% (9.00 GiB MemAvailable)",""),
        ("Swap","OK","0.00%",""),
        ("Disk /","CRIT","93.12% (6.88 GiB avail)","df -h"),
        ("Inodes /","OK","12.17%",""),
        ("systemd","OK","0",""),
    ]
    data = dict(lang="ru", utc="ДЕМО · Вымышленные данные", kernel="6.12", interval=5,
                status="CRIT", checks=[dict(check=k,status=s,value=v,advice=a) for k,s,v,a in rows])


    for row in data["checks"]:
        limits = {"RAM": (85,95), "CPU busy": (85,95), "I/O wait": (10,25),
                  "Disk /": (80,90), "Inodes /": (80,90), "Swap": (70,90)}
        if row["check"] in limits:
            warn, crit = limits[row["check"]]
            row.update(number=float(row["value"].split("%")[0]),warn=warn,crit=crit)
    return data


if __name__ == "__main__":
    print(lhi.render(demo(),"html"))
