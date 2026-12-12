# sysupdate-tools

Lightweight tools for running `systemd-sysupdate` in software deployment workflows.

## Convention

All hooks follow a single convention: **component name == service unit name**.

- A component defined under `/etc/sysupdate.<name>.d/` maps to `<name>.service`.
- No routing table is required; if `<name>.service` does not exist, the hook logs an explicit error instead of failing silently.

## Layout

```text
sysupdate-tools/
├── apply/                                 # Varlink notification consumer (systemd >= v262)
│   ├── sysupdate-apply.py                 # Zero-dependency, socket-activated (Accept=yes)
│   ├── sysupdate-apply.socket
│   ├── sysupdate-apply@.service
│   └── varlink-lib/                       # Alternative using PyPI `varlink` (Accept=no)
│       ├── sysupdate-apply.py
│       ├── io.systemd.SysUpdate.Notify.varlink
│       ├── sysupdate-apply.socket
│       └── sysupdate-apply.service
├── watch/                                 # Inotify + inode reconciliation watcher (any systemd)
│   ├── watch-sysupdate.py
│   └── sysupdate-watch.service
└── examples/                              # Declarative deployment & canary configs
    ├── transfers/
    │   ├── 10-caddy-file.transfer         # Single binary (Type=url-file -> regular-file)
    │   └── 10-caddy-dir.transfer          # Package tree (Type=url-tar -> directory)
    ├── nginx/
    │   └── canary.conf                    # 4096-bucket canary routing + access log format
    └── caddy/
        └── Caddyfile                      # Equivalent Caddy canary routing
```

## Components

### `apply/` — Varlink Notification Hook (systemd >= v262)

Listens on `/run/systemd/sysupdate/notify/` for `io.systemd.SysUpdate.Notify.OnCompletedUpdate` broadcasts emitted by `systemd-sysupdate` after an update finishes installing. On each notification it runs `systemctl daemon-reload` and triggers `systemctl try-reload-or-restart <component>.service`.

- **Default (`apply/sysupdate-apply.py`)**: Pure Python 3.12+ standard library. Uses `Accept=yes` socket activation (`sysupdate-apply@.service`), spawning one short-lived process per connection.
- **Alternative (`apply/varlink-lib/`)**: Persistent daemon built with the PyPI `varlink` package (`Accept=no`, requires the accompanying `.varlink` IDL file).

Install (zero-dependency variant):

```bash
install -m 0755 apply/sysupdate-apply.py /usr/local/bin/sysupdate-apply.py
install -m 0644 apply/sysupdate-apply.socket apply/sysupdate-apply@.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sysupdate-apply.socket
```

Verify without installing an update:

```bash
SYSTEMD_SYSUPDATE_FORCE_NOTIFY=1 systemd-sysupdate update
# or invoke the socket directly:
varlinkctl call /run/systemd/sysupdate/notify/io.example.apply \
    io.systemd.SysUpdate.Notify.OnCompletedUpdate '{"component":"caddy"}'
```

### `watch/` — Inotify Symlink Watcher (Any systemd version)

For hosts running systemd `< v262` (or when you prefer reacting to the actual `CurrentSymlink=` flip rather than a notification broadcast):

- Polls `/etc/sysupdate.*.d/*.transfer` (override with `SYSUPDATE_DEFS_GLOB`) to discover components and resolve `[Target] Path=` + `CurrentSymlink=`.
- Uses `inotify` (`IN_MOVED_TO | IN_CREATE`) strictly as a doorbell, then reconciles each symlink's own `lstat().st_ino` against persisted state in `/run/sysupdate-watch` (override with `SYSUPDATE_WATCH_STATE_DIR`).
- Automatically selects `systemctl restart` when the symlink points to a directory (`url-tar`) and `systemctl try-reload-or-restart` when it points to a regular file (`url-file`).
- Recovers from missed events during watcher downtime, `IN_Q_OVERFLOW`, and deleted/recreated target directories (`IN_IGNORED`).

Requires Python `>= 3.11` and the `inotify` package (declared via PEP 723 metadata; runnable with `uv run watch/watch-sysupdate.py`).

Install:

```bash
install -m 0755 watch/watch-sysupdate.py /usr/local/bin/watch-sysupdate.py
install -m 0644 watch/sysupdate-watch.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sysupdate-watch.service
```

### `examples/` — Transfer Rules & Canary Routing

- `examples/transfers/`: Reference `.transfer` definitions for both single-binary (`url-file`) and full-directory (`url-tar`) deployments.
- `examples/nginx/canary.conf` & `examples/caddy/Caddyfile`: 4096-bucket canary routing based on the first 3 hex digits of `%m` (Machine ID) in the request URL (`https://pkgmirror.internal/pkgs/caddy/%m`).
