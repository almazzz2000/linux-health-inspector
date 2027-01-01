# Linux Health Inspector v0.2.0

A single-file Linux diagnostic utility with no Python package dependencies.

- Check explicit disks with smartctl JSON and report unavailable drives separately.
- Read NFS client operation counts, estimated retransmissions and major timeouts from procfs.
- Compare uninterruptible and zombie processes across two samples using PID and start time.
- Report kernel OOM kill count since boot and RX/TX error and drop deltas.
- Filter, search and print offline HTML reports. Generate a synthetic sample with demo.py.

Run `python3 lhi.py --interval 5`. For SMART use `python3 lhi.py --smart /dev/sda`
with smartmontools and appropriate device permissions. SMART is opt-in.
The default run includes new checks, so exit codes may change on the same host.
Read the README before integrating into alerting.
