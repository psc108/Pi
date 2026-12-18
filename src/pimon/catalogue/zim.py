"""ZIM files for the Kiwix catalogue item: what the hub lists and a node fetches.

A ZIM file is named by its path under Kiwix's download area, e.g.
"wikipedia/wikipedia_en_all_maxi_2026-08.zim". That is all the dashboard ever
sends a node: the node builds the URL itself, on DOWNLOAD_BASE only, reads the
file's size and SHA-256 from the metalink Kiwix publishes next to it, and
checks the download against them.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from typing import Any

LIBRARY_URL = "https://library.kiwix.org/catalog/v2/entries?count=-1"
DOWNLOAD_BASE = "https://download.kiwix.org/zim/"
# The library links to a load balancer in front of the same files.
_LINK_BASES = (DOWNLOAD_BASE, "https://lb.download.kiwix.org/zim/")

PATH_PATTERN = r"^[a-z0-9_]{1,40}/[a-z0-9][a-z0-9._-]{0,150}\.zim$"
FILE_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,150}\.zim$"
_PATH_RE = re.compile(PATH_PATTERN)
_FILE_RE = re.compile(FILE_PATTERN)
# "wikipedia_en_all_maxi_2026-08.zim": the book, then the month it was made.
_DATED_RE = re.compile(r"^(?P<book>.+)_(?P<date>\d{4}-\d{2})\.zim$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

_ATOM = "{http://www.w3.org/2005/Atom}"
_METALINK = "{urn:ietf:params:xml:ns:metalink}"


class ZimError(ValueError):
    pass


def check_path(path: Any) -> str:
    if not isinstance(path, str) or not _PATH_RE.match(path) or ".." in path:
        raise ZimError(
            "not a ZIM file path like wikipedia/wikipedia_en_all_2026-08.zim"
        )
    return path


def check_file(name: Any) -> str:
    if not isinstance(name, str) or not _FILE_RE.match(name) or ".." in name:
        raise ZimError("not a ZIM file name")
    return name


def book_of(filename: str) -> tuple[str, str]:
    """("wikipedia_en_all_maxi", "2026-08") for a dated file; else (stem, "")."""
    m = _DATED_RE.match(filename)
    if m:
        return m["book"], m["date"]
    return filename.removesuffix(".zim"), ""


def metalink_url(path: str) -> str:
    return DOWNLOAD_BASE + check_path(path) + ".meta4"


def _text(el: ET.Element, tag: str) -> str:
    return (el.findtext(_ATOM + tag) or "").strip()


def parse_library(data: bytes) -> list[dict[str, Any]]:
    """The Kiwix library's OPDS feed as compact entries, biggest books first
    within a title. Entries without a downloadable ZIM are left out."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ZimError(f"the Kiwix library is not readable: {exc}") from exc
    out: list[dict[str, Any]] = []
    for entry in root.iter(_ATOM + "entry"):
        link = next(
            (lk for lk in entry.iter(_ATOM + "link")
             if lk.get("type") == "application/x-zim"),
            None,
        )  # fmt: skip
        if link is None:
            continue
        href = (link.get("href") or "").removesuffix(".meta4")
        base = next((b for b in _LINK_BASES if href.startswith(b)), None)
        if base is None:
            continue
        path = href[len(base) :]
        if not _PATH_RE.match(path):
            continue
        filename = path.rsplit("/", 1)[1]
        book, date = book_of(filename)
        try:
            size = int(link.get("length") or 0)
            articles = int(_text(entry, "articleCount") or 0)
        except ValueError:
            size, articles = 0, 0
        tags = _text(entry, "tags").split(";")
        out.append({
            "path": path,
            "book": book,
            "date": date,
            "title": _text(entry, "title")[:200],
            "summary": _text(entry, "summary")[:400],
            "language": _text(entry, "language")[:40],
            "category": _text(entry, "category")[:40] or path.split("/", 1)[0],
            "flavour": _text(entry, "flavour")[:20],
            "size": size,
            "articles": articles,
            "pictures": "_pictures:no" not in tags,
        })  # fmt: skip
    out.sort(key=lambda e: (e["title"].lower(), -e["size"]))
    return out


def parse_metalink(data: bytes, filename: str) -> dict[str, Any]:
    """Size, SHA-256 and HTTPS mirror URLs for `filename`, best first."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ZimError(f"Kiwix's metalink is not readable: {exc}") from exc
    for f in root.iter(_METALINK + "file"):
        if f.get("name") != filename:
            continue
        sha = next(
            ((h.text or "").strip().lower() for h in f.iter(_METALINK + "hash")
             if h.get("type") == "sha-256"),
            "",
        )  # fmt: skip
        try:
            size = int((f.findtext(_METALINK + "size") or "").strip())
        except ValueError:
            size = 0
        if not _SHA256_RE.match(sha) or size <= 0:
            raise ZimError("Kiwix's metalink has no size or SHA-256 for the file")
        urls: list[tuple[int, str]] = []
        for u in f.iter(_METALINK + "url"):
            url = (u.text or "").strip()
            # Only real mirrors of this very file, and only over HTTPS.
            if url.startswith("https://") and url.endswith("/" + filename):
                try:
                    prio = int(u.get("priority") or 999)
                except ValueError:
                    prio = 999
                urls.append((prio, url))
        urls.sort()
        return {"size": size, "sha256": sha, "urls": [u for _, u in urls]}
    raise ZimError(f"Kiwix's metalink does not describe {filename}")
