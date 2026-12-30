# Gluetun VPN Daemon (Managed OCI Service)

Managed `qmcgaw/gluetun` container for Bazarr+ `egress_proxy` routing.

- Runs with `read_only_rootfs: true`, `CapDrop: ["ALL"]`, `CapAdd: ["NET_ADMIN"]`, and `/dev/net/tun` only (disclosed via the `vpn_tunnel` permission).
- Stores persistent server metadata and runtime secret files under `/data` (`STORAGE_FILEPATH=/data/servers.json`, `/data/secrets/*`), with `/tmp` backed by `tmpfs`.
- Never exposes VPN credentials or proxy passwords in `docker inspect` environment variables.
- Installed and configured automatically from the Gluetun VPN plugin setup wizard.
