"""First-boot settings for a freshly written Raspberry Pi OS disk.

Rendered on the hub and copied onto the image's boot partition by the node's
helper, in both of the forms Raspberry Pi OS understands (the helper picks the
one the image uses):

* `cloudinit-rpi` (Trixie onwards): cloud-init's `user-data`, and
  `network-config` when Wi-Fi is set.
* `systemd` (Bookworm, the "Legacy" images): Raspberry Pi Imager's way, a
  `firstrun.sh` the kernel command line runs once on the first boot.

Standalone sets the hostname, user, SSH keys, locale and Wi-Fi. Joining also
installs `pimon-firstboot.service`, which clones pimon and runs
`install.sh --join` with a one-use join code once the network is up.
"""

from __future__ import annotations

import re
import shlex
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

if TYPE_CHECKING:
    from pimon.hub.profiles import Profile

FIRSTRUN_CMDLINE = (
    "systemd.run=/boot/firmware/firstrun.sh "
    "systemd.run_success_action=reboot systemd.unit=kernel-command-line.target"
)
# The groups Raspberry Pi OS gives its first user.
USER_GROUPS = (
    "users,adm,dialout,audio,netdev,video,plugdev,cdrom,games,input,gpio,spi,"
    "i2c,render,sudo"
)
_KEY_RE = re.compile(
    r"^(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|"
    r"sk-ssh-ed25519@openssh\.com|sk-ecdsa-sha2-nistp256@openssh\.com) "
    r"[A-Za-z0-9+/]+={0,3}( [^\r\n]{0,200})?$"
)
_RESERVED_USERS = {"root", "daemon", "bin", "sys", "nobody", "pimon", "authelia"}


class WiFi(BaseModel):
    ssid: str = Field(min_length=1, max_length=32, pattern=r"^[^\r\n;\"'\\]+$")
    password: str = Field(min_length=8, max_length=63, pattern=r"^[^\r\n\"'\\]+$")
    country: str = Field(default="GB", pattern=r"^[A-Z]{2}$")


class FirstBoot(BaseModel):
    """What the person writing the disk chose. Passwords are hashed here and
    never stored."""

    hostname: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
    user: str = Field(pattern=r"^[a-z_][a-z0-9_-]{0,31}$")
    password: str | None = Field(default=None, min_length=8, max_length=200)
    ssh_keys: list[str] = Field(default_factory=list, max_length=20)
    timezone: str = Field(
        default="Europe/London", pattern=r"^[A-Za-z_]+(/[A-Za-z0-9_+-]+){0,2}$"
    )
    keyboard: str = Field(default="gb", pattern=r"^[a-z]{2,8}$")
    wifi: WiFi | None = None

    @field_validator("user")
    @classmethod
    def _not_reserved(cls, v: str) -> str:
        if v in _RESERVED_USERS:
            raise ValueError(f"{v!r} is reserved; pick another user name")
        return v

    @field_validator("ssh_keys")
    @classmethod
    def _keys(cls, v: list[str]) -> list[str]:
        keys = [k.strip() for k in v if k.strip()]
        for k in keys:
            if not _KEY_RE.match(k):
                raise ValueError(f"not an SSH public key: {k[:40]}…")
        return keys

    @model_validator(mode="after")
    def _can_log_in(self) -> FirstBoot:
        if not self.password and not self.ssh_keys:
            raise ValueError(
                "give a password, an SSH key, or both: else nobody can log in"
            )
        return self


class Join(BaseModel):
    """How the new Pi joins: filled in by the hub, not the dashboard."""

    url: str
    code: str
    repo: str
    ca_fingerprint: str | None = None


