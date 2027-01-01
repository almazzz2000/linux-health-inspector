# Linux Health Inspector

[Русская документация](README.ru.md) · Apache-2.0 · Python 3.9+

Take a one-shot Linux health snapshot over SSH. Copy just lhi.py to the host.
Base checks need no pip, daemon or root privileges. Optional systemd checks use systemctl.

```sh
python3 lhi.py --lang en
python3 lhi.py --lang en --path / --path /var --interval 3 --format html > report.html
python3 lhi.py --lang en --no-systemd --format json > report.json
```

Russian is the default. Metric IDs remain stable across languages. Use --help for options.
Exit codes in descending priority are 2 CRIT, 1 WARN, 3 UNKNOWN, 0 OK.
Invalid arguments also return 2 with diagnostics on stderr. Check individual JSON checks
for incomplete data even when a higher severity wins.

| Metric | WARN | CRIT |
|---|---:|---:|
| CPU busy including steal, excluding iowait | 85% | 95% |
| I/O wait | 10% | 25% |
| 5-minute load per logical CPU | 1 | 2 |
| RAM excluding MemAvailable | 85% | 95% |
| Swap used | 70% | 90% |
| Disk and inode usage | 80% | 90% |
| Failed systemd units | 1 | — |

Thresholds are inclusive. --warn and --crit adjust disk and inode thresholds only.
CPU samples span one second by default. Swap occupancy alone does not prove memory
pressure. Container metrics can reflect the host. Use --no-systemd when appropriate.
Only / is checked by default. Repeated --path options replace this list.
Use local paths only. A stalled NFS mount can block statvfs indefinitely.
Reports may contain kernel version, paths and unit names. Review before sharing.

Run tests with `python3 -m unittest -v`. Contributions should include a regression
test and sanitized examples. Do not post production logs or credentials.

## 0.4.0 · Offline deployment

Copy lhi.py and SHA256SUMS from the same release. No package downloads at runtime.

```sh
grep '  lhi.py$' SHA256SUMS | sha256sum -c -
umask 077
python3 lhi.py --network --io --interval 5 --format json > before.json
python3 lhi.py --network --io --interval 5 --format json > after.json
python3 lhi.py --compare before.json after.json --lang en --format html > changes.html
```

Capture the second report after the event on the same host with matching options.
Comparison is offline and reports changed states and values only, including additions
and removals (UNKNOWN). Overall status covers changes only. Check the original reports
for unchanged critical conditions. Percentage deltas are percentage points.

- --network reads default routes and link MTUs via iproute2. An up link below 1280 triggers WARN. This is not path MTU discovery. --route 127.0.0.1 queries a route without sending probes.
- --dns localhost uses getent ahosts, including hosts files and configured resolvers.
- --cert reads the first local PEM certificate. --tls localhost:443 connects to that explicit destination. Both need openssl and check expiry only (WARN within 30 days, CRIT within 7). No identity or chain validation, no STARTTLS.
- --containers docker uses the local Unix socket. Repeat with podman for local CLI mode. Unhealthy containers, abnormal exits and selected failed states trigger WARN.
- --password root reads local password expiration via chage (WARN within 14 days, CRIT when due or forced). No hashes are collected.
- --io samples /proc/diskstats without writes. Read/write IOPS, throughput, await and busy time are per device. Do not sum partitions with parent disks. Busy ≥95% is advisory.

Optional commands and privileges vary. Use only approved internal targets. Reports may contain sensitive system details. Keep them private.

## 0.3.0 diagnostics

```sh
# ALT Linux (RPM)
python3 lhi.py --lang en --rpm --journal --sensors --fanotify --interval 5 --format html > report.html
# Astra Linux (dpkg)
python3 lhi.py --lang en --journal --sensors --fanotify --interval 5 --format html > report.html
```

Use Python 3.9+. Distribution labels come from /etc/os-release. ALT and Astra detection is fixture-tested only.

- Linux MD arrays are checked by default via sysfs. Missing members trigger CRIT, ongoing sync without degradation triggers WARN. Hardware RAID and ZFS are outside scope.
- hwmon temperatures use device max and crit limits. Readings without either limit are UNKNOWN.
- Kernel summary counts up to 200 recent err-or-higher journal entries from this boot without exporting raw messages. Journal permissions apply.
- RPM flags distinct versions per name and architecture, excluding common parallel kernel packages and keys. Review before taking action. No packages are changed.
- fanotify lists up to 20 visible holders or processes named like kesl and klnagent. File descriptors alone do not prove scanning or latency. Restricted procfs visibility can hide processes silently.
- Dashboard cards summarize the full sample. Search and filters affect table rows only. Review package names, process names and PIDs before sharing.

## 0.2.0 diagnostics

```sh
python3 lhi.py --lang en --interval 5 --format html > report.html
python3 lhi.py --lang en --smart /dev/sda --smart /dev/nvme0
python3 demo.py > demo.html
```

- SMART is opt-in. Specify existing whole devices. Requires smartmontools with JSON support and device permissions. No self-test is started. Standby, permission errors or unsupported devices may return UNKNOWN. A pass cannot predict future failures.
- NFS uses /proc/self/mountstats in the current namespace. Estimated retransmissions sum positive differences between transmissions and operations. Major timeouts trigger WARN even if historical. No server probes or mount traversal. Do not pass NFS paths to --path.
- Tasks D and Z count visible process leaders with matching PID, start time and state at both observations. This does not establish a permanent hang. The kernel oom_kill count is cumulative since boot. A nonzero value stays WARN until reboot.
- Per-interface receive/transmit errors and drops are deltas. A positive delta triggers WARN. Counter resets return UNKNOWN. Interfaces removed during the sample are omitted.
- Reports may include PID, interface, mount and device names. HTML works offline. Printing includes only visible rows. demo.py uses synthetic data.
