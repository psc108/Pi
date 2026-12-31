"""The map service: the Map page's own data, on whichever Pi has the Map item.

The Map catalogue item runs `python -m pimon.mapsvc` as `pimon-map.service` on
one Pi. It keeps the Map page's layers there, and fetches them there:

* markers people drop on the map (markers.db);
* postcodes from OS Code-Point Open (postcodes.db);
* traffic lights and cameras from OpenStreetMap (roadside.db);
* Meshtastic, MeshCore and LoRaWAN nodes from public maps (mesh.db).

It listens only on a unix socket. The Pi's agent relays the hub's calls to it
(`/api/v1/map/...`, admin token), so it needs no port of its own and no
token: the socket's folder is open to the agent's user and no one else.

The base map itself (vector tiles) stays in Kiwix map ZIMs, served by
kiwix-serve on any Pi with the Kiwix item.

Moving the map to another Pi ("handover"): the old Pi's service snapshots its
databases and checksums them and the map ZIMs; the new Pi's helper pulls
each file through the hub with a one-time ticket, checks it and puts it in
place. See `handover.py` here, `pimon.helper.mapmove` and `pimon.hub.maps`.
"""

from __future__ import annotations

import re
from pathlib import Path

ITEM_ID = "map"
UNIT = "pimon-map.service"
SERVICE_USER = "pimon-map"
DATA_DIR = Path("/var/lib/pimon-map")
SOCKET = Path("/run/pimon-map/api.sock")
HANDOVER_DIRNAME = "handover"

# The databases a move carries, in the order they are sent.
DB_FILES = ("markers.db", "postcodes.db", "roadside.db", "mesh.db")

# Map ZIM files, as kiwix-serve and Kiwix name them:
# maps_en_united-kingdom_2026-06.zim. A narrower form of the Kiwix item's
# file pattern, so nothing but a map is ever copied.
MAP_ZIM_PATTERN = r"^maps_[a-z0-9][a-z0-9._-]{0,150}\.zim$"
MAP_ZIM_RE = re.compile(MAP_ZIM_PATTERN)

# How a move's files are named on the wire: "db/markers.db", "zim/maps_...zim".
HANDOVER_KINDS = ("db", "zim")


def handover_name_ok(kind: str, name: str) -> bool:
    if kind == "db":
        return name in DB_FILES
    if kind == "zim":
        return bool(MAP_ZIM_RE.match(name))
    return False
