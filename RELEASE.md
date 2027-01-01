# Linux Health Inspector v0.3.0

- Linux MD software RAID health and sync status via sysfs, enabled by default.
- Optional hwmon temperatures with sensor-specific limits (`--sensors`).
- Current-boot kernel error categories (`--journal`).
- Read-only RPM parallel-version check grouped by architecture (`--rpm`).
- Visible fanotify descriptor counts and KESL process names (`--fanotify`).
- Offline dashboard with resource cards, thresholds, distribution labels and search.

Run `python3 lhi.py --sensors --journal --fanotify --format html > report.html`.
For RPM systems add `--rpm`. See README.ru.md for ALT Linux and Astra Linux examples.
Native ALT and Astra validation is pending. Limited permissions can produce UNKNOWN or partial results.
An open fanotify descriptor does not establish a performance problem.

The demo contains synthetic values only. Verify the archive and demo with `sha256sum -c SHA256SUMS`.
