"""Keystone's keys, database and config, for install.sh.

Run with Keystone's own Python. Everything that several Keystone Pis must agree
on (token keys, credential keys, the database password) is derived from the
shared key, so no files have to be copied between them.
"""

from __future__ import annotations

import base64
import configparser
import hashlib
import ipaddress
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pymysql

ETC = Path("/etc/keystone")
CONF = ETC / "keystone.conf"
DB_PORT = 3307  # the local proxy, see install.sh
KEEP_KEYS = 3
DENIED = (1045, 1698)  # MariaDB answers with either


def die(message: str) -> None:
    sys.exit(f"ERROR: {message}")


def derive(shared_key: str, purpose: str) -> bytes:
    # Slow on purpose: a token leaks enough to test guesses of a weak key.
    return hashlib.scrypt(
        shared_key.encode(), salt=f"pimon-keystone-{purpose}".encode(),
        n=2**15, r=8, p=1, maxmem=2**26, dklen=32,
    )  # fmt: skip


def stored_db_password() -> str | None:
    conf = configparser.ConfigParser(interpolation=None)
    conf.read(CONF)
    url = conf.get("database", "connection", fallback="")
    return url.split("@")[0].rsplit(":", 1)[-1] if "@" in url else None


def write(path: Path, text: str, mode: int = 0o640) -> None:
    tmp = path.with_name(path.name + ".new")
    tmp.touch(mode=0o600)
    tmp.write_text(text)
    shutil.chown(tmp, "root", "keystone")
    tmp.chmod(mode)
    tmp.replace(path)


def install_key(name: str, key: bytes) -> None:
    """Make `key` the newest in a key directory. Older ones stay for a while,
    so what they encrypted can still be read."""
    folder = ETC / name
    folder.mkdir(mode=0o750, exist_ok=True)
    shutil.chown(folder, "root", "keystone")
    existing = sorted(int(p.name) for p in folder.iterdir() if p.name.isdigit())
    text = base64.urlsafe_b64encode(key).decode()
    if existing and (folder / str(existing[-1])).read_text() == text:
        return
    number = existing[-1] + 1 if existing else 1
    write(folder / str(number), text)
    for old in [*existing, number][:-KEEP_KEYS]:
        (folder / str(old)).unlink()


def connect(user: str, password: str, database: str | None = None):
    return pymysql.connect(
        host="127.0.0.1", port=DB_PORT, user=user, password=password,
        database=database, connect_timeout=15, autocommit=True,
    )  # fmt: skip


def works(password: str) -> bool:
    try:
        connect("keystone", password, "keystone").close()
    except pymysql.err.OperationalError as exc:
        if exc.args[0] in (*DENIED, 1044, 1049):  # 1044, 1049: no such database
            return False
        unreachable(exc)
    return True


def unreachable(exc: Exception) -> None:
    die(
        f"can't reach MySQL on {os.environ['OPT_DB_HOSTS']} ({exc.args[-1]}). Check it "
        "is running and that its 'Allow from' includes this Pi"
    )


def prepare_database(password: str, installed_before: bool) -> None:
    if works(password):
        return
    admin_password = os.environ["OPT_DB_ADMIN_PASSWORD"]
    if not admin_password:
        die(
            "Keystone can't sign in to its database. On the first Keystone Pi, fill in "
            "MySQL admin password; on the others, use the first one's shared key"
        )
    try:
        db = connect("admin", admin_password)
    except pymysql.err.OperationalError as exc:
        if exc.args[0] in DENIED:
            die("MySQL refused the MySQL admin password")
        unreachable(exc)
    with db, db.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM mysql.user WHERE user = 'keystone'")
        if cur.fetchone()[0] and not installed_before:
            die(
                "the database belongs to a Keystone with a different shared key; use "
                "that key here. If it is lost, drop the MySQL user 'keystone' first"
            )
        cur.execute("CREATE DATABASE IF NOT EXISTS keystone CHARACTER SET utf8mb3")
        cur.execute("CREATE USER IF NOT EXISTS 'keystone'@'%%' IDENTIFIED BY %s",
                    (password,))  # fmt: skip
        cur.execute("ALTER USER 'keystone'@'%%' IDENTIFIED BY %s", (password,))
        cur.execute("GRANT ALL PRIVILEGES ON keystone.* TO 'keystone'@'%'")
    print("database ready")


def cmd_prepare() -> None:
    shared_key = os.environ["OPT_SHARED_KEY"]
    stored = stored_db_password()
    if shared_key:
        password = derive(shared_key, "database").hex()
    elif stored:
        password = stored
    else:
        die("fill in Shared key: use Generate on the first Keystone Pi, save it, and "
            "give the others the same one")  # fmt: skip
    prepare_database(password, stored is not None)
    if shared_key:
        install_key("fernet-keys", derive(shared_key, "fernet"))
        install_key("credential-keys", derive(shared_key, "credential"))
    write(
        CONF,
        f"""\
# Written by pimon (catalogue item: keystone). Changes here are overwritten.
[database]
connection = mysql+pymysql://keystone:{password}@127.0.0.1:{DB_PORT}/keystone

[token]
provider = fernet

[fernet_tokens]
key_repository = {ETC}/fernet-keys/
max_active_keys = {KEEP_KEYS}

[credential]
key_repository = {ETC}/credential-keys/
""",
    )


def cmd_endpoints(url: str) -> None:
    """Create the admin user and the endpoints, or just correct the endpoints."""
    password, region = os.environ["OPT_ADMIN_PASSWORD"], os.environ["OPT_REGION"]
    if password:
        subprocess.run(
            [
                Path(sys.prefix) / "bin" / "keystone-manage", "bootstrap",
                "--bootstrap-region-id", region,
                *(a for i in ("admin", "internal", "public")
                  for a in (f"--bootstrap-{i}-url", url)),
            ],
            # By environment, so it never shows in the process list.
            env={**os.environ, "OS_BOOTSTRAP_PASSWORD": password},
            user="keystone", group="keystone", extra_groups=[], check=True,
        )  # fmt: skip
        return
    with connect("keystone", stored_db_password() or "", "keystone") as db:
        cur = db.cursor()
        where = ("WHERE region_id = %s AND service_id IN "
                 "(SELECT id FROM service WHERE type = 'identity')")  # fmt: skip
        cur.execute(f"SELECT COUNT(*) FROM endpoint {where}", (region,))
        if not cur.fetchone()[0]:
            die(f"nothing is set up for region {region} yet: fill in Keystone admin "
                "password")  # fmt: skip
        cur.execute(f"UPDATE endpoint SET url = %s {where}", (url, region))


def cmd_interface(address: str, shared: str) -> None:
    """Print 'interface prefix-length' for this Pi's address."""
    out = subprocess.run(
        ["ip", "-json", "-4", "addr"], capture_output=True, text=True, check=True
    )
    for link in json.loads(out.stdout):
        for a in link["addr_info"]:
            if a.get("local") == address:
                net = ipaddress.ip_interface(f"{address}/{a['prefixlen']}").network
                if ipaddress.ip_address(shared) not in net:
                    die(f"Shared address {shared} is not on this Pi's network, {net}")
                print(link["ifname"], a["prefixlen"])
                return
    die(f"no network interface has {address}")


if __name__ == "__main__":
    commands = {
        "prepare": cmd_prepare,
        "endpoints": cmd_endpoints,
        "interface": cmd_interface,
    }
    commands[sys.argv[1]](*sys.argv[2:])
