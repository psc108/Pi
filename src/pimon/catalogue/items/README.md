# Catalogue items

Each directory here is one item on the dashboard's **Catalogue** page. The
directory name is its id (lower case, digits, hyphens). Commit it, deploy pimon
to the hub and to the Pi, and it appears.

| File | Needed | Purpose |
|---|---|---|
| `item.yaml` | yes | What it is and what the form asks for |
| `install.sh` | no | Configures it, after the packages are installed |
| `remove.sh` | no | Undoes `install.sh`, before the packages are removed |
| anything else | no | Templates and so on, found through `ITEM_DIR` (no subdirectories) |

## `item.yaml`

```yaml
name: Example server
version: "1.0"              # shown on the page; quote it
category: Databases         # heading it is listed under
summary: One line for the card
description: A paragraph for its own page.
keeps: the databases in /var/lib/example.   # shown before removing it
packages: [example-server]  # apt
units: [example.service]    # must be active, or the install fails
ports:                      # opened in ufw to the "Allow from" address
  - {port: 1234, proto: tcp, label: clients}
  - {port: 5678, label: cluster, from_option: members}  # only to those Pis,
                            # and before install.sh runs
  - {proto: vrrp, from_option: members}    # for a floating address (keepalived)
timeout_min: 30             # for the whole job, packages included
options:
  - {key: region, label: Region, default: RegionOne, pattern: "[A-Za-z0-9]+"}
  - {key: workers, label: Workers, type: int, default: 2, min: 1, max: 8}
  - {key: backend, label: Backend, type: choice, choices: [disk, memory]}
  - {key: debug, label: Debug logging, type: bool}
  - {key: admin_password, label: Admin password, type: secret}
  - {key: members, label: Cluster members, type: addresses, required: false}
  - {key: note, label: Note, required: false, help: Shown under the field}
```

## Scripts

They run as root with bash, with no input, in a private copy of the directory.

- Options arrive as `OPT_<KEY>` (`OPT_REGION`, `OPT_DEBUG=true`), never pasted
  into the script. Quote them. One left blank is an empty string.
- `remove.sh` gets the settings the item was installed with, except secrets:
  pimon doesn't store those.
- `install.sh` must be safe to run again. "Install again" is how settings are
  changed, an item is updated and a failed install is retried.
- Secrets are blanked out of the log where they appear as typed. Don't print
  them encoded, or pass them on a command line, where any user can see them.
- `ITEM_DIR` is readable by root only, so copy a file out before another user
  needs it.
- Exit non-zero on failure (`set -euo pipefail`).

`pytest tests/test_catalogue.py` checks every item here.
