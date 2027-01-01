# Linux Health Inspector v0.4.0

Copy lhi.py and SHA256SUMS into your internal network. Python 3.9+ only, no pip or internet access required for base checks.

- Compare two JSON snapshots offline. Changed values, additions and removals are available in text, HTML and JSON.
- Sample disk read/write throughput, IOPS, await and busy time without benchmark writes.
- Inspect default routes, route selection and interface MTU. Resolve explicit names via NSS.
- Check expiry of a local PEM or the leaf certificate of an explicitly requested TLS endpoint. This does not validate trust or identity.
- Summarize local Docker and Podman state. Read local account expiration policy for passwords via chage.

Read README.ru.md for examples and optional system commands. Reports can include internal addresses and user names. Keep them private.
