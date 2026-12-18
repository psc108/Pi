# pimon: Raspberry Pi fleet monitoring

## Purpose

`pimon` monitors and manages any number of Raspberry Pis (built and tested
against the Pi 4B) from one dashboard: live readings and history, service
control, pimon and OS updates, hardware stress tests, and a cluster of Pis in
ordered groups, with sign-in through an Authelia front door.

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

### What's built so far

| Area | What it does | Details |
|---|---|---|
| Monitoring | Agent on each Pi, hub polls every 5 s; SQLite history; fleet and per-node dashboard; offline and throttling flags | [What is collected](#what-is-collected) |
| Service control | unbound start/stop/reload, cache flush, live stats, config and DNS records editing with backups and rollback | [Service control](#service-control-unbound) |
| pimon updates | Check for and deploy a pimon commit on a node from the dashboard | [Deploying updates](#deploying-updates-from-the-dashboard) |
| OS updates | Refresh, upgrade, restart outdated services, reboot | [OS updates](#os-updates-from-the-dashboard) |
| Failed units | Every failed systemd unit across the fleet, why and when it failed, its log; restart or clear it | [Failed units](#failed-units) |
| Stress test | CPU, memory, storage and network each held within 1% of the node's rated maximum, then a burn-in stability soak | [Stress test](#stress-test-from-the-dashboard) |
| Assessments | Every stress run kept on the hub by node and board serial; new Pis assessed automatically when they join | [Assessment records](#assessment-records) |
| Cluster | Ordered groups; new Pis added with a one-time join code (`install.sh --join`) | [Groups and adding Pis](#groups-and-adding-pis) |
| Disk images | Raspberry Pi OS (official list), uploads or your own folder of images, written to an SD card or SSD attached to any node; verified, then set up to join the cluster or to stand alone on first boot, with an optional profile of kernel, boot and system settings (SSD/NVMe boot, containers, overclock…) | [Disk images](#disk-images-writing-sd-cards-and-ssds) |
| Wi-Fi | Each radio (onboard or USB) as a client, an access point and/or a monitor, in any combination its driver allows; network scan and channel survey; regulatory country | [Wi-Fi](#wi-fi-client-access-point-and-monitor) |
| Kismet | Wireless capture (Wi-Fi/Bluetooth) on a node's radio, started/stopped from the dashboard and shown in a frame through the front door; Kismet owns the adapter while it runs and hands it back after | [Kismet](#kismet-wireless-capture) |
| Router | Administer a BT/EE Smart Hub over USP (TR-369): device info, connected clients, Wi-Fi on/off/rename/password, reboot, port forwarding, the firewall rule editor, per-device internet blocking with timed pauses and recurring access schedules, data-usage analytics, an internet speed test, and config snapshot/restore, from the node on its LAN | [Router](#router-btee-smart-hub) |
| Catalogue | Install software on any Pi in the fleet from a page of ready-made items, with a form for each one's settings; live log, service check, firewall rules, removal | [Catalogue](#catalogue-installing-software) |
| Map | Kiwix map ZIMs (OpenStreetMap, any country) drawn on the dashboard: coordinates under the pointer in decimal, degrees-minutes-seconds and OS grid; click for a point's details, right-click for copy, measure, markers; go to a place, postcode, coordinates or grid reference; latitude/longitude grid lines; Great Britain's postcodes (OS Code-Point Open); traffic lights and speed, red-light, ANPR and CCTV cameras (OpenStreetMap); Meshtastic and MeshCore nodes and LoRaWAN gateways (public maps) | [Map](#map) |
| Front door | `deploy/frontdoor.sh`: HTTPS from the cluster's own CA, Authelia sign-in (password + TOTP), roles viewer/operator/admin; local-only password login as the fallback | [Front door](#front-door-https-and-sign-in) |

Planned next, for when the three new Pi 4s arrive and pi-dns1 becomes the
front door:

- Moving the hub: a stable hub name, renaming a node while keeping its
  history, group, audit and assessments, hub backup/restore onto new
  hardware, and agents' firewall rules updated from the hub.
- Agent TLS, issued by the hub's CA at join.
- Cluster-wide updates, one group at a time: deploy pimon, upgrade the OS,
  restart outdated services, reboot if needed, wait for health, and stop on a
  failure. Pis in a group update together; the hub's own Pi goes last.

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
| `--enable-control` | off | Agent only: install the root helper and an admin token (see [Service control](#service-control-unbound)) |
| `--with-kismet` | off | Also install Kismet for the Kismet card (implies `--enable-control`) |
| `--with-router` | off | Also install the router deps and enable the Router card (implies `--enable-control`); see [Router](#router-btee-smart-hub) |
| `--wheelhouse DIR` | unset | Offline install from a wheelhouse |
| `--join URL` / `--code CODE` / `--name NAME` | unset | Add this Pi to a hub with a join code (see [Groups and adding Pis](#groups-and-adding-pis)) |
| `--ca-fingerprint SHA256` | unset | With an `https://` join URL: fetch the cluster CA from `http://<hub>/ca.crt`, check its fingerprint, and trust it |
| `--dry-run` | off | Print actions only |

### Service control (unbound)

The dashboard can manage services on a node, starting with unbound: start, stop,
restart, reload, flush the cache (all or one zone), show live query statistics,
and edit its config. Config is edited either in **Records** forms (local DNS
records, local zones, forwarding/DNS-over-TLS, access control) or as raw text.

```
browser ──Basic auth + X-Pimon-Request──▶ hub ──admin token──▶ agent (user pimon, read-only FS)
                                                                  │ /run/pimon/helper.sock (0660 root:pimon)
                                                                  ▼
                                                 pimon-helper@.service (root, one process per request)
                                                 acts ONLY on services/files in /etc/pimon/helper.yaml
```

Every config save goes through the same steps on the Pi:

1. Refuse if the file changed since the dashboard loaded it (sha256 check).
2. Back up the current file to `/var/lib/pimon-helper/backups/<service>/`.
3. Write the new file atomically, then run `unbound-checkconf`. If that fails,
   the old file is put back and nothing else happens.
4. Reload or restart (your choice, or neither), then check the unit is still
   active. If it isn't, restore the old file, restart on it, and report the
   journal.

The Records forms write `/etc/unbound/unbound.conf.d/pimon-records.conf` in a
fixed layout. The hub validates every value (names, IPs, TXT text, upstreams)
before anything is sent, so form input cannot inject other directives. The raw
`custom` file (`pimon-custom.conf`) takes anything unbound accepts. Your
existing `unbound.conf` is never touched; Debian's includes
`unbound.conf.d/*.conf`.

**Enable it on a node:**

```bash
# on the Pi (re-running is safe; existing config and tokens are kept)
sudo deploy/install.sh --role agent --enable-control
sudo cat /etc/pimon/agent-admin.token

# on the hub host: store it next to the monitoring token
sudo install -m 640 -o root -g pimon /dev/stdin /etc/pimon/tokens/pi-dns1.admin.token <<<'<admin token>'
sudo nano /etc/pimon/hub.yaml   # node: admin_token_file: /etc/pimon/tokens/pi-dns1.admin.token
                                # and set auth: (control stays off without it)
sudo systemctl restart pimon-hub
```

Query statistics and cache flushes use `unbound-control`, which needs
`remote-control` enabled in unbound (Debian ships this on a Unix socket). The
History tab lists every change made from the dashboard, with the user and the
result. To roll back by hand, copy a file from the backups directory and reload.

To manage another service, add it to `/etc/pimon/helper.yaml` with
`kind: generic`, its unit, its config files and a `validate_command`. It gets
start/stop/restart/reload and raw editing.

### The node page's Management cards

Each node page starts with a **Management** row: one card per controlled
service (e.g. unbound) and, for admins, **OS updates**, **Stress test**,
**Write image**, **pimon updates**, **Wi-Fi** and **Kismet**. A card is left out only when the node
doesn't have that feature (an older agent, or turned off in its helper.yaml).

If a card's status can't be fetched on one refresh, the card stays, showing
its last status with an orange **Couldn't refresh:** line giving the reason;
a card that has never loaded shows **Status unavailable**. Both clear by
themselves on the next good refresh (every 10 seconds). If they persist, see
[Troubleshooting](#troubleshooting).

### Deploying updates from the dashboard

The node page's **Management** row has a **pimon updates** card next to the
service cards. Its page has two buttons:

- **Check for updates:** runs `git fetch` in the node's checkout, then lists the
  new commits and changed files.
- **Deploy &lt;sha&gt;:** asks for a second click, then:
  1. Fast-forwards the checkout to exactly that commit (as the checkout's owner).
  2. Re-runs `install.sh` as root for the roles this node has:
     `--role agent --enable-control` if `/etc/pimon/agent.yaml` exists, then
     `--role hub` if `/etc/pimon/hub.yaml` exists.

The deploy runs as its own systemd unit (`pimon-deploy.service`), so it
survives `pimon-agent` and `pimon-hub` restarting. The page shows the live log
and reconnects by itself. Nobody is asked for a password: git runs as the
checkout owner (`systemd-run --uid`) and the root helper runs `install.sh`.

A deploy is refused, with the reason shown, when:

- the checkout has uncommitted changes to tracked files,
- the checkout has local commits that are not on the remote branch, or
- the target commit is not on the remote branch.

`install.sh --enable-control` adds the `deploy:` section to `helper.yaml` for
the checkout it is run from. Run it once by hand after pulling this version;
later updates can come from the dashboard. The log of the last deploy is in
`/var/lib/pimon-helper/deploy/deploy.log`, and `journalctl -u pimon-deploy`
has it too. Rolling back means pushing a revert commit and deploying it.
After a deploy to the hub, any dashboard tab that was already open shows a
bar, **pimon was updated on the hub**, with a **Reload** button: open pages
keep running the version they loaded until reloaded.

### OS updates from the dashboard

The **OS updates** card shows each node's OS, kernel, pending package count and
whether a reboot is needed. Its page has three buttons:

- **Check for updates:** runs `apt-get update`, then a dry run of the upgrade
  (`apt-get -s full-upgrade`). It lists every package that would be upgraded,
  newly installed or removed, plus anything kept back. It warns when kernel or
  firmware packages are included and when packages would be removed. Nothing
  is changed.
- **Upgrade N packages:** asks for a second click, then runs
  `dpkg --configure -a` and `apt-get -y full-upgrade` non-interactively,
  keeping any config files you have edited (`--force-confold`).
- **Reboot:** asks for a second click, then reboots 5 seconds later. It is
  highlighted when `/run/reboot-required` exists. The page waits for the node
  to come back and confirms the new boot.

After an upgrade, services that were already running keep the *old* copies
of upgraded libraries (e.g. OpenSSL) until they restart, security fixes
included. The page lists them under **Running outdated code**: the helper
finds processes whose memory still maps deleted libraries or binaries, and
groups them by systemd service. Tick the ones to restart and confirm. Each
service is restarted in turn, and what it interrupts is spelled out first
(unbound: DNS pauses; NetworkManager: the network drops for a few seconds).
Some are listed but never restarted from here: D-Bus (reboot instead) and
login sessions or per-user services (log out and in). Only services the scan
currently reports can be restarted, so this is not a general "restart any
unit" button.

Like deploys, check and upgrade run as their own systemd unit
(`pimon-os.service`), with a live log on the page. An upgrade can restart
services, pimon included; the page reconnects by itself. A reboot takes the
node's services offline for a minute or two (on `pi-dns`, that includes DNS
and this dashboard). A check or upgrade is refused while a pimon deploy is
running, and vice versa for reboots.

OS updates are on by default once `--enable-control` is set up. To turn them
off, or to stop the dashboard rebooting a node, set this in `helper.yaml`:
`os_updates: {enabled: false}` or `os_updates: {allow_reboot: false}`.

### Failed units

Each agent checks `systemctl --failed` once a minute (no privileges needed)
and reports, for every failed unit, its description, **why** it failed
(systemd's `Result`: exited with an error, crashed, timed out, gave up after
too many restarts, a dependency failed, out of memory…), when, and how often
systemd restarted it. The fleet page counts them in a **Failed systemd units**
tile and on each Pi's card (hover for names); the **Units** button, or
**Logs and restart** on a node page, opens the **Failed units** page, grouped
by Pi.

On Pis with service control (`--enable-control`), admins also get:

- **Log:** `systemctl status` and the unit's journal since boot (last 60
  lines), plus a plain-English note on what the failure reason means and
  whether the unit can be restarted from here.
- **Restart:** clears the unit's failed state and start limit
  (`systemctl reset-failed`; a unit that hit `start-limit-hit` refuses a plain
  restart), runs `systemctl restart`, then checks it is still up a few seconds
  later. If it fails again, the error and its log are shown on the page.
- **Clear:** `systemctl reset-failed` only. Use it for a one-off failure you
  have already dealt with; nothing is started.

The helper acts only on a unit systemd reports as failed *at that moment*, so
this is not a general "restart anything as root" switch. Some failed units are
never restarted from here, only cleared: per-connection instances of
socket-activated services (e.g. a `pimon-helper@…` request that timed out),
`.scope`/`.slice`/`.device` units, units that refuse manual start, D-Bus,
login consoles and user session managers, and pimon's own jobs (start those
again from their card). The page says which and why. Every restart and clear
is in the audit log. The list is re-read right after an action, so a fixed
unit drops off at the hub's next poll.

To turn the actions off on a node: `units: {enabled: false}` in its
`helper.yaml`. Viewing the list stays available.

### Front door: HTTPS and sign-in

`deploy/frontdoor.sh` turns the hub's Pi into the cluster's front door:

```
browser ──https──▶ NGINX :443 ──is this person signed in?──▶ Authelia 127.0.0.1:9091
                      │ Remote-User / Remote-Groups + X-Pimon-Proxy-Secret
                      └──────────────▶ pimon hub 127.0.0.1:8080
```

| Name | What it is |
|---|---|
| `pimon.pi.home.arpa` | the dashboard |
| `auth.pi.home.arpa` | the Authelia sign-in page |
| `pi.home.arpa` | the cluster's domain (`--domain`). `home.arpa` is reserved for home networks (RFC 8375), and browsers treat it as a real domain, unlike a made-up `.home` |

What it sets up, all on the front-door Pi:

1. **The cluster CA.** A root key (ECDSA P-384, 10 years, encrypted with a
   passphrase you choose) and an issuing CA (P-256, 5 years). Both may only
   vouch for names under `pi.home.arpa`: even if a key leaked, nothing it
   signed would be trusted for any other site. Kept in `/etc/pimon/ca/`
   (root only); the root certificate is published as
   `/etc/pimon/pi.home.arpa-root-ca.crt` and at `http://pimon.pi.home.arpa/ca.crt`.
2. **A certificate** for both names (P-256, 397 days).
3. **Authelia** `v4.39.28`, downloaded from GitHub and checked against a pinned
   SHA-256. It requires a password and TOTP. You add the first user, in
   group `admins`, when the script asks.
4. **The proxy secret** (`/etc/pimon/proxy.secret`), and `proxy_auth` plus
   `ca_file` in hub.yaml. The hub then restarts.
5. **NGINX**: http redirects to https; everything except `/api/join` and
   `/healthz` needs a signed-in person. API calls with an expired session
   get a 401, and the dashboard reloads to sign in again.
6. **ufw**: 80 and 443 open to the LAN.

**Run it** on the hub's Pi, from the repository:

```bash
sudo ./deploy/frontdoor.sh                      # asks for the CA passphrase and your user
sudo ./deploy/frontdoor.sh --stage /tmp/fd     # preview: writes the files under /tmp/fd only
```

It is safe to re-run: it keeps the CA, Authelia's secrets and users, and
the proxy secret. It renews the certificate when 30 days or fewer remain,
which needs no passphrase. **Re-run it after deploying a pimon version that
changes the NGINX site** (the commit message says so; disk image uploads
were one), since a dashboard deploy doesn't touch NGINX.

**Then, once:**

1. **DNS.** On the unbound Records page in pimon, add a local zone
   `pi.home.arpa` (type `static`) and A records for `pimon.pi.home.arpa` and
   `auth.pi.home.arpa` pointing at the front-door Pi. When the hub moves,
   only these records change.

   **Pi-hole in front of unbound?** Pi-hole answers every `*.home.arpa`
   name itself (`local=/home.arpa/` in its dnsmasq config) and returns
   "not found" without asking unbound. Send the cluster's zone on to
   unbound (`5335` is unbound's `port:`), then restart Pi-hole:

   ```bash
   sudo pihole-FTL --config misc.dnsmasq_lines '["server=/pi.home.arpa/127.0.0.1#5335"]'
   sudo systemctl restart pihole-FTL
   ```

   That setting is a list and the command replaces it: if
   `sudo pihole-FTL --config misc.dnsmasq_lines` already shows lines,
   keep them in the new list. Pi-hole's own web pages use ports 80 and
   443 too: move them first with
   `sudo pihole-FTL --config webserver.port '8081o,8443os,[::]:8081o,[::]:8443os'`.
2. **Trust the root CA** on each device you browse from. Download
   `http://pimon.pi.home.arpa/ca.crt`, check its SHA-256 fingerprint against
   the one the script printed, then import it as a trusted root (Windows:
   `certmgr.msc` › Trusted Root Certification Authorities; macOS: Keychain
   Access, then *Always Trust*; Firefox: Settings › Certificates › Import;
   Linux: copy it to `/usr/local/share/ca-certificates/` and run
   `update-ca-certificates`).
3. **Sign in** at `https://pimon.pi.home.arpa`. The first time, Authelia asks
   you to register a TOTP app and sends a one-time code by "email": with no
   mail server it is written to `/var/lib/authelia/notification.txt` on the
   Pi (`sudo cat` it).

**People and roles.** Add users to `/etc/authelia/users.yml`, then
`sudo systemctl restart authelia`. Make each password hash with
`authelia crypto hash generate argon2`. Groups map to pimon roles:
`admins` → admin, `operators` → operator, `viewers` → viewer (see
[Security notes](#security-notes)).

**When Authelia is down,** the hub's password login (`auth` in hub.yaml)
still works, from the Pi itself only:
`ssh -L 18080:127.0.0.1:8080 <front-door Pi>`, then `http://127.0.0.1:18080`.

**Adding Pis through the front door.** A join code made at
`https://pimon.pi.home.arpa` gives an `https://` command with
`--ca-fingerprint`. The new Pi fetches the root CA over http, keeps it only
if the fingerprint matches, trusts it, then joins over https.
`/api/join` skips Authelia (a new Pi can't sign in), so the join code is its
credential, as before.

**Lifetimes.** Certificate: 397 days, re-run the script in its last 30
days. Issuing CA: 5 years; to replace it, delete
`/etc/pimon/ca/intermediate.*`, re-run the script and give it the root
passphrase, then re-run with `--renew-cert`. Root: 10 years. The root key is
needed only to replace the issuing CA, so you can move
`/etc/pimon/ca/root.key` (it is encrypted) to offline storage and bring it
back when needed.

### Groups and adding Pis

**Cluster** (top right) is where Pis are grouped and new ones are added.

- **Groups** are ordered. Cluster-wide updates will go one group at a time, in
  that order. Put Pis that do the same job, e.g. two DNS servers, in different
  groups, so one keeps running while the other updates. Groups need dashboard
  `auth` in hub.yaml.
- **Adding Pis**: choose a group, how many Pis the code may add, and how long
  it is valid, then **Create join code**. On each new Pi (Raspberry Pi OS,
  network up, this repository cloned) run the command it shows:

  ```bash
  sudo ./deploy/install.sh --join http://192.168.1.182:8080 --code pmj-…
  ```

  This installs the agent with service control. If ufw is active, it opens
  port 9101 to the hub's address only. It then sends the code and the
  agent's two tokens to the hub. The hub accepts the Pi only after it can
  reach the agent back, at the address the request came from, with those
  tokens. The Pi appears in its group straight away, without a hub restart.
  Use `--name` to pick a node name other than the hostname.
- **Join codes** are shown once. The hub stores only a hash, with an expiry
  and a use count. Revoke unused ones on the Cluster page. Wrong codes are
  rate-limited: 10 failures per address per 10 minutes. `/api/join` is the
  one hub endpoint without dashboard login; the code is the credential. On
  plain HTTP the tokens cross the LAN unencrypted, as the hub's polling
  already does; use TLS on hub and agents if the LAN isn't trusted.
- Joined Pis are kept in the hub database, with their tokens in
  `/var/lib/pimon/nodes/` (0600). Pis in hub.yaml keep working as before and
  can be grouped too. **Remove** on the Cluster page forgets a joined Pi; it
  leaves pimon installed on the Pi itself.
- **Assessment**: with **Stress-test each Pi after it joins** ticked (the
  default), the hub queues a full stress test for every Pi that joins with
  that code: CPU, memory, storage, network (if a peer is known), then the
  node's default burn-in, about 55 minutes. It starts as soon as the Pi is up
  and idle (retried for 6 hours if it is busy, e.g. with an OS upgrade). The
  Cluster page shows each Pi's latest result, and **Assess…** queues one for
  any Pi, such as those in hub.yaml. The network part uses the node's own
  `stress.peer`, else the hub's `stress_peer`; with neither it is left out.

### Assessment records

The hub keeps every finished stress run, whether started by hand, queued
from the Cluster page, or on joining: the results, the rated maximums, the
whole-run temperature, clock and power summary, and the end of the log. Each
is stored against the node name *and* the board serial, so the record of what
a Pi can do survives a rename. The node itself keeps only its latest run.
Runs are never pruned. The stress page lists them under **History**.

### Stress test from the dashboard

The **Stress test** card pushes the node to within 1% of its rated maximum in
each area. It holds that for a set time, then reports pass or fail per area.
The targets come from the node's own hardware: core count and maximum
clock, RAM, the root disk, and the default network interface and its link
speed.

| Area | Load | Passes if, averaged over the hold |
|---|---|---|
| CPU | `stress-ng` on every core | each core ≥ 99% busy **and** the clock ≥ 99% of its maximum (throttling fails it) |
| Memory | `stress-ng --vm`, written and verified | ≥ 99% of RAM in use, no verification errors |
| Storage | `fio`: sequential and random read/write on the root disk | device busy ≥ 99% of the time (MB/s and IOPS reported) |
| Network | `iperf3` to a peer, upload then download | ≥ 99% of the achievable TCP rate for the port's fastest supported speed (from `ethtool`), less protocol overhead: 941.5 Mbit/s on gigabit. A link that negotiated lower (bad cable, switch setting) fails, with the reason shown. Wi-Fi is measured only. |
| Burn-in | all of the ticked areas at once (CPU and memory always), network both ways at the same time; CPU and memory loads run at `nice 19` so the network and disk aren't starved | each area as above, network on its slower direction; CPU on clock only, since the cores are shared |

Throughout the run the page shows live CPU per core, clock, temperature,
memory, disk busy and throttling. The report adds peak temperature, the
lowest clock under load, and any under-voltage or throttling. The run stops
itself at 85°C (the Pi's rated maximum, `stress.temp_limit_c`) or on
under-voltage, and the **Stop test** button stops it at any time.
`stress-ng`, `fio` and `iperf3` are installed from apt on the first run.

Things to know before running it on a busy Pi:

- Services on the node (DNS, proxy, database) are slow for the whole run.
- At 99% memory, the kernel kills the stress workers first if anything else
  grows (`OOMScoreAdjust=1000`). Real services can still be squeezed.
- The storage test writes several GB to the SD card, which causes some wear.
- The network test needs an iperf3 server on the peer, with TCP 5201 allowed
  in the peer's firewall: see [Network test peer](#network-test-peer-iperf3).
- Nothing else can start while a test runs: no deploys, OS jobs or reboots.
- The burn-in is a stability soak, not a second rating. Every ticked load
  runs flat out together, the CPU and memory loads at `nice 19` so the
  network and disk are not starved. The areas share the cores, the memory bus
  and RAM, so they cannot each reach their solo maximum at once: on a Pi 4
  holding 99% of RAM, the network fell to 38-76% of gigabit. The burn-in
  passes if the clock holds at maximum with no throttling, and RAM is held at
  99% or more (median, so a dip while a worker killed by the kernel refills
  is allowed) with no verification errors. Storage and network are measured
  and shown, not scored. Network runs both ways at once, rated against the
  both-ways rate (916.5 Mbit/s on gigabit, after the other direction's ACKs).

### Network test peer (iperf3)

The network stress test, and the network part of a new Pi's assessment,
measure against an `iperf3` server on another machine on the LAN: the *peer*.
Any Linux box on gigabit Ethernet will do (today stourport, 192.168.1.128);
it must not be the Pi under test. Wi-Fi peers can't fill a gigabit link.

Point pimon at it with `stress.peer` in a node's helper.yaml (the dashboard
remembers the last peer you typed), and `stress_peer` in the hub's hub.yaml
for new Pis' assessments.

**Install it**, then check whether the package already runs it as a service.
Debian and Ubuntu's iperf3 package can install its own `iperf3.service` (it
asks at install whether to start iperf3 as a daemon); stourport has it.

```bash
sudo apt-get install -y --no-install-recommends iperf3
systemctl is-enabled iperf3     # "enabled": the distro's service is in use
```

- **`enabled`**: use it as it is. It listens on TCP 5201, starts at boot
  and restarts itself. The service name in the commands below is `iperf3`.
- **Anything else** (`disabled`, `not-found`): install the unit in this
  repository, from a clone on the peer:

  ```bash
  sudo install -m 0644 deploy/systemd/pimon-iperf3.service /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl enable --now pimon-iperf3
  ```

  `pimon-iperf3` listens on TCP 5201, starts at boot, restarts if it fails,
  and runs as an unprivileged throwaway user. It conflicts with the distro's
  `iperf3.service`, so the two never fight over the port.

Only one server can hold the port: if an `iperf3 -s` started by hand is still
running, stop it first (`pkill -x iperf3`). Killing the distro's service
that way doesn't stop it: systemd restarts it within 15 s.

**Open the port** to the LAN only:

```bash
sudo ufw allow from 192.168.1.0/24 to any port 5201 proto tcp
```

On a host whose firewall is managed some other way, add the same rule there.

**Day to day** (`<svc>` is `iperf3` or `pimon-iperf3`, whichever you use):

| Task | Command |
|---|---|
| Is it running? | `systemctl status <svc>` |
| Restart it (e.g. a test aborted and it reports "busy") | `sudo systemctl restart <svc>` |
| Stop it / start it | `sudo systemctl stop <svc>` / `sudo systemctl start <svc>` |
| Don't start at boot | `sudo systemctl disable --now <svc>` |
| Its log | `journalctl -u <svc> -n 50` |
| Check it from a Pi (30 s, both ways) | `iperf3 -c <peer> -P 4 -t 30 --bidir` |
| Which one holds the port | `sudo ss -ltnp 'sport = :5201'` |
| Run one by hand instead, in the foreground | `iperf3 -s` (Ctrl-C to stop; the service must be stopped) |

One server runs one test at a time: a second Pi testing at the same moment
gets "the server is busy". Its network test is skipped if the peer is busy
when the test starts, and fails if it becomes busy part-way through.
Assess new Pis one at a time, or run a second server on another port (a copy
of `pimon-iperf3.service` with `--port 5202`, and that port in `stress.port`).

### Disk images: writing SD cards and SSDs

The **Images** page keeps disk images on the hub. Each node's **Write image**
card writes one to a disk attached to that node: an SD card in a USB reader,
a USB SSD, or a second disk the Pi doesn't run from.

**Where images come from**

| Source | How | Checked against |
|---|---|---|
| Raspberry Pi OS | **Add from Raspberry Pi OS…**: the list Raspberry Pi Imager uses; the hub downloads the image into `image_store` | the SHA-256 Raspberry Pi publishes; a mismatch is deleted |
| Upload | **Upload…** a `.img`, `.img.xz` or `.img.gz` (through the front door: no size limit) | its own SHA-256, worked out once it arrives |
| Your folder | list folders under `image_dirs` in hub.yaml; never changed or deleted by pimon | its own SHA-256, worked out when first seen or changed |

Every image is decompressed and hashed once before it can be written, so each
write is checked end to end.

**Writing.** Pick a disk, an image, and what the disk should do on its first
boot, then **Write…** and confirm. Only whole disks with nothing on them in
use are offered: the disk the node runs from, anything mounted, swap, and
LVM/RAID/encrypted disks are listed with the reason and can't be picked. The
node's helper then:

1. downloads the image straight from the hub, with a one-time ticket
   (`/api/images/blob/{id}` on the hub's port, 8080), decompressing as it
   writes;
2. checks the SHA-256 of what it wrote, then reads the whole disk back and
   checks it again (a bad card or reader shows up here; a disk that fails is
   wiped at the start so it can't boot half-written);
3. puts the first-boot settings on its boot partition.

Re-plugging or swapping the card after picking it is caught: the request names
the disk by its path *and* an id from its serial, size and model. Expect a few
minutes per GB on an SD card; the page can be closed meanwhile.

**First boot: join the cluster, or standalone.** Both set the hostname, a
user (password and/or SSH keys, with sudo), time zone, keyboard and,
optionally, Wi-Fi. Passwords are hashed on the hub and never stored.
*Join the cluster* also makes a one-use join code (valid 7 days, in the group
you pick, assessed after joining if you tick it) and installs a service that,
once the new Pi is on the network, clones pimon from `pimon_repo` and runs
`install.sh --join` with it. Power the Pi up and it appears on the Cluster
page a few minutes later; its first-boot log is
`/var/log/pimon-firstboot.log`.

Current Raspberry Pi OS (Trixie) takes the settings through cloud-init
(`user-data`, `network-config`); the Legacy (Bookworm) images through a
`firstrun.sh` on the kernel command line, as Raspberry Pi Imager does. pimon
writes both and the node uses whichever the image has. Images that are
neither (other OSes) are written and verified, then reported as not set up.

#### Setting up (once)

1. **Deploy** this version to the hub and to every Pi that will write disks
   (node page → **pimon updates** → **Deploy**). The Write image card then
   appears on each node page for admins.
2. **Re-run the front door script** on the hub's Pi, so NGINX accepts
   uploads larger than 2 MB (adding images from the Raspberry Pi OS list
   works without this):

   ```bash
   sudo ./deploy/frontdoor.sh
   ```
3. **Tell the hub where new Pis get pimon**, so disks can join the cluster.
   In `/etc/pimon/hub.yaml`:

   ```yaml
   pimon_repo: https://github.com/<you>/Pi.git     # where new Pis clone pimon from
   # If new Pis get DNS from your router rather than the front door's
   # Pi-hole, they can't resolve pimon.pi.home.arpa: let them join over the LAN.
   join_url: http://192.168.1.182:8080
   ```

   Then `sudo systemctl restart pimon-hub`. Standalone writes need neither.
4. **Optional: your own images.** Put `.img`, `.img.xz` or `.img.gz` files in
   a folder **outside `/home`** (the hub can't see `/home`), e.g. `/srv/images`,
   readable by the `pimon` user, and list it:
   `image_dirs: [/srv/images]` in hub.yaml, then restart the hub.

Nodes fetch images from the hub's port directly, so leave the hub's
`listen_host` at `0.0.0.0` and its 8080 rule in ufw. The front door still
blocks the dashboard on that port: only the ticketed download path and
`/api/join` answer there without sign-in.

#### Writing a card, step by step

1. **Images** (top bar) → **Add from Raspberry Pi OS…** → **Add** next to
   e.g. *Raspberry Pi OS Lite (64-bit)*. It downloads, then shows
   *Checking*; wait for **Ready** (a few minutes).
2. Plug an SD card reader (or USB SSD) into any Pi in pimon. Open that Pi's
   page → **Write image** → **Refresh** under *Disk*. Your card appears with
   its size and model; disks that can't be written say why.
3. Pick the **disk**, the **image** and, if you want one, a **profile**
   (below).
4. Choose **Join the cluster** (pick a group; leave *Assess it* ticked for a
   stress test once it joins) or **Standalone**.
5. Fill in the **first-boot settings**: hostname (must not already be a
   node), user, a password and/or SSH public keys, time zone, keyboard;
   open **Wi-Fi** only if the Pi won't be on Ethernet. The user, keys, time
   zone, keyboard, Wi-Fi name and profile are remembered in this browser for
   next time; passwords never are.
6. **Write…** → read the summary → **Erase and write**. Progress shows
   *Writing*, then *Verifying* (the whole disk is read back), then
   *First-boot setup*, then **Done**. You can leave the page; the write
   carries on.
7. Move the card to the new Pi and power it up.

#### Checking a new Pi

A **join** disk shows up on the **Cluster** page as a new node within a few
minutes of the network coming up (longer with a profile that installs
packages; a reboot at the end is normal). A **standalone** disk just needs
SSH. On the new Pi:

```bash
ssh <user>@<hostname>                       # with the key or password you set
sudo cat /var/log/pimon-firstboot.log       # profile and join steps, each with its result
systemctl status pimon-firstboot pimon-profile   # gone once they've finished
cat /proc/cmdline                           # kernel options a profile set
sudo rpi-eeprom-config | grep BOOT_ORDER    # after an SSD/NVMe boot-order profile
```

Cloud-init images (current Raspberry Pi OS) also log to
`/var/log/cloud-init-output.log`.

**Profiles: kernel, boot and system settings.** A profile is a saved set of
changes, kept on the hub (**Images → Profiles**) and picked on the Write image
page. The stored image never changes; the profile is applied to the disk just
written:

| Part | When | What |
|---|---|---|
| `config.txt` lines | as the disk is written | added at the end in a marked block (`# >>> pimon profile`); `[pi4]`, `[pi5]`, `[all]` work as usual |
| kernel options | as the disk is written | added to or removed from `cmdline.txt`; `key=value` replaces the image's value of `key`, a bare name removes every value |
| sysctl, modules to load or block, apt packages, files, commands | first boot, with the network up | `pimon-profile.service`, once, before pimon is installed; logged in `/var/log/pimon-firstboot.log` |
| reboot | after all of the above | for modules and the EEPROM boot order; when joining, after joining |

**Making a profile** (admins): **Images** → **Profiles** → **New
profile…**.

1. Click any of the **ready-made sets** to add their settings to the form;
   they can be mixed (each button's tooltip says what it does): boot from a
   USB SSD first (Pi 4), NVMe and boot from it first (Pi 5), containers
   (k3s/Docker cgroups, modules, forwarding), a 2.0 GHz Pi 4 overclock,
   headless server, and a GPIO fan.
2. Add or change anything else:
   - **config.txt lines**, one per line; start a block with `[pi4]` or
     `[pi5]` for one board and end it with `[all]`.
   - **Kernel options to add / remove**, space separated.
   - **sysctl** as `key = value` lines; **modules** and **apt packages**
     space separated.
   - **Commands**, one per line, run as root by bash in order.
   - **Files** (**Add a file**): a path under `/etc`, `/usr/local`, `/opt`,
     `/srv`, `/home`, `/root` or `/var/lib`, its permissions and content.
   - Tick **Reboot when done** for modules and boot-order changes.
3. Give it a **name** and **Save**. It is now in the **Profile** list on
   every node's Write image page; **Edit** changes it for later writes only.

A failing first-boot command is logged and the rest still run, so check
`/var/log/pimon-firstboot.log` on the new Pi.

**Running a Pi 4 from a USB SSD.** The SSD and NVMe sets change the boot
order kept in the EEPROM of **the Pi the disk first boots in** (falling back
to the SD card); a Pi 4 that has never been told to boot from USB won't boot
a fresh SSD. So:

1. Write an SD card with a profile that includes *Boot from USB SSD first
   (Pi 4)*, boot the Pi from it once and let it reboot (the EEPROM is
   updated on that reboot). `sudo rpi-eeprom-config | grep BOOT_ORDER`
   should show `0xf14`.
2. Write the SSD (on any node, with the profile you want the Pi to run),
   plug it into the Pi, take the SD card out, power up.

A Pi 5 with an NVMe HAT works the same way with *NVMe SSD, boot from it
first (Pi 5)*.

Notes:
- The join code sits in clear text on the card's boot partition until first
  boot. It works once, for 7 days; revoke it on the Cluster page if a card goes
  astray.
- Writing to the disk a Pi runs from isn't possible. To move a Pi to a fresh
  disk, write the other disk (e.g. a USB SSD), then boot from it.
- Turn writing off on a node with `imaging: {enabled: false}` in its
  helper.yaml.

### Wi-Fi: client, access point and monitor

The **Wi-Fi** card (admins) shows every radio on the node: the onboard one
and any USB adapter, e.g. an ALFA AWUS036ACM (MediaTek MT7612U, `mt76x2u`
driver, in the kernel). The card shows each radio's hardware, USB link speed,
bands and the channels its regulatory country allows. It also shows what the
driver can run at once (from `iw phy <phy> info`: interface modes, "software"
modes and valid interface combinations), plus the live interfaces. A radio
can carry any of these roles that its driver allows together:

| Role | What it does | How |
|---|---|---|
| Client | Joins a network (DHCP or static); a backup to Ethernet by default (route metric 700), or preferred (50) | NetworkManager keyfile `pimon-wifi-<mac>-client`, matched to the radio by MAC address |
| Access point | Serves a network (WPA2, WPA3 or open) on 2.4 or 5 GHz; shares the Pi's connection (DHCP + NAT, needs `dnsmasq-base`) or just takes a static address | NetworkManager keyfile `pimon-wifi-<mac>-ap`; on the radio's own interface, or a virtual `wap<id>` next to a client |
| Monitor | Captures everything on a channel (for `tcpdump`, Wireshark, Kismet) | Virtual `wmn<id>` interface, which NetworkManager leaves alone |

The form only offers combinations the radio supports. For the AWUS036ACM
that is all of them, but on **one channel**. With a client and an access
point both on, the access point moves to the client's channel. If the
client's network moves, the AP follows within two minutes. If the client is
on a radar (DFS) channel, the AP stays down until the client moves off it.
A monitor running beside other roles listens on their channel. The onboard
radio (`brcmfmac`) can run client + AP but has no monitor mode.

**Scan for networks** lists what the radio can hear, with a per-channel
count to help pick a quiet channel for an AP. Click a network to join it.

**Survey & auto-pick** chooses the channels for you. It runs three full
scans, each visiting every channel the country allows, and merges them by
BSSID, because one scan often misses networks whose beacon fell between
dwells. It also reads `iw survey dump` for each channel's noise and busy
airtime, then recommends:

- **Monitor**: the channel with the most networks on it (the most to
  capture), at 20 MHz.
- **Access point**: the quietest usable channel. Every network whose
  bandwidth overlaps the AP counts, weighted by how loud it is here, plus
  the channel's busy time. On 2.4 GHz only 1, 6 and 11 are considered; on
  5 GHz the AP is scored over the 80 MHz block it will use. 5 GHz wins
  unless 2.4 GHz is less than half as busy. Radar (DFS) and listen-only
  channels are never picked.

**Use these** fills the form, and nothing changes until you save. The
**Every channel** table shows the figures behind the picks. A survey needs
the radio's own interface idle or in client mode.

Saving applies the change at once. If the client can't join (for example,
a wrong passphrase) or the AP won't start, the previous settings are put
back. Passphrases go into the root-only keyfiles; they are never shown again,
logged or written to the audit log. Leave the field empty to keep the saved
one. Changing the client on a radio that carries the node's default route
asks for confirmation first, because a bad setting can cut the node off.

**Country**: radios follow the regulatory rules of the country that is set.
With none (`00`) most 5 GHz channels can't host an AP, and Raspberry Pi OS
may keep Wi-Fi blocked. **Set country** applies it now (`iw reg set`, rfkill
unblock) and for later boots (`/etc/modprobe.d/pimon-wifi-country.conf`).
A `cfg80211.ieee80211_regdom=` on the kernel command line wins at boot; the
page warns if the two differ.

Virtual interfaces and monitor mode don't survive a reboot or a replug.
`pimon-wifi.service` rebuilds them from `/etc/pimon/wifi.json`: at boot,
when udev sees a radio appear, and every two minutes (`pimon-wifi.timer`).
`install.sh --enable-control` installs all three. Run it by hand with
`sudo /opt/pimon/venv/bin/python -m pimon.helper.wifi reconcile`, or see
what the helper sees with `… wifi status`.

Needs `iw` (installed on Raspberry Pi OS). The client and AP roles also
need NetworkManager (the default since Bookworm).

### Kismet: wireless capture

The **Kismet** card (admins) runs [Kismet](https://www.kismetwireless.net/) on
a node to capture Wi-Fi (and, with the right hardware, Bluetooth and SDR) and
shows its live dashboard inside pimon. Install it with
`deploy/install.sh --with-kismet` (it adds the official kismetwireless.net apt
repo — the distro's build is older — and turns on service control), or by hand
from that repo; then the card drives it.

**Installing it.** The card has an **Install Kismet** button (admins): it adds
the kismetwireless.net apt repo and installs Kismet on the node, showing the
log as it runs. It needs a 64-bit OS — the repo builds only `amd64` and
`arm64`, not 32-bit `armhf`; the card says so if the node can't use it. You can
instead run `deploy/install.sh --with-kismet` **on the Pi** (a dashboard deploy
from the pimon updates card re-runs `install.sh` with the role arguments only,
so it does *not* install Kismet — use the button or the `--with-kismet` flag on
the Pi), or add the repo by hand from kismetwireless.net.

**Starting a capture.** Pick a radio that can do monitor mode and how it
should tune:

- **Hop every channel** (the default): Kismet cycles through every channel the
  country allows — the most to see.
- **Hop one band**: stay on 2.4 or 5 GHz.
- **Lock to one channel**: watch a single channel (e.g. to follow one network).

When it starts, **Kismet takes over the adapter**: pimon pauses that radio's
Wi-Fi roles (client/AP), hands Kismet the interface, and Kismet puts it into
monitor mode and hops. While it runs, the Wi-Fi card shows the radio as *in
use by Kismet* and won't change it. **Stop** hands the adapter back and the
radio returns to its saved Wi-Fi roles. If the radio you choose carries the
node's own network link, the page warns you first — capturing will drop that
link until you stop.

**Reaching the UI.** Kismet binds to loopback on the node; nothing is exposed
on the LAN. The hub's front door (`frontdoor.sh`) proxies `https://<app-host>/kismet/`
to it — WebSockets and all — behind Authelia, and **only the `admins` group**
may reach it (an Authelia `access_control` rule, separate from pimon's own
role mapping). The card embeds that URL in a frame so it looks like part of
pimon. The first time you open it, Kismet asks you to set its own admin login
(stored on the node); that is Kismet's own first-run, not a pimon credential.

If Kismet runs on a Pi that is *not* the hub, point the front door at it with
`frontdoor.sh --kismet <node-ip>:2501` and allow that port from the hub; by
default it proxies `127.0.0.1:2501` (the adapter is on the hub Pi today).
Change the allowed group with `--kismet-group`.

Captures are logged under the helper's `kismet.log_dir`
(`/var/lib/pimon-helper/kismet/logs`). Kismet is run as a transient unit
(`pimon-kismet.service`), so there is no always-on daemon. It runs as root by
default (reliable on a dedicated Pi); set `kismet.user` in `helper.yaml` to a
Unix user that exists to drop it to that user instead (the unit grants the
capture capabilities either way). The Kismet package creates a `kismet`
*group*, not a `kismet` user, so do not set `kismet.user: kismet` unless you
have created that user.

### Catalogue: installing software

**Catalogue** in the top bar lists software that can be installed on any Pi in
the fleet. Open an item, choose a Pi, fill in its settings and press
**Install**. The page shows the live log, and which Pis have the item and
whether its services are running.

An install adds the item's apt packages, runs its setup script, opens its ports
in ufw to the **Allow from** address (blank leaves them closed), then checks its
services are running. If it fails, fix the cause and install again.
**Install again** is also how to change settings or move to a newer version.

**Remove** undoes the setup and takes away only the packages and firewall rules
the install added. Data is kept where the item says so.

- The Pi needs [service control](#service-control-unbound) enabled, and the
  same pimon version as the hub. Otherwise it is listed as *needs a pimon
  update*: deploy to it first.
- Software already on the Pi that the catalogue didn't install is left alone:
  the install is refused.
- One catalogue job runs at a time on a Pi, and not during an OS update,
  deploy, stress test or image write.
- Passwords are never stored by pimon, logged or written to the audit history.
  Save them yourself.
- Only admins can install, remove, or see where items are installed.

Items are directories in `src/pimon/catalogue/items`, shipped with pimon; the
[README there](src/pimon/catalogue/items/README.md) says how to write one. The
hub never sends a Pi a script to run: each Pi runs its own deployed copy.

#### MySQL (MariaDB)

Runs on one Pi, or as a Galera cluster in which every Pi has all the data and
accepts writes. To turn a single Pi into a cluster, keeping its data:

1. On the Pi with the data: **Install again**, list every database Pi's address
   in **Cluster members** (this one included) and tick **Start the cluster**.
2. On each other Pi, one at a time: install with the same list, box unticked.

Do step 2 straight after step 1: until a second Pi has joined, the first can't
restart MariaDB by itself after a reboot. To add a Pi later, install again on
the existing ones with the longer list (no restart needed), then on the new one.

| Event | Two Pis | Three Pis |
|---|---|---|
| One fails without warning | the other stops taking queries until it is back | the other two carry on |
| One is shut down or rebooted cleanly | the other carries on | the other two carry on |
| Power cut to all | recovers by itself once all are back | the same |
| All shut down cleanly | **Install again** with **Start the cluster** on the last one stopped, then start the others | the same |

Joining replaces whatever the joining Pi had, so it is refused if that Pi has
databases of its own. The cluster ports open only to the listed members. Traffic
between them is not encrypted: keep them on a trusted LAN.

#### Keystone

OpenStack's identity service, in a Python virtual environment under
`/opt/keystone`, served on port 5000. It needs the MySQL item (or any MySQL with
an `admin` account reachable from the Pi); MySQL's **Allow from** must include
every Keystone Pi. 64-bit Raspberry Pi OS only.

- **Shared key:** the token keys, credential keys and database password are all
  worked out from it, so give every Keystone Pi the same one. To change it,
  install again on each Pi with the new key (the first also needs the MySQL
  admin password). Tokens issued before the change stay valid, but Pis still on
  the old key lose the database until they are done.
- **MySQL Pis:** list every Pi of a MySQL cluster. A local proxy
  (`keystone-db-proxy`) uses the first one and moves to the next if it fails.
- **Keystone Pis** and **Shared address:** for two or three Pis. The address
  sits on the first healthy Pi in the list (`keystone-address`, using VRRP) and
  is the one Keystone advertises to clients.

To go from one Pi to more, install again on the first with the list and shared
address filled in (passwords can stay blank), then install on the others with
the same key, list and address. Traffic is plain HTTP, sign-in passwords
included: keep it on a trusted LAN.

#### RabbitMQ

RabbitMQ 4 from Raspberry Pi OS (Trixie or later), with an `admin` user and the
management page on port 15672; AMQP on 5672. The `guest` user is deleted.

Each node is named `rabbit@mq-<address>` (e.g. `rabbit@mq-192-168-1-20`),
fixed at the first install, so members find each other from **Cluster members**
alone, without DNS. Give RabbitMQ Pis fixed addresses (a DHCP reservation): a
Pi whose address changed can't join a cluster until it gets the old one back.

To turn a single Pi into a cluster, keeping its queues:

1. On the Pi with the queues: **Install again** with every RabbitMQ Pi's
   address in **Cluster members** (this one included) and a **Cluster key**.
   It restarts once, to take the key.
2. On each other Pi, one at a time: the same list and key. It joins the first
   one that answers; joining wipes what that Pi had, so it is refused if it has
   queues, virtual hosts or users of its own.

To add a Pi later, install again on every existing Pi with the longer list
(no restart, unless it goes from two Pis to three), then on the new one. To
take one out, **Remove** it (it leaves the cluster), then install again on the
others with the shorter list.

| Event | Two Pis | Three Pis |
|---|---|---|
| One fails | the other runs, but quorum queues stop until it is back | the other two carry on |
| Network split | both sides run; the loser's changes are dropped when it heals (`autoheal`) | the side with one Pi pauses (`pause_minority`) |
| All back after a power cut or clean shutdown | they wait up to 5 minutes for each other, then carry on | the same |
| The Pi stopped last can't come back | **Install again** with **Start without the others** on another one | the same |

Only **quorum queues** are copied between Pis; classic queues live on one Pi.
Clients must ask for them (`x-queue-type: quorum`; OpenStack:
`[oslo_messaging_rabbit] rabbit_quorum_queue = true`). When a Pi joins, the
existing quorum queues get a copy on it. Traffic, cluster and client alike, is
not encrypted: keep it on a trusted LAN.

#### Kiwix server

`kiwix-serve` from Raspberry Pi OS, serving ZIM files (offline copies of
Wikipedia, Stack Exchange, Project Gutenberg, TED, DevDocs and thousands more)
as web pages on port 8090. It starts with an empty library, holding whatever is
already in **Library folder** (default `/srv/kiwix`). Large files belong on a
USB disk: mount it under `/mnt` or `/media` and give that folder. Folders under
`/home` are refused, because pimon's helper can't see them.

The item's page has a **ZIM files** section:

- **The Kiwix library:** every ZIM file Kiwix offers (about 3,700, 5.5 TB
  together), fetched by the hub from `library.kiwix.org` and kept for six
  hours, with search, language, kind and size order. It is fetched rather than
  shipped because Kiwix publishes new editions monthly and removes old ones.
- **Tick** the files you want (up to 20 at a time; the ticks stay while you
  search, and **Ticked only** shows just those), then **Download to <Pi>**.
  The bar above the list says why it can't yet, e.g. no Pi has the item.
- The Pi downloads them one after another in the background
  (`pimon-kiwix.service`, low CPU and disk priority). For each it reads the
  size and SHA-256 from Kiwix's metalink, downloads from the mirrors listed
  there (HTTPS only), checks it, and adds it to the library; `kiwix-serve`
  picks it up without a restart. One that fails doesn't stop the rest.
- **Stop** keeps what has arrived; downloading the same file again resumes.
- A newer edition of a book replaces the older file once it has been checked
  (**Older edition on this Pi** in the list). **Delete** removes a file, or a partly downloaded
  one.

Nothing is downloaded unless you ask: installing the item fetches no ZIM files.
The hub passes on only files in Kiwix's current list, and a Pi builds every URL
itself on `download.kiwix.org`, so neither can be sent elsewhere. Removing the
item keeps the ZIM files.

### Map

The **Map** page (top bar, or **Open with Co-Ordinates** beside a map in the
Kiwix item's ZIM files) draws any Kiwix map ZIM on a Pi in the fleet. To
get one, install the Kiwix server item on a Pi, then in its ZIM files tick a
country or region: the maps are the entries that say "Full map, including
roads and landmarks" (e.g. United Kingdom, 1.9 GB). Each holds OpenStreetMap
streets and buildings (detailed to zoom 14 and drawn closer), the fonts and
icons to draw them, and a gazetteer of place names. Nothing comes from the
internet: the hub relays the map from the Pi's `kiwix-serve`, which also makes
it work through the HTTPS front door.

- **Coordinates:** the bar at the bottom shows the pointer's position (or the
  centre) as decimal degrees, degrees-minutes-seconds and, in Great Britain,
  an OS grid reference, with the zoom.
- **Click** a point: a pin and a panel with its coordinates in each format
  (decimal, DMS, OS grid reference, easting/northing), each with **Copy**,
  and what the map has there: roads (with numbers), places, buildings, points
  of interest, peaks with their height. Click a marker for its details.
- **Right-click** a point: *What's here?*, copy its coordinates or grid
  reference, *Measure distance from here*, *Add a marker here*, centre or zoom
  in. Measuring adds a point per click and shows the total and the last leg's
  bearing; double-click or Esc finishes.
- **Go to:** a place name from the map's gazetteer (towns, villages, districts;
  not streets), `51.5007, -0.1246`, `51°30′02″N 0°07′29″W`, `N51 30.04 W0 7.48`,
  an OS grid reference such as `TQ 30 79` or `TQ 30046 79948`, or an easting
  and northing.
- **Grid lines:** latitude/longitude lines, closer together as you zoom in.
- **Postcodes** (Great Britain): tick **Postcodes** to label them on the map:
  areas (`SW`) when zoomed out, then districts (`SW1A`), sectors (`SW1A 2`)
  and, from zoom 15, every postcode (`SW1A 2AA`) as a dot at the centre of
  its addresses. A clicked point's panel gives its nearest postcode and how far
  it is, right-click offers *Copy nearest postcode*, and **Go to** takes a
  postcode or part of one. They come from Ordnance Survey's free Code-Point
  Open (about 1.7 million points; no Northern Ireland, which OS only sells).
  It has points, not boundaries, so near the edge of two postcodes the
  nearest one can be the neighbour. The first time, an admin presses
  **Fetch postcodes**: the hub downloads 14 MB from `api.os.uk`, checks its
  MD5 against OS's list, and indexes it into `postcodes.db` next to `hub.db`
  (about 85 MB; a minute or two on a Pi). OS updates it every quarter;
  **Fetch again** replaces it. After that it works offline.
- **Traffic lights & cameras:** a drop-down with a tick box each for traffic
  lights, speed cameras (drawn as a limit sign: `30`), red-light cameras,
  ANPR (number-plate) cameras and CCTV cameras. Speed and red-light cameras
  show from zoom 8, ANPR from 10, traffic lights and CCTV (dense) from 13.
  Click one for what OpenStreetMap records (limit, average-speed section,
  direction it faces, camera type and mount, operator, crossing details) and
  a link to it on openstreetmap.org; a clicked point's panel lists the nearest
  of each within 300 m. They come from OpenStreetMap, which Kiwix's map tiles
  leave out: an admin presses **Fetch for this map**, and the hub asks the
  public Overpass API once for everything in the open map's area (trying
  `overpass-api.de`, then `overpass.private.coffee`, then
  `overpass.kumi.systems`, since any of them can be busy or down for a while) (the UK:
  about 2.5 minutes and 26 MB, about 125,000 items, stored as `roadside.db`,
  24 MB, next to `hub.db`). Fetching another map's area adds to it, and
  **Fetch again** replaces that area. It's volunteers' mapping, not an
  official list: traffic lights are well covered, fixed speed cameras
  reasonably, CCTV and ANPR only where someone has mapped them; mobile speed
  camera sites aren't included.
- **LoRa networks:** a drop-down with a tick box each for Meshtastic nodes
  (green; routers larger), MeshCore nodes (orange; repeaters larger) and
  LoRaWAN gateways (blue, grey when offline; The Things Network and the
  networks it peers with). Choose how recently they must have been heard
  (a day to any time; online gateways always show; ones not heard for a week
  are drawn fainter), and whether to draw lines between Meshtastic nodes that
  hear each other, coloured by signal (SNR). Click a node for its role,
  hardware, firmware, radio settings, battery, when it was last heard, the
  nodes it hears and how far away they are, and, for Meshtastic, a link to it
  on the public map; a clicked point's panel lists the nearest of each
  network within 5 km. They come from public maps, which an admin fetches
  with **Fetch for this map**: Meshtastic from meshtastic.liamcottle.net and
  meshmap.net (merged; both listen to Meshtastic's public MQTT server),
  MeshCore from map.meshcore.io, gateways from Packet Broker's mapper (the UK:
  about 25 MB in about 15 seconds, about 12,700 nodes, stored as `mesh.db`,
  5 MB, next to `hub.db`). If one source is down the rest still load, and the
  drop-down says which failed. Only nodes whose owners publish them appear,
  often with their position deliberately rounded (the panel says by how
  much), so it's what the public maps know, not everything in range. Every
  node records where it came from: these are all `public`, and nodes heard
  by a Meshtastic radio on one of the fleet's Pis (not built yet) will go in
  the same layer as `radio:<pi>`, ringed in gold, without being replaced by a
  public fetch.
- **Markers** are kept on the hub, so everyone sees them; adding or deleting
  one needs the operator role. The page's address (`#/map/@lat,lon,zoom`)
  links to the current view; `#/map/on/{node}/{book}` opens a given map.

OS grid references use the Ordnance Survey's published WGS84-to-OSGB36
transformation, accurate to about 5 m: right for finding a place, not for
surveying. Distances are straight-line (great-circle). The hub reaches
`kiwix-serve` on port 8090, so if the Kiwix item's **Allow from** is narrowed,
keep the hub's address in it.

### Wireless tools

A companion card to Kismet, **Wireless tools** (admins), installs, updates and
removes a fixed set of capture and analysis packages on a node and shows which
are present:

- **tcpdump**, **tshark** — passive capture and packet analysis (diagnostic);
- **aircrack-ng** — WPA/WEP analysis and offline passphrase auditing;
- **hcxdumptool** — WPA handshake / PMKID capture;
- **hcxtools** — convert captures to hashcat-crackable formats.

These are standard Debian packages (no extra apt repo). Each tool has an
**Install**/**Remove** button; the work runs as a transient unit
(`pimon-wtools.service`) and the log streams into the card. The aircrack-ng and
hcx* tools are dual-use — intended here for assessing the security of networks
you operate. They share the AWUS adapter with Kismet through the same claim
model, so only one of Kismet or a capture tool owns monitor mode at a time.
Capturing and auditing with them is layered on top of this install/manage card.

### Packet capture

The **Packet capture** card (admins) runs a passive capture with **tshark**
(default) or **tcpdump** and gives you the file to download. **tshark** writes
the richer **pcapng** format — recommended, and what the handshake analysis
prefers; **tcpdump** can only write the older, limited **pcap**. The file is
named for what it actually is (`.pcapng` or `.pcap`). It takes a radio the same way
Kismet does — NetworkManager off it, its Wi-Fi roles paused — puts the
interface into **monitor mode on one channel**, and runs the tool as a
transient unit (`pimon-capture.service`). Only one of Kismet or a capture owns
monitor mode at a time; each refuses to start while the other holds the
adapter, and the Wi-Fi card leaves a claimed radio alone.

**Hop channels.** Tick **Hop channels** (and a band: 2.4, 5, or both) instead of
picking one channel, and the capture **cycles the radio across every channel in
that band** (~250 ms each) while it records — the way airodump/Kismet discover
across the spectrum. This is how you find **where** something authenticates when
you don't yet know its channel: hop, watch the **Auth monitor**, and the auth /
EAPOL rows show which channel each join was on. The trade-off is dwell — a hop
visits each channel only briefly, so a specific handshake *can* fall in a gap;
once you know the channel (from the auth list or **Scan channels**), capture
**locked to it** to reliably grab the full 4-way handshake. Hopping runs as a
sibling unit (`pimon-caphop.service`) that stops with the capture.

Pick the tool, a monitor-capable radio and a channel, and **Start**. With many
channels to choose from, **Scan channels** runs a quick scan on the selected
radio and labels each channel with the number of nearby access points, listing
the **busiest first** — a busier channel is where more devices are, so it is
usually the one worth capturing on. Scanning needs the radio in client/idle
mode; if it is currently an access point or in monitor mode the scan offers to
**turn that role off and rescan** right there (keeping any client connection
up), or a link to the Wi-Fi roles page for full control. The capture runs until
you **Stop** it (a `capture.max_seconds` safety cap stops a
forgotten one); stopping finishes the file and hands the adapter back. Files
are listed with size and time and download straight from the card; a pcap
holds real traffic, so the download needs the admin role even though it is a
read. Captures are kept under `capture.out_dir`
(`/var/lib/pimon-captures`), newest `capture.keep` pruned on stop.
Install tcpdump/tshark from the Wireless tools card first if neither is present.

**Catching a handshake.** PMKID/handshake recovery and WPA2 decryption both
need a client's **4-way handshake** (EAPOL M1–M4) and the auth/association
frames in the capture — and those only appear when a device **joins** the
network. So lock to the AP's channel and capture for a few minutes while a
device connects or reconnects; a short capture with no join shows hcx's
"missing frames" / "duration too short" notices. Prefer **tshark/pcapng**, and
give it time.

**Analysing for handshakes.** With **hcxtools** installed, each capture gets an
**Analyze** button that runs `hcxpcapngtool` over it and extracts any WPA
**PMKIDs/handshakes** into a **hashcat-ready `.hc22000`** (tagged `hashcat` in
the list, downloadable like a pcap), reporting what it found. This is passive —
it only reads a capture you already took; it transmits nothing. Take the
`.hc22000` to hashcat offline to audit passphrases on networks you operate.
(Live PMKID/handshake capture with hcxdumptool is deliberately not wired in;
when it is, it drops a `.pcapng` here that the same Analyze step converts.)

**Inspecting packets.** With **tshark** installed, each capture gets an
**Inspect** button that dissects the saved file on the Pi (no download needed):

- a **paged packet list** — frame number, relative time, source, destination,
  protocol, length and summary info, so you can see propagation (who talks to
  whom, and when);
- one-click **quick filters** (All, Beacons, Probes, Data, EAPOL, ARP) above a
  **display-filter** box that takes any tshark/Wireshark syntax (e.g.
  `wlan.fc.type_subtype==0x08` for beacons, `eapol`, `arp`, `ip.addr==…`);
- click any packet for its **full dissection and hex** (content) — tshark
  `-V -x` on that one frame.

It is read-only on the capture and transmits nothing; it is admin-gated, since
packet contents are sensitive. The list reads at most the first 50,000 frames of
a very long capture and says so when that cap is hit.

**Auth events (what authenticates where).** Each capture has an **Auth** button
(and a running capture an **Auth monitor** button) that pulls the **join
sequence** out of the file: authentication, (re)association, deauth/disassoc and
the **EAPOL 4-way handshake** (labelled M1–M4). Each row shows the time, the
event, the **station**, the **AP (BSSID)**, the SSID and the **channel** —
"what authenticates where". Click a row to jump to that frame's full dissection
in the inspector. On a running capture it **live-monitors**, refreshing every
few seconds.

The catch is physical: a monitor capture hears **one channel**, so a device's
join frames appear only if you were on its AP's channel when it happened. That
is why toggling a phone's Wi-Fi shows nothing on the wrong channel. To catch it:
**Scan channels** to find the target AP's channel, start a capture **on that
channel**, open **Auth monitor**, then toggle the device's Wi-Fi — the auth and
EAPOL frames appear as they happen (and the capture then holds the handshake
that Analyze and the decryption keys need).

**Owned devices & networks.** Before digging deeper into a device, designate it
as **yours** in the **Owned devices & networks** section of the Packet capture
card — by **MAC** (one device) or **SSID** (a whole network), each with an
optional label. Designated devices and APs then carry a green **Owned** badge
everywhere they appear — the Devices panel and the relationship-map target
list — so at a glance you know what is safe to read, hex-dump or actively probe.
In the Devices panel each row has a one-click **Mark owned** / **✓ Owned**
toggle (devices seen on an owned SSID inherit the badge automatically). The
register is stored on the node by the root helper (`owned.json`, 0600) and is
admin-only to read or change; every change is audited.

**Relationship map.** Each capture also has a **Map** button (tshark) that draws
a force-directed graph of the 802.11 devices in the file:

- **nodes** — access points (BSSID, labelled by SSID), clients, and the SSIDs
  clients are probing for; node size scales with how much each was seen;
- **directed edges, origination → destination** — `connected` (data traffic),
  `attempt` (association/auth request), `probe` (a client looking for an SSID
  it is not joined to), and `deauth`/disassoc;
- **signal strength (dBm)** rides along on nodes and edges as a proximity cue
  (hover for details; click a node to isolate its links). On a saved-capture
  map, a selected device offers **Show packets from this device**, which opens
  the inspector filtered to that MAC (or SSID) — the packets captured from it.

Beside the graph is the full **Targets** list — every node on the map (**Us**,
APs, clients and probed SSIDs), busiest first, with its MAC, signal and count.
The selected target is highlighted in both places, so the list and the graph
stay in step. **Clicking a target** selects it and opens **its full details**:
for a device that is the Devices panel entry for that MAC (vendor, randomised-MAC
flag, advertised/probed SSIDs, WPS, security, hostnames, mDNS/user-agent/SSDP —
expanded and scrolled to); for a probed SSID it is the inspector filtered to
that SSID. The selected-device line also carries a **Device details** button.

Scroll to **zoom** (toward the cursor), drag to **pan**, and use the on-canvas
`+` / `−` / reset controls; a plain click still selects a device.

Our own radio is marked **Us** (a distinct node), so you can see where on the
map we are watching from. In monitor mode the capturing adapter is silent and
won't appear as a device, so the marker is added from the Wi-Fi inventory; if
our MAC does show up (e.g. on the live map), that node is the one labelled Us.

The graph is built on the Pi from the saved file — read-only, no transmit,
admin-gated. The busiest nodes/edges are kept on very large captures (flagged
when truncated).

**Live map (Kismet).** The Packet capture card also has a **Live map (Kismet)**
button that draws the same graph from what Kismet is seeing *right now*, read
from Kismet's REST API over loopback and refreshed every few seconds (node
positions are carried over between refreshes so the graph does not jump). It
needs Kismet running (start it from the Kismet card). Nodes keep their place as
devices come and go; edges are client→AP associations (`connected`) and the
SSIDs clients probe for (`probe`).

**Geolocation.** The map has a GPS seam, wired end to end on the read side:
every graph carries a `gps` block and nodes can carry `{lat, lon}`. A plain
monitor capture has no position, so the per-capture map reports no fix. The live
Kismet map *does* plot on the ground the moment Kismet has a position source:

1. attach a USB GPS and install **gpsd** (one click on the Wireless tools card);
2. point Kismet at it (`gps=gpsd:host=127.0.0.1,port=2947` in
   `kismet_site.conf`) and restart the capture;
3. the live map gains a **Geo view** toggle and places located devices by
   latitude/longitude (north up), falling back to the logical layout for
   anything without a fix.

No code change is needed when the dongle arrives — only the two Kismet/gpsd
setup steps above.

**Devices (what they claim to be).** A **Devices** button on each capture reads
device identity from the file with tshark — passive, and mostly from
unencrypted management frames so it works on encrypted networks:

- **likely device / purpose** — a best-effort guess at *what the thing is and
  what it is for*, matched from the decoded SSID, mDNS service names, WPS
  make/model and DHCP vendor class (e.g. an SSID `Ring Setup fc` → "Ring smart
  doorbell / camera — in setup mode"). SSIDs are **decoded from the hex** tshark
  emits, so names read as text, not `52696e67…`;
- **vendor** from the MAC OUI (the Wi-Fi *chipset* maker — often a generic part
  like Texas Instruments or Espressif, not the brand), with a **randomised-MAC**
  flag where the address is locally administered;
- **what it claims to be** — the **WPS** Device Name / Manufacturer / Model, and
  on **open** networks the DHCP hostname / vendor class, NetBIOS name, mDNS /
  Bonjour names, HTTP user-agent and SSDP / UPnP server string;
- **networks** — SSIDs an AP advertises, or the SSIDs a client probes for (its
  preferred-network list);
- **Wi-Fi generation** (HT/VHT/HE/EHT → Wi-Fi 4/5/6/7) as a capability
  fingerprint that survives MAC randomisation, and **AP security**
  (WPA2/WPA2-Enterprise/WPA3/open, and whether WPS is on);

Click any row to expand **everything captured about that device** (nothing
elided); each row also has a **Packets** button that opens the inspector
filtered to that MAC, and our own radio is tagged **Us**. On encrypted networks
the payload-derived fields stay empty (not readable without the key); the card
states which regime applies.

Passive monitor mode sees only what a device puts on the air. To learn the
exact model and services of a device on an **open** network, each open AP in
the Devices panel has a **Probe (active)** button. This is *not* passive: the
chosen radio **joins the open network**, gets an address over DHCP, and asks
the device directly —

- the **HTTP banner** on its gateway (server string and page title),
- its **UPnP / SSDP device description** (friendly name, manufacturer, model
  name/number, device type, serial), discovered by an SSDP `M-SEARCH`,
- its **mDNS / Bonjour** service records (via `avahi-browse` if installed),

— then **disconnects and restores** whatever was on the interface. For the
`Ring Setup fc` example this typically returns the exact doorbell model. It is
**admin-only and confirmed**, audited (the SSID is recorded), **open networks
only** (no passphrase is ever sent — a secured network is refused), and it
**refuses the node's own uplink radio** unless you force it (joining another
network would cut the node). Use a spare adapter and only probe devices you are
entitled to. WPA/your-own networks are not joined by this path.

**Decrypting your own traffic.** The Packet capture card has a **Decryption
keys** section: add an **SSID + WPA2 passphrase** for a network you operate and
Inspect / Devices / Map decode that traffic, so payload identity (DHCP / mDNS /
user-agent / SSDP hostnames) appears for encrypted networks too. Notes:

- only the derived **PMK** is stored (root-only `0600`), never the passphrase,
  and keys are never returned to the browser or written to logs;
- decryption needs the client's **4-way handshake** present in the capture (the
  same frames the hcx analysis looks for) — capture while a device connects;
- this path is **WPA2-PSK**; WPA3-SAE is not covered.

### Router (BT/EE Smart Hub)

The **Router** card (admins) administers a BT/EE Smart Hub over **USP (TR-369)** —
the same MQTT-over-WebSockets protocol the hub's own GUI uses. It is folded in
from the retired HouseSentinel project. The card appears only on the node where
router support is **enabled** (see below): that node's agent talks to the router
over the LAN, so put it on the Pi that shares the router's network (the front
door, `pi-dns1`).

**Enabling it.** Router support is off by default. The clean way is to install
the chosen node's agent with the flag, which pulls in the deps and turns the
card on in `helper.yaml`:

```bash
sudo deploy/install.sh --role agent --enable-control --with-router
```

On a node already installed, add the deps to pimon's venv and enable it by hand:

```bash
sudo /opt/pimon/venv/bin/pip install 'paho-mqtt>=2.1' 'protobuf>=7.35.1'
# then in /etc/pimon/helper.yaml:
router:
  enabled: true
sudo systemctl restart pimon-helper.socket pimon-agent
```

The deps live in the venv and `helper.yaml` is preserved, so both survive later
dashboard deploys (which reuse the venv and keep the config).

**Credentials.** The root helper owns the router's admin credentials: enter the
**host/IP** (default `192.168.1.254`), **hub serial**, **USP endpoint id** (left
blank, it is derived as `os::012345-<serial>`; pin the real value captured from a
live GUI session when known) and the **admin password** in the card's
*Connection & credentials* section. They are stored on the node `0600` and the
**password is never returned** to the browser or written to the audit log — the
same containment as the Wi-Fi decryption keys. Every setting is editable, so the
router can be re-pointed if the equipment moves. A short-lived USP session is
opened per action; there is no always-on connection yet.

**What it does.** Device info (model, firmware, serial, uptime) and
reachability; the list of **connected devices** (name, MAC, IP, active); **Wi-Fi**
radios and SSIDs (each SSID labelled with its band) with turn on/off, rename and
set-password; **reboot**; and **port forwarding** (list, add, remove). Every
change is admin-gated and audited.

**Firewall.** The *Firewall* section shows the SYN-flood and port-clamping
protection toggles and every chain's rules, each tagged by kind: **custom**
(added here, tag `pimon:`), **block** (a per-device access rule, tag
`pimon-block:` — legacy HouseSentinel `HS:`/`HS-block:` tags are still
recognised) or **system** (hub Defaults / UPnP). You can enable/disable or
delete any rule and add new ones; touching a **system** rule needs an explicit
advanced confirm, since those are the hub's baseline.

**Configuration snapshots.** *Create snapshot now* reads a broad set of config
subtrees over USP and writes a timestamped JSON record under the helper's
`router/backups` directory. Snapshots stay root-only (`0600`) and are **never
sent to the browser** — they can contain Wi-Fi passphrases — so the card lists
only their metadata (created, firmware, size). The newest `router.backups_keep`
(default 20) are kept. **Restore firewall** is a scoped, preview-first restore
of the risky area: it previews the exact changes (security toggles back,
system-rule enable states by index, and pimon/HouseSentinel-managed rules matched
by signature), then applies them only on a second confirm. It never recreates or
rewrites system rules — missing ones are reported for you to handle — so a
restore cannot break the baseline.

**Blocking a device.** Each row in **Connected devices** has a **Block** /
**Unblock** button (admins). Blocking is intent-driven: the device's MAC is kept
in a root-only block store on the node, and a *reconcile* makes the hub's
firewall match — it adds **Drop** rules (tagged `pimon-block:<MAC>`) in the
forwarding chain for the device's *current* IPv4 and every global IPv6 (link-
local is skipped), and pins a **DHCP reservation** so its IPv4 stays put and the
block holds across lease renewals. The device can still reach the LAN; only its
route to the internet (LAN→WAN) is dropped. Reconcile runs on every block and
unblock, and the hub's poller re-applies it each router cadence whenever a node
has active block intent — so a device that rotates its address (a new DHCP lease,
a fresh privacy IPv6) is caught automatically within a few minutes; **Re-apply
blocks** forces it at once. Unblock removes the device's Drop rules and the
reservation pimon pinned. Only rules and reservations pimon created are ever
touched; legacy HouseSentinel `HS-block:` rules are left in place (visible,
badged *block*, in the firewall editor) and can be removed there.

**Pauses and schedules.** A block need not be permanent. Each device row offers
a **Pause** picker (15 min / 1 hour / 3 hours / 8 hours) that blocks the device
until the chosen time and then lifts on its own — **Resume** ends it early. The
**Access schedules** section adds *recurring* blocks: pick a device, the days
(none = every day), and a from/to window (windows may wrap past midnight, e.g.
22:00→07:00 for bedtime), optionally labelled. The block store holds three kinds
of intent — manual blocks, timed pauses, and schedules — and each reconcile
computes the set that should be blocked *right now* (`manual ∪ active pause ∪
active schedule`) and makes the firewall match. Because the poller reconciles
each cadence, schedule windows open and close and elapsed pauses lift without the
page open. DHCP reservations are pinned only for the stable managed set (manual +
scheduled), not transient pauses.

**Data usage.** The hub's poller samples the router on a slower loop than the
node metrics (every `router_poll_interval_s`, default 5 min — each sample opens
a short USP session), reading every device's cumulative WAN byte counters into a
per-client history table. The router page's **Data usage** section turns that
into totals: pick a window (1h / 24h / 7d / 30d) and see the whole-network
download/upload, a per-device ranking of who used what, an **activity-by-hour**
profile (bytes per local hour, so you can see when the network is busy), and an
**overnight top-users** list (23:00–07:00). Click any device in the ranking for
its **throughput over time** (download/upload). Usage is derived from counter
deltas, so a device reconnecting or the hub rebooting (which resets the
counters) never inflates the totals. History is pruned with everything else at
`retention_days`.

**Internet speed.** The **Internet speed** section runs an on-demand speed test
*from the Pi* (which reaches the internet through the router), using Cloudflare's
public speed endpoints — the same approach HouseSentinel used. **Run speed test**
measures latency/jitter, download (~20 MB) and upload (~8 MB) and shows the
figures plus the Cloudflare PoP; results are stored for a rolling history with
avg/min/max over recent runs. It is on-demand only — never run automatically —
because each run uses real bandwidth and sends traffic to an external service;
no host or user details are sent beyond a generic User-Agent. Each leg is capped
at 20 s so a run stays well under a typical reverse-proxy read timeout. History
is pruned with everything else at `retention_days`.


### Troubleshooting

| What you see | Likely cause | What to do |
|---|---|---|
| A management card keeps showing **Couldn't refresh** / **Status unavailable** | The node's root helper isn't answering | On the node: `systemctl status pimon-helper.socket`, `journalctl -u 'pimon-helper@*' -n 50`. `systemctl show pimon-helper.socket -p MaxConnections` should say `16`; if not, deploy again (or re-run `install.sh --role agent --enable-control`) |
| *Upload failed: 413* on the Images page | The front door's NGINX predates uploads | `sudo ./deploy/frontdoor.sh` on the hub's Pi |
| An image stays **Failed** with a SHA-256 mismatch | Corrupt or interrupted download | **Delete** it and add it again |
| A disk is greyed out on the Write image page | It's in use: the node runs from it, or it's mounted, swap or LVM/RAID/encrypted | The reason is under the disk; unmount it (`sudo umount /dev/sdX*`) and **Refresh** |
| *Join the cluster* is refused: needs `pimon_repo` | Not set in hub.yaml | See [Setting up](#setting-up-once) |
| The write fails while *Verifying* | Bad card, reader or cable (the disk was wiped at the start so it won't boot) | Try another card or reader |
| A join disk boots but never appears on the Cluster page | No network, can't reach the repo or hub, or the code expired (7 days) | On the new Pi: `sudo cat /var/log/pimon-firstboot.log`; it retries every minute for a while. Check `join_url` is reachable from it (`curl http://192.168.1.182:8080/healthz`). If the code expired, write the disk again |
| A profile's settings didn't all apply | A first-boot command or package failed (the rest still ran) | `sudo cat /var/log/pimon-firstboot.log`; fix the profile and re-run the step by hand |
| A Pi 4 won't boot its new SSD | The EEPROM still boots from SD first | See [Running a Pi 4 from a USB SSD](#disk-images-writing-sd-cards-and-ssds) |
| `pimon.pi.home.arpa` doesn't resolve | That device isn't using the front door's DNS, or Pi-hole isn't forwarding the zone | Use the Pi-hole forward in [Front door](#front-door-https-and-sign-in), or add the names to that device's `/etc/hosts` |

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
| agent | `GET /api/v1/services[/{name}]`, `POST …/{name}/actions/{action}`, `GET`/`PUT …/{name}/files/{id}` | `Authorization: Bearer <admin token>` |
| hub | `/api/nodes/{name}/services/…` (same shape, plus `…/{svc}/unbound-records`), `GET /api/audit` | Basic; `PUT`/`POST` also need `X-Pimon-Request: 1` |
| agent | `GET /api/v1/deploy`, `POST /api/v1/deploy/check`, `POST /api/v1/deploy/start` (`{"target_sha"}`) | admin token |
| hub | `GET /api/nodes/{name}/deploy`, `POST …/deploy/check`, `POST …/deploy/start` | Basic + `X-Pimon-Request: 1` on `POST` |
| agent | `GET /api/v1/os`, `POST /api/v1/os/actions/{refresh,upgrade,restart,reboot}` (`restart` takes `{"units": [...]}`) | admin token |
| hub | `GET /api/nodes/{name}/os`, `POST …/os/actions/{refresh,upgrade,restart,reboot}` | Basic + `X-Pimon-Request: 1` on `POST` |
| agent | `GET /api/v1/units/{unit}` (status + journal), `POST /api/v1/units/{unit}/{restart,reset}` (failed units only) | admin token |
| hub | `GET /api/failed-units` (every node's failed units); `GET /api/nodes/{name}/units/{unit}`, `POST …/units/{unit}/{restart,reset}` | viewer for the list; **admin** for a unit's log or to act; `X-Pimon-Request: 1` to act |
| agent | `GET /api/v1/stress`, `POST /api/v1/stress/start` (`{"areas", "hold_s", "burnin_s", "peer"}`), `POST /api/v1/stress/stop` | admin token |
| hub | `GET /api/nodes/{name}/stress`, `POST …/stress/start`, `POST …/stress/stop` | Basic + `X-Pimon-Request: 1` on `POST` |
| hub | `GET /api/cluster`; `POST/PUT /api/cluster/groups`, `DELETE …/groups/{group}`; `PUT /api/cluster/nodes/{name}/group`, `DELETE /api/cluster/nodes/{name}`; `POST /api/cluster/join-codes`, `DELETE …/join-codes/{id}` | Basic + `X-Pimon-Request: 1` on changes |
| hub | `POST /api/join` (`{"code", "name", "port", "token", "admin_token"}`) | join code only (used by `install.sh --join`) |
| agent | `GET /api/v1/disks`, `GET /api/v1/image`, `POST /api/v1/image/start`, `POST /api/v1/image/stop` | admin token |
| hub | `GET /api/images`, `GET /api/images/catalogue`; `POST /api/images/fetch` (`{"url"}`), `POST /api/images/upload?name=…` (raw body), `DELETE /api/images/{id}`; `GET /api/nodes/{name}/disks`, `GET …/image`, `POST …/image/start`, `POST …/image/stop` | viewer to read; admin + `X-Pimon-Request: 1` to change |
| hub | `GET /api/images/profiles`; `POST /api/images/profiles`, `PUT /api/images/profiles/{id}`, `DELETE /api/images/profiles/{id}`; `profile_id` in `POST …/image/start` | viewer to read; admin + `X-Pimon-Request: 1` to change |
| hub | `GET /api/images/blob/{id}` | `X-Pimon-Image-Ticket` only (used by a node's helper) |
| agent | `GET /api/v1/kismet`, `POST /api/v1/kismet/start` (`{"radio","mode","band","channel"}`), `POST /api/v1/kismet/stop`, `POST /api/v1/kismet/install`, `GET /api/v1/kismet/graph` | admin token |
| hub | `GET /api/nodes/{name}/kismet`, `POST …/kismet/start`, `POST …/kismet/stop`, `POST …/kismet/install`, `GET …/kismet/graph` | viewer to read status; **admin** for the live map (device addresses); admin + `X-Pimon-Request: 1` to change |
| agent | `GET /api/v1/wtools`, `POST /api/v1/wtools/install` (`{"tools":[…]}`), `POST /api/v1/wtools/remove` | admin token |
| hub | `GET /api/nodes/{name}/wtools`, `POST …/wtools/install`, `POST …/wtools/remove` | viewer to read; admin + `X-Pimon-Request: 1` to change |
| agent | `GET /api/v1/catalogue`, `POST /api/v1/catalogue/{item}/install\|remove` (`{"revision","options","allow_from"}`) | admin token |
| hub | `GET /api/catalogue` (the items) | viewer |
| hub | `GET /api/nodes/{name}/catalogue`, `POST …/catalogue/{item}/install` (`{"options","allow_from"}`), `POST …/catalogue/{item}/remove` | admin; `X-Pimon-Request: 1` to change |
| agent | `GET /api/v1/kiwix`, `POST /api/v1/kiwix/download` (`{"paths"}`), `POST /api/v1/kiwix/cancel`, `POST /api/v1/kiwix/delete` (`{"file","partial"?}`) | admin token |
| hub | `GET /api/kiwix/library` (`?refresh=true`); `GET /api/nodes/{name}/kiwix`, `POST …/kiwix/download` (`{"paths"}`, each in the library), `POST …/kiwix/cancel`, `POST …/kiwix/delete` (`{"file","partial"?}`) | viewer to read; admin + `X-Pimon-Request: 1` to change |
| hub | `GET /api/maps` (`?refresh=true`): map ZIMs on Pis with the Kiwix item; `GET /api/maps/{node}/{book}/c/{path}`: a file of that map, relayed from kiwix-serve; `GET /api/maps/{node}/{book}/search?q=`: places; `GET /api/maps/markers`, `POST /api/maps/markers` (`{"lat","lon","label","note"?}`), `DELETE /api/maps/markers/{id}` | viewer to read; operator + `X-Pimon-Request: 1` for markers |
| hub | `GET /api/maps/postcodes` (status); `GET /api/maps/postcodes/within?level=unit|sector|district|area&e1&n1&e2&n2` (OS grid box); `GET /api/maps/postcodes/nearest?e&n`; `GET /api/maps/postcodes/find?q=`; `POST /api/maps/postcodes/update` (fetch Code-Point Open from OS) | viewer to read; admin + `X-Pimon-Request: 1` to fetch |
| hub | `GET /api/maps/roadside` (status); `GET /api/maps/roadside/within?kinds=traffic_signals,speed_camera,red_light_camera,anpr,cctv&s&w&n&e`; `GET /api/maps/roadside/nearby?lat&lon` (nearest of each within 300 m); `POST /api/maps/roadside/update` (`{"s","w","n","e"}`: fetch from Overpass) | viewer to read; admin + `X-Pimon-Request: 1` to fetch |
| hub | `GET /api/maps/mesh` (status); `GET /api/maps/mesh/within?nets=meshtastic,meshcore,lorawan&s&w&n&e[&days]`; `GET /api/maps/mesh/node/{id}`; `GET /api/maps/mesh/nearby?nets&lat&lon[&days]` (nearest of each within 5 km); `POST /api/maps/mesh/update` (`{"s","w","n","e"}`: fetch from the public maps) | viewer to read; admin + `X-Pimon-Request: 1` to fetch |
| agent | `GET /api/v1/capture`, `POST /api/v1/capture/start` (`{"tool","radio","channel"?,"hop"?,"band"?,"dwell_ms"?}`), `POST /api/v1/capture/stop`, `POST /api/v1/capture/delete`, `POST /api/v1/capture/analyze` (`{"name"}`), `POST /api/v1/capture/inspect` (`{"name","packet"?,"offset"?,"limit"?,"filter"?}`), `POST /api/v1/capture/graph` (`{"name"}`), `POST /api/v1/capture/devices` (`{"name"}`), `POST /api/v1/capture/auth` (`{"name"}`), `GET /api/v1/capture/owned`, `POST /api/v1/capture/owned` (`{"kind","value","label"?}`), `POST /api/v1/capture/owned/remove` (`{"kind","value"}`), `GET /api/v1/capture/keys`, `POST /api/v1/capture/keys` (`{"ssid","passphrase"}`), `POST /api/v1/capture/keys/remove` (`{"ssid"}`), `GET /api/v1/capture/files/{name}` | admin token |
| hub | `GET /api/nodes/{name}/capture`, `POST …/capture/start`, `POST …/capture/stop`, `POST …/capture/delete`, `POST …/capture/analyze`, `POST …/capture/inspect`, `POST …/capture/graph`, `POST …/capture/devices`, `POST …/capture/auth`, `GET …/capture/owned`, `POST …/capture/owned`, `POST …/capture/owned/remove`, `GET …/capture/keys`, `POST …/capture/keys`, `POST …/capture/keys/remove`, `GET …/capture/files/{name}` | viewer to read status; **admin** to download a capture/hash file, inspect packets, map, read device identities, manage decryption keys or change; `X-Pimon-Request: 1` to change |
| agent | `GET /api/v1/router`, `GET /api/v1/router/config`, `POST /api/v1/router/config` (`{"host","serial",…,"password"?}`), `POST /api/v1/router/config/clear`, `GET /api/v1/router/clients`, `GET /api/v1/router/wifi`, `GET /api/v1/router/portmappings`, `POST /api/v1/router/reboot`, `POST /api/v1/router/ssid` (`{"index","enabled"}`), `POST /api/v1/router/radio` (`{"index","enabled"}`), `POST /api/v1/router/ssid-name` (`{"index","name"}`), `POST /api/v1/router/passphrase` (`{"index","passphrase"}`), `POST /api/v1/router/portmapping` (`{"external_port","internal_ip","internal_port","protocol"?,"description"?}`), `POST /api/v1/router/portmapping/delete` (`{"index"}`), `GET /api/v1/router/firewall`, `POST /api/v1/router/firewall/security` (`{"synflood"?,"portclamping"?}`), `POST /api/v1/router/firewall/rule` (`{"chain","params"}`), `POST /api/v1/router/firewall/rule/set` (`{"chain","index","params"}`), `POST /api/v1/router/firewall/rule/delete` (`{"chain","index"}`), `GET /api/v1/router/backups`, `POST /api/v1/router/backups`, `POST /api/v1/router/backups/restore-firewall` (`{"file","apply"?}`), `GET /api/v1/router/blocks`, `POST /api/v1/router/block` (`{"mac"}`), `POST /api/v1/router/unblock` (`{"mac"}`), `POST /api/v1/router/reconcile`, `POST /api/v1/router/pause` (`{"mac","minutes"}`), `POST /api/v1/router/schedule` (`{"mac","days","start","end","label"?}`), `POST /api/v1/router/schedule/delete` (`{"id"}`), `POST /api/v1/router/schedule/enable` (`{"id","enabled"}`), `POST /api/v1/router/speedtest` (`{"down_bytes"?,"up_bytes"?}`) | admin token |
| hub | `GET /api/nodes/{name}/router`, `GET …/router/config`, `POST …/router/config`, `POST …/router/config/clear`, `GET …/router/clients`, `GET …/router/wifi`, `GET …/router/portmappings`, `POST …/router/reboot`, `POST …/router/ssid`, `POST …/router/radio`, `POST …/router/ssid-name`, `POST …/router/passphrase`, `POST …/router/portmapping`, `POST …/router/portmapping/delete`, `GET …/router/firewall`, `POST …/router/firewall/security`, `POST …/router/firewall/rule`, `POST …/router/firewall/rule/set`, `POST …/router/firewall/rule/delete`, `GET …/router/backups`, `POST …/router/backups`, `POST …/router/backups/restore-firewall`, `GET …/router/blocks`, `POST …/router/block`, `POST …/router/unblock`, `POST …/router/reconcile`, `POST …/router/pause`, `POST …/router/schedule`, `POST …/router/schedule/delete`, `POST …/router/schedule/enable`, `POST …/router/speedtest`, `GET …/router/speedtests` (`?limit=`), `GET …/router/usage` (`?minutes=`), `GET …/router/usage/{mac}`, `GET …/router/activity` (`?minutes=`) | **admin** to read or change (password/passphrase never logged); `X-Pimon-Request: 1` to change |
| agent | `GET /api/v1/wifi`, `POST /api/v1/wifi/radios/{mac}/scan`, `POST …/radios/{mac}/survey?passes=3`, `POST …/radios/{mac}/probe` (`{"ssid","bssid","force"}`), `PUT /api/v1/wifi/radios/{mac}` (`{"roles": {"client", "ap", "monitor"}, "force"}`), `PUT /api/v1/wifi/country` (`{"country"}`) | admin token |
| hub | `GET /api/nodes/{name}/wifi`, `POST …/wifi/radios/{mac}/scan`, `POST …/survey?passes=3`, `POST …/radios/{mac}/probe`, `PUT …/wifi/radios/{mac}`, `PUT …/wifi/country` | viewer to read; admin + `X-Pimon-Request: 1` to change (probe is active and audited) |
| hub | `GET /api/assessments`; `GET /api/nodes/{name}/assessments`, `GET …/assessments/{id}`; `POST /api/nodes/{name}/assessments` (queue), `DELETE …/assessments/queued` | viewer to read; admin + `X-Pimon-Request: 1` to queue or cancel |

## Configuration reference

### Agent: `/etc/pimon/agent.yaml`

| Key | Default | Description |
|---|---|---|
| `listen_host` | `0.0.0.0` | Bind address |
| `listen_port` | `9101` | Bind port |
| `token_file` | `/etc/pimon/agent.token` | Bearer token (≥ 32 chars, mode 640) |
| `admin_token_file` | unset | Separate token for service control. Unset = no control API |
| `helper_socket` | `/run/pimon/helper.sock` | Privileged helper socket |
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
| `router_poll_interval_s` | `300` | How often the poller samples router per-device traffic (each sample opens a USP session) |
| `retention_days` | `7` | History retention (pruned hourly) |
| `stress_peer` | none | iperf3 server for new Pis' assessments, when the node has no `stress.peer` |
| `ca_file` | none | The cluster root CA certificate (written by `frontdoor.sh`); join commands made through the front door pin its fingerprint |
| `image_store` | `/var/lib/pimon/images` | Where downloaded and uploaded disk images are kept |
| `image_dirs` | `[]` | Folders of your own images, listed but never changed (not under `/home`: the hub can't see it) |
| `pimon_repo` | none | git URL new Pis clone pimon from; needed to write disks that join the cluster |
| `join_url` | how you reach the dashboard | Hub address new Pis join through, e.g. `http://192.168.1.182:8080` |
| `auth.username` / `auth.password_hash` | unset | Dashboard password login (admin); hash from `pimon-hub hash-password`. Local-only once `proxy_auth` is set |
| `proxy_auth.secret_file` | n/a | Shared secret the front door sends as `X-Pimon-Proxy-Secret` (≥ 32 chars, 640 root:pimon) |
| `proxy_auth.trusted_proxies` | `[127.0.0.1, ::1]` | Addresses/CIDRs the front door connects from |
| `proxy_auth.user_header` / `groups_header` | `Remote-User` / `Remote-Groups` | Identity headers set by Authelia |
| `proxy_auth.group_roles` | `admins`→admin, `operators`→operator, `viewers`→viewer | Authelia group → pimon role; anyone else signed in is a viewer |
| `tls_certfile` / `tls_keyfile` | unset | Serve the dashboard over HTTPS |
| `nodes[].name` | n/a | Unique node name (`[A-Za-z0-9_.-]`) |
| `nodes[].url` | n/a | Agent base URL |
| `nodes[].token_file` | n/a | That agent's token |
| `nodes[].admin_token_file` | unset | That agent's admin token; enables service control (needs `auth`) |
| `nodes[].ca_file` | unset | CA bundle for agents with private-CA certs |
| `nodes[].verify_tls` | `true` | Only disable for local testing; logged loudly |

### Helper: `/etc/pimon/helper.yaml` (root:root 0644)

| Key | Default | Description |
|---|---|---|
| `client_user` | `pimon` | Unix user allowed to call the helper, besides root |
| `backup_dir` | `/var/lib/pimon-helper/backups` | Previous versions of edited files |
| `backups_keep` | `20` | Backups kept per file |
| `max_file_bytes` | `262144` | Largest config file accepted |
| `services.<name>.kind` | `generic` | `unbound` adds cache flush and statistics |
| `services.<name>.unit` | n/a | systemd unit, e.g. `unbound.service` |
| `services.<name>.config_files` | `{}` | File id → absolute path. Only these files can be read or written |
| `services.<name>.validate_command` | `unbound-checkconf` (unbound), none (generic) | Must exit 0 or the change is rolled back |
| `services.<name>.reload_command` | `systemctl reload <unit>` | Used for "reload" |
| `services.<name>.control_command` | `unbound-control` | For flush and stats |
| `services.<name>.settle_s` | `2` | How long the unit must stay active after a change |
| `deploy.repo` | n/a | git checkout to deploy from (e.g. `/home/scottp/Pi`) |
| `deploy.user` | n/a | Checkout owner; git runs as this user, never root |
| `deploy.remote` / `deploy.branch` | `origin` / `main` | What "Check for updates" fetches |
| `deploy.install` | inferred | `install.sh` argument lists; default from the roles installed |
| `deploy.state_dir` | `/var/lib/pimon-helper/deploy` | Job state, last check and log |
| `os_updates.enabled` | `true` | Show the OS updates card and allow apt from the dashboard |
| `os_updates.mode` | `full-upgrade` | `full-upgrade` (Raspberry Pi OS advice) or `upgrade` (never adds/removes packages) |
| `os_updates.allow_reboot` | `true` | Let the dashboard reboot the node |
| `os_updates.state_dir` | `/var/lib/pimon-helper/os` | Job state, upgrade preview and log |
| `units.enabled` | `true` | Let the dashboard read the log of, restart and clear failed systemd units |
| `units.timeout_s` | `90` | How long `systemctl restart` of a failed unit may take |
| `units.settle_s` | `3` | How long a restarted unit must stay up to count as fixed |
| `stress.enabled` | `true` | Show the Stress test card |
| `stress.temp_limit_c` | `85.0` | Stop the run at this SoC temperature |
| `stress.hold_s` / `stress.burnin_s` | `300` / `1800` | Default hold per area and burn-in length (dashboard can change) |
| `stress.peer` / `stress.port` | none / `5201` | Default iperf3 server for the network test |
| `stress.work_dir` | `/var/tmp` | Scratch file for the storage test (must be on the disk under test) |
| `imaging.enabled` | `true` | Show the Write image card and allow writing disk images to unused disks |
| `imaging.state_dir` | `/var/lib/pimon-helper/image` | Job state and log |
| `wifi.enabled` | `true` | Show the Wi-Fi card and allow Wi-Fi changes |
| `wifi.state_file` | `/etc/pimon/wifi.json` | Roles per radio (no passphrases), read by `pimon-wifi.service` |
| `wifi.nm_connections_dir` | `/etc/NetworkManager/system-connections` | Where the client/AP keyfiles go |
| `wifi.nm_conf_file` | `/etc/NetworkManager/conf.d/90-pimon-wifi.conf` | Keeps NetworkManager off monitor interfaces |
| `wifi.country_file` | `/etc/modprobe.d/pimon-wifi-country.conf` | Regulatory country for later boots |
| `kismet.enabled` | `true` | Show the Kismet card and allow captures |
| `kismet.config_file` | `/etc/kismet/kismet_site.conf` | Rewritten on each start (source + httpd settings) |
| `kismet.log_dir` | `/var/lib/pimon-helper/kismet/logs` | Where Kismet writes capture logs |
| `kismet.bind` | `127.0.0.1:2501` | Where Kismet listens (loopback; the front door proxies it) |
| `kismet.httpd_prefix` | `/kismet` | Path the front door serves Kismet under |
| `kismet.user` | `null` | Unix user Kismet runs as (null = root; the package has no `kismet` user) |
| `wtools.enabled` | `true` | Show the Wireless tools card and allow install/remove |
| `wtools.state_dir` | `/var/lib/pimon-helper/wtools` | Job state and log for the tools installer |
| `catalogue.enabled` | `true` | Allow installing software from the Catalogue page on this node |
| `catalogue.state_dir` | `/var/lib/pimon-helper/catalogue` | What is installed, and the latest job's state and log |
| `kiwix.enabled` | `true` | Allow ZIM file downloads for the Kiwix catalogue item |
| `kiwix.state_dir` | `/var/lib/pimon-helper/kiwix` | The latest download's state and log |
| `capture.enabled` | `true` | Show the Packet capture card and allow captures |
| `capture.out_dir` | `/var/lib/pimon-captures` | Where pcaps are written (agent-readable, for download) |
| `capture.max_seconds` | `3600` | Safety cap: a running capture stops itself after this |
| `capture.keep` | `50` | Most pcaps to keep; oldest pruned on stop |
| `router.enabled` | `false` | Show the Router card; enable on the one LAN node that manages the router. Needs the `router` extra (`paho-mqtt`, `protobuf`) |
| `router.state_dir` | `/var/lib/pimon-helper/router` | Where the router credentials are stored (`router.json`, `0600`) |
| `router.usp_timeout_s` | `20` | USP request/connect timeout |
| `router.backups_keep` | `20` | How many config snapshots to keep (per node); older ones are pruned |

## Security notes

- **Sign-in and roles.** Behind a front door (NGINX + Authelia), set
  `proxy_auth`. The hub then takes the user and groups from Authelia's
  headers, but only on requests that come from a trusted proxy address *and*
  carry the shared secret. A LAN client can send a `Remote-User` header, but
  it can't know the secret. Roles:

  | Role | Can |
  |---|---|
  | viewer | see everything; change nothing |
  | operator | also run service actions: start/stop/reload, config files, unbound records |
  | admin | also deploy pimon, upgrade the OS, reboot, run stress tests, manage groups and add Pis |

  The hub enforces the role on every request; the dashboard only hides what a
  role can't use. The audit log records the signed-in user. With
  `proxy_auth` set, the `auth` password login is accepted only from the hub
  host itself (`ssh -L 18080:127.0.0.1:8080 <hub>`). It signs in as admin and
  is the way in when Authelia is down. `/api/join` needs a bypass rule in
  Authelia: a new Pi can't sign in, so the join code is its credential.

- Agents require a bearer token on every metrics call, and tokens live in
  root-owned 640 files. Firewall TCP 9101 on each Pi to the hub's address only
  (`install.sh --allow-from <hub-ip>` does this when ufw is active).
- Traffic is plain HTTP unless you set the TLS keys. On anything other than a
  trusted LAN, give agents and hub certificates from your private CA (TLS ≥ 1.2,
  SANs set) and point `nodes[].ca_file` at the CA.
- Dashboard auth is off until `auth` is set, and the hub logs a warning at startup.
- Both services run as the unprivileged `pimon` user under systemd sandboxing.
  Without `--enable-control` the agent is read-only.
- Service control is off unless the node has an admin token **and** the hub
  has `auth`. The admin token is separate from the monitoring token, so a
  leaked monitoring token cannot change anything. Mutating dashboard calls
  need an `X-Pimon-Request` header, which blocks cross-site request forgery
  against the browser's saved login. Every change is audit-logged on the hub
  and in the Pi's journal (`journalctl -t pimon-helper`).
- Root work is done only by `pimon-helper`: a socket-activated, per-request
  process restricted to the services and files in its root-owned config. It
  checks the caller's UID, refuses symlinks, and never takes a path from the
  network. Anyone with the admin token and dashboard login can rewrite
  unbound's config, so treat both as you would DNS-server admin rights. Over
  anything but a trusted LAN, use TLS between hub and agent.
- **Catalogue installs run item scripts as root**, but only those shipped in the
  node's own pimon: the hub sends an item's id, its expected hash and the form
  values. Values are checked on the hub and again on the node, and reach the
  script as environment variables. `catalogue: {enabled: false}` in
  `helper.yaml` turns it off on a node.
- **Dashboard deploys run whatever is on the deploy branch as root** on each
  node where `deploy:` is configured. Push access to that branch, or the
  dashboard login plus an admin token, is therefore root on those Pis. Protect
  the branch on GitHub, and remove the `deploy:` section from `helper.yaml` on
  any node that should only be updated by hand.

## Capacity

At 5 s polling, each node adds about 17 metrics × 17,280 samples a day to
SQLite (≈ 60 MB per node per week). If the hub runs on an SD card, raise
`poll_interval_s` or lower `retention_days`, or better, put `/var/lib/pimon` on
USB/NVMe storage.
