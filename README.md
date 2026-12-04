# pimon: Raspberry Pi fleet monitoring

## Purpose

`pimon` monitors any number of Raspberry Pis (built and tested against the Pi 4B)
from one dashboard. It is phase 1 of a wider admin/monitor/update platform; the
agent API is the place later administration and update actions will hang off.

```
┌──────────────┐   HTTPS/HTTP + bearer token   ┌────────────────────────────┐
│ Pi: agent    │◀──────────── poll every 5 s ──│ hub                        │
│ :9101        │                               │  • poller (async, httpx)   │
└──────────────┘                               │  • SQLite history          │──▶ browser :8080
┌──────────────┐                               │  • REST API + dashboard    │
│ Pi: agent    │◀──────────────────────────────│                            │
└──────────────┘          … N nodes            └────────────────────────────┘
```

- **Agent** (`pimon-agent`, one per Pi): samples on background threads and serves
  the latest snapshot. It has no state and no disk writes.
- **Hub** (`pimon-hub`, one per fleet): polls every agent, keeps history in
  SQLite, flags offline nodes, and serves the dashboard. It can run on one of the
  Pis or on any Linux box.

### What is collected

| Area | Readings | Source |
|---|---|---|
| Identity | model, decoded revision code (board, SoC, RAM, maker, PCB rev), serial, OS, kernel, arch | device tree, `/proc/cpuinfo`, `/etc/os-release` |
| Firmware | VideoCore firmware version, bootloader EEPROM version, ARM/GPU memory split | `vcgencmd` |
| Power | throttle state: under-voltage, frequency cap, throttling, soft temp limit (now and since boot); core/SDRAM rail voltages | `vcgencmd get_throttled`, `measure_volts` |
| Clocks | arm, core, h264, isp, v3d, uart, pwm, emmc, pixel, vec, hdmi, dpi | `vcgencmd measure_clock` |
| Thermal | SoC temp, all thermal zones, cooling devices (fan overlays), hwmon fans | `vcgencmd`, `/sys/class/thermal`, `/sys/class/hwmon` |
| CPU | total and per-core %, load 1/5/15, frequency, time split, context switches/s, interrupts/s | `psutil` |
| Memory | RAM, buffers/cache, swap | `psutil` |
| Storage | per-filesystem usage; per-disk read/write throughput, IOPS, busy %; SD card identity (CID, manufacturer, date) | `psutil`, `/sys/block` |
| Network | per-interface state, speed, MTU, addresses, rx/tx rate and totals, errors/drops; Wi-Fi link quality/signal/noise | `psutil`, `/proc/net/wireless` |
| Processes | count by state, top 10 by CPU and by memory | `psutil` |
| System health | failed systemd units, reboot-required flag, logged-in users, pending apt upgrades (with versions) | `systemctl`, `apt list --upgradable` |

The hub keeps history for: CPU %, load, CPU frequency, SoC temp, memory %,
swap %, root disk %, network rx/tx, disk read/write, core voltage, throttled flag,
ARM/core clocks and Wi-Fi signal.

## Prerequisites