def hash_password(password: str) -> str:
    """SHA-512 crypt, which both cloud-init and userconf accept. Python 3.13
    dropped the crypt module, so ask openssl (on every Pi OS install)."""
    proc = subprocess.run(
        ["openssl", "passwd", "-6", "-stdin"],
        input=password + "\n",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    out = proc.stdout.strip()
    if proc.returncode != 0 or not out.startswith("$6$"):
        raise RuntimeError(f"openssl passwd failed: {proc.stderr.strip()[:200]}")
    return out


def bootstrap_script(fb: FirstBoot, join: Join) -> str:
    """Runs once the network is up: clone pimon, then join with the code."""
    q = shlex.quote
    args = ["--join", join.url, "--code", join.code, "--name", fb.hostname]
    if join.ca_fingerprint:
        args += ["--ca-fingerprint", join.ca_fingerprint]
    host = re.sub(r"^[a-z+]+://([^/:]+).*$", r"\1", join.repo)
    return f"""#!/bin/bash
# Written by pimon: install pimon and join the cluster, once, on first boot.
set -euo pipefail
exec >>/var/log/pimon-firstboot.log 2>&1
echo "[$(date -Is)] pimon first boot: joining {join.url} as {fb.hostname}"
for _ in $(seq 1 120); do
    getent hosts {q(host)} >/dev/null && break
    sleep 5
done
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends git ca-certificates python3-venv
dest={q(f"/home/{fb.user}/Pi")}
if [[ ! -d "${{dest}}/.git" ]]; then
    runuser -u {q(fb.user)} -- git clone {q(join.repo)} "${{dest}}"
fi
cd "${{dest}}"
./deploy/install.sh {" ".join(q(a) for a in args)}
systemctl disable pimon-firstboot.service
rm -f /etc/systemd/system/pimon-firstboot.service /usr/local/sbin/pimon-firstboot
echo "[$(date -Is)] pimon first boot: done"
{REBOOT_IF_ASKED}"""


# A profile may ask for a reboot (kernel modules, EEPROM boot order). The last
# first-boot service to finish does it, so joining is never cut short.
REBOOT_FLAG = "/var/lib/pimon-firstboot/reboot"
REBOOT_IF_ASKED = f"""if [[ -e {REBOOT_FLAG} ]]; then
    rm -f {REBOOT_FLAG}
    echo "[$(date -Is)] rebooting, as the profile asked"
    systemctl reboot
fi
"""

BOOTSTRAP_UNIT = """[Unit]
Description=pimon first boot: install pimon and join the cluster
Wants=network-online.target
After=network-online.target time-sync.target pimon-profile.service
StartLimitIntervalSec=6h
StartLimitBurst=20

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/pimon-firstboot
# The network or the hub may not be there yet: keep trying for a while.
Restart=on-failure
RestartSec=60

[Install]
WantedBy=multi-user.target
"""


@dataclass(frozen=True)
class Oneshot:
    """A service that runs once on first boot (with the network up), then
    removes itself: /usr/local/sbin/<name> run by <name>.service."""

    name: str
    script: str
    unit: str

    @property
    def path(self) -> str:
        return f"/usr/local/sbin/{self.name}"

    @property
    def unit_path(self) -> str:
        return f"/etc/systemd/system/{self.name}.service"


def join_oneshot(fb: FirstBoot, join: Join) -> Oneshot:
    return Oneshot("pimon-firstboot", bootstrap_script(fb, join), BOOTSTRAP_UNIT)


def render_cloudinit(
    fb: FirstBoot, pw_hash: str | None, oneshots: list[Oneshot]
) -> dict[str, str]:
    user: dict[str, Any] = {
        "name": fb.user,
        "groups": USER_GROUPS,
        "shell": "/bin/bash",
        "lock_passwd": pw_hash is None,
        "sudo": "ALL=(ALL) NOPASSWD:ALL",
    }
    if pw_hash:
        user["passwd"] = pw_hash
    if fb.ssh_keys:
        user["ssh_authorized_keys"] = fb.ssh_keys
    cfg: dict[str, Any] = {
        "hostname": fb.hostname,
        "manage_etc_hosts": True,
        "users": [user],
        "ssh_pwauth": bool(pw_hash) and not fb.ssh_keys,
        "timezone": fb.timezone,
        "keyboard": {"layout": fb.keyboard, "model": "pc105"},
        "runcmd": [["systemctl", "enable", "--now", "ssh"]],
    }
    if oneshots:
        cfg["write_files"] = []
        for o in oneshots:
            cfg["write_files"] += [
                {"path": o.path, "permissions": "0700", "content": o.script},
                {"path": o.unit_path, "permissions": "0644", "content": o.unit},
            ]
        cfg["runcmd"] += [["systemctl", "daemon-reload"]] + [
            ["systemctl", "enable", "--now", "--no-block", f"{o.name}.service"]
            for o in oneshots
        ]
    files = {
        "user-data": "#cloud-config\n"
        + yaml.safe_dump(cfg, sort_keys=False, default_flow_style=False, width=1000)
    }
    if fb.wifi:
        net = {
            "network": {
                "version": 2,
                "wifis": {
                    "renderer": "NetworkManager",
                    "wlan0": {
                        "dhcp4": True,
                        "regulatory-domain": fb.wifi.country,
                        "access-points": {fb.wifi.ssid: {"password": fb.wifi.password}},
                        "optional": True,
                    },
                },
            }
        }
        files["network-config"] = yaml.safe_dump(net, sort_keys=False)
    return files


def render_firstrun(fb: FirstBoot, pw_hash: str | None, oneshots: list[Oneshot]) -> str:
    """Imager-style firstrun.sh for Bookworm images (no cloud-init there)."""
    q = shlex.quote
    # A locked account still needs a hash: a random one nobody knows.
    random_hash = '"$(openssl passwd -6 "$(openssl rand -hex 32)")"'
    hash_arg = q(pw_hash) if pw_hash else random_hash
    lines = [
        "#!/bin/bash",
        "# Written by pimon: first-boot settings. Runs once, then removes itself.",
        "set +e",
        f"NEW_HOSTNAME={q(fb.hostname)}",
        f"NEW_USER={q(fb.user)}",
        'CURRENT_HOSTNAME="$(tr -d " \\t\\n\\r" </etc/hostname)"',
        'echo "${NEW_HOSTNAME}" >/etc/hostname',
        'sed -i "s/127.0.1.1.*${CURRENT_HOSTNAME}/127.0.1.1\\t${NEW_HOSTNAME}/g"'
        " /etc/hosts",
        "# The image's first user (uid 1000) becomes NEW_USER.",
        "if [ -x /usr/lib/userconf-pi/userconf ]; then",
        f'    /usr/lib/userconf-pi/userconf "${{NEW_USER}}" {hash_arg}',
        "fi",
    ]
    if not pw_hash:
        lines.append('passwd -l "${NEW_USER}"')
    lines += [
        'HOME_DIR="$(getent passwd "${NEW_USER}" | cut -d: -f6)"',
        "systemctl enable ssh",
    ]
    if fb.ssh_keys:
        keys = "\n".join(fb.ssh_keys)
        lines += [
            'install -d -m 700 -o "${NEW_USER}" -g "${NEW_USER}" "${HOME_DIR}/.ssh"',
            f'printf "%s\\n" {q(keys)} >"${{HOME_DIR}}/.ssh/authorized_keys"',
            'chown "${NEW_USER}:${NEW_USER}" "${HOME_DIR}/.ssh/authorized_keys"',
            'chmod 600 "${HOME_DIR}/.ssh/authorized_keys"',
            "printf 'PasswordAuthentication no\\n' "
            ">/etc/ssh/sshd_config.d/10-pimon.conf",
        ]
    lines += [
        "rm -f /etc/localtime",
        f"echo {q(fb.timezone)} >/etc/timezone",
        "dpkg-reconfigure -f noninteractive tzdata",
        f"sed -i 's/^XKBLAYOUT=.*/XKBLAYOUT=\"{fb.keyboard}\"/' /etc/default/keyboard",
    ]
    if fb.wifi:
        nm = (
            "[connection]\nid=pimon-wifi\ntype=wifi\n\n"
            f"[wifi]\nmode=infrastructure\nssid={fb.wifi.ssid}\n\n"
            f"[wifi-security]\nkey-mgmt=wpa-psk\npsk={fb.wifi.password}\n\n"
            "[ipv4]\nmethod=auto\n\n[ipv6]\nmethod=auto\n"
        )
        path = "/etc/NetworkManager/system-connections/pimon-wifi.nmconnection"
        lines += [
            f"printf '%s' {q(nm)} >{path}",
            f"chmod 600 {path}",
            f"raspi-config nonint do_wifi_country {q(fb.wifi.country)} || true",
            "rfkill unblock wifi || true",
        ]
    if oneshots:
        lines.append("install -d -m 755 /usr/local/sbin")
    for o in oneshots:
        lines += [
            f"printf '%s' {q(o.script)} >{o.path}",
            f"chmod 700 {o.path}",
            f"printf '%s' {q(o.unit)} >{o.unit_path}",
            f"systemctl enable {o.name}.service",
        ]
    lines += [
        "rm -f /boot/firmware/firstrun.sh",
        "sed -i 's| systemd.run.*||g' /boot/firmware/cmdline.txt",
        "exit 0",
        "",
    ]
    return "\n".join(lines)


def render(
    fb: FirstBoot,
    mode: Literal["join", "standalone"],
    join: Join | None,
    profile: Profile | None = None,
    profile_name: str = "",
) -> dict[str, Any]:
    """Both forms, for the helper to pick from once it sees the image, plus
    the profile's boot-partition edits (config.txt, cmdline.txt)."""
    from pimon.hub.profiles import boot_edits, profile_oneshot

    pw_hash = hash_password(fb.password) if fb.password else None
    oneshots: list[Oneshot] = []
    has_join = mode == "join" and join is not None
    if profile is not None:
        o = profile_oneshot(profile, profile_name, reboot_self=not has_join)
        if o is not None:
            oneshots.append(o)
    if has_join:
        assert join is not None
        oneshots.append(join_oneshot(fb, join))
    out: dict[str, Any] = {
        "mode": mode,
        "cloudinit-rpi": {"files": render_cloudinit(fb, pw_hash, oneshots)},
        "systemd": {
            "files": {"firstrun.sh": render_firstrun(fb, pw_hash, oneshots)},
            "cmdline_append": FIRSTRUN_CMDLINE,
        },
    }
    if profile is not None:
        edits = boot_edits(profile, profile_name)
        if edits:
            out["boot_edits"] = edits
    return out