- Raspberry Pi OS Bookworm or later (Python ≥ 3.11), or Debian/Ubuntu for the hub
- `python3-venv` (the installer adds it if missing)
- Network reachability from hub to each agent on TCP 9101, and from browsers to
  the hub on TCP 8080. If ufw is active, `install.sh` opens these for you (see
  [Firewall](#firewall-ufw)).
- During install, either internet access to PyPI or an offline wheelhouse built
  with `deploy/build-wheelhouse.sh` (see below)
- SSH access to each Pi. No screen, keyboard or Wi-Fi is needed.

## Usage

### Install an agent (on each Pi)

```bash
git clone <this repo> ~/pimon      # or rsync the checkout over
cd ~/pimon
sudo deploy/install.sh --role agent --allow-from <hub-ip>   # --dry-run to preview
sudo cat /etc/pimon/agent.token                # needed by the hub
```

### Install the hub (once)

```bash
sudo deploy/install.sh --role hub               # opens 8080 to the LAN subnet if ufw is active
# for each Pi, store its token on the hub host:
sudo install -m 640 -o root -g pimon /dev/stdin /etc/pimon/tokens/pi-01.token <<<'<token>'
sudo nano /etc/pimon/hub.yaml                  # add the node under nodes:
/opt/pimon/venv/bin/pimon-hub hash-password    # optional: enable dashboard login
sudo /opt/pimon/venv/bin/pimon-hub check-config --config /etc/pimon/hub.yaml
sudo systemctl restart pimon-hub
```

Open `http://<hub-host>:8080/`.

Re-running `install.sh` upgrades the package in place and never overwrites
existing config or tokens.

### Firewall (ufw)

The fleet Pis run ufw with a default-deny inbound policy. Without an allow rule
the hub and agents drop connections silently, so the dashboard just times out.
When ufw is **installed and active**, `install.sh` adds the rule the role needs.
It never enables ufw itself, because that could cut off SSH.

| Role | Rule added | Source |
|---|---|---|
| hub | `<listen_port>/tcp` (8080) | `--allow-from CIDR`, default: the subnet of the default-route interface, e.g. `192.168.1.0/24` |
| agent | `<listen_port>/tcp` (9101) | `--allow-from <hub-ip>` only. Without it no rule is added and the installer warns |

- The port comes from the installed `/etc/pimon/<role>.yaml`, so a changed
  `listen_port` is honoured.
- A hub polling an agent **on the same Pi** goes over loopback, which ufw
  already allows, so install that agent without `--allow-from`. Using
  `http://127.0.0.1:9101` as its node URL makes this explicit.
- `--allow-from 0.0.0.0/0` is refused. `--no-firewall` skips this step entirely.
- Re-runs are safe: ufw skips rules that already exist.

Manual equivalent, and how to check:

```bash
sudo ufw allow from 192.168.1.0/24 to any port 8080 proto tcp comment 'pimon hub dashboard'   # hub
sudo ufw allow from <hub-ip> to any port 9101 proto tcp comment 'pimon agent (hub only)'      # each agent
sudo ufw status numbered
```

A connection that times out (curl exit code 28) rather than being refused
points to the firewall. `ss -tlnp | grep -E ':(8080|9101)'` confirms the
service itself is listening.

### `install.sh` options

| Flag | Default | Description |
|---|---|---|
| `--role agent\|hub` | required | What to install |
| `--allow-from ADDR` | hub: LAN subnet; agent: none | Source IP/CIDR for the ufw rule |
| `--no-firewall` | off | Leave ufw untouched |
| `--wheelhouse DIR` | unset | Offline install from a wheelhouse |
| `--dry-run` | off | Print actions only |

### Development

```bash
uv venv .venv && uv pip install -r requirements-dev.txt -e .
.venv/bin/pytest
.venv/bin/ruff check src tests && .venv/bin/black --check src tests
.venv/bin/pimon-agent --once            # print a full snapshot as JSON
```

The agent runs on non-Pi Linux too; Pi-only readings come back as `null` and the
dashboard hides them.

### API

| Component | Endpoint | Auth |
|---|---|---|
| agent | `GET /healthz` | none |
| agent | `GET /api/v1/info` (static identity), `GET /api/v1/metrics` (live snapshot) | `Authorization: Bearer <token>` |
| hub | `GET /healthz` | none |
| hub | `GET /api/nodes`, `GET /api/nodes/{name}`, `GET /api/nodes/{name}/history?metrics=a,b&minutes=60` | Basic (if `auth` set) |
| hub | `GET /api/docs`: OpenAPI UI | Basic (if `auth` set) |

## Configuration reference

### Agent: `/etc/pimon/agent.yaml`

| Key | Default | Description |
|---|---|---|
| `listen_host` | `0.0.0.0` | Bind address |
| `listen_port` | `9101` | Bind port |
| `token_file` | `/etc/pimon/agent.token` | Bearer token (≥ 32 chars, mode 640) |
| `sample_interval_s` | `5` | Fast metric sampling period |
| `slow_interval_s` | `60` | systemd / users / reboot-required period |
| `updates_interval_s` | `3600` | `apt list --upgradable` period |
| `tls_certfile` / `tls_keyfile` | unset | Serve HTTPS directly |
| `log_level` | `info` | uvicorn log level |

### Hub: `/etc/pimon/hub.yaml`

| Key | Default | Description |
|---|---|---|
| `listen_host` / `listen_port` | `0.0.0.0` / `8080` | Dashboard bind |
| `database` | `/var/lib/pimon/hub.db` | SQLite history file |
| `poll_interval_s` | `5` | Agent polling period |
| `info_refresh_s` | `600` | How often static info is re-fetched |
| `request_timeout_s` | `4` | Per-request timeout to agents |
| `retention_days` | `7` | History retention (pruned hourly) |
| `auth.username` / `auth.password_hash` | unset | Dashboard Basic auth; hash from `pimon-hub hash-password` |
| `tls_certfile` / `tls_keyfile` | unset | Serve the dashboard over HTTPS |
| `nodes[].name` | n/a | Unique node name (`[A-Za-z0-9_.-]`) |
| `nodes[].url` | n/a | Agent base URL |
| `nodes[].token_file` | n/a | That agent's token |
| `nodes[].ca_file` | unset | CA bundle for agents with private-CA certs |
| `nodes[].verify_tls` | `true` | Only disable for local testing; logged loudly |

## Security notes

- Agents require a bearer token on every metrics call, and tokens live in
  root-owned 640 files. Firewall TCP 9101 on each Pi to the hub's address only
  (`install.sh --allow-from <hub-ip>` does this when ufw is active).
- Traffic is plain HTTP unless you set the TLS keys. On anything other than a
  trusted LAN, give agents and hub certificates from your private CA (TLS ≥ 1.2,
  SANs set) and point `nodes[].ca_file` at the CA.
- Dashboard auth is off until `auth` is set, and the hub logs a warning at startup.
- Both services run as the unprivileged `pimon` user under systemd sandboxing.
  The agent is read-only; nothing in phase 1 changes a Pi's state.

## Capacity

At 5 s polling, each node adds about 17 metrics × 17,280 samples a day to
SQLite (≈ 60 MB per node per week). If the hub runs on an SD card, raise
`poll_interval_s` or lower `retention_days`, or better, put `/var/lib/pimon` on
USB/NVMe storage.
