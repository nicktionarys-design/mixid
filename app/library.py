"""
The MixID library: every song from every mix you've scanned (with your fixes
applied), which mixes and DJs played it, whether it's in your Serato library,
and a wishlist of the ones you don't own yet.
"""

import re
import time

from mixid_core import _norm, fmt_ts, is_url


def song_key(artist, title):
    # first credited artist only, so "Drake" and "Drake & 21 Savage" versions of a title still group
    a = re.split(r"\s*(?:,|&| x | and |feat\.?|ft\.?)\s*", (artist or "").lower())[0]
    return f"{_norm(title)}|{_norm(a)}"


def collect(jobs):
    songs = {}
    mixes = 0
    for j in jobs:
        tracks = j.tracks()
        if not tracks:
            continue
        mixes += 1
        dj = j.uploader or "Unknown DJ"
        for t in tracks:
            k = song_key(t["artist"], t["title"])
            s = songs.get(k)
            if s is None:
                s = songs[k] = {"key": k, "title": t["title"], "artist": t["artist"], "link": t.get("link", ""),
                                "mixes": [], "djs": set(), "last_seen": 0.0}
            if any(m["id"] == j.id for m in s["mixes"]):
                continue
            s["mixes"].append({"id": j.id, "title": j.display_title(), "dj": dj, "start": t["start"],
                               "ts": fmt_ts(t["start"]), "source": j.source if is_url(j.source) else ""})
            s["djs"].add(dj)
            s["last_seen"] = max(s["last_seen"], j.created)
    out = []
    for s in songs.values():
        s["count"] = len(s["mixes"])
        s["djs"] = sorted(s["djs"])
        out.append(s)
    return out, mixes


class Ownership:
    """Caches Serato lookups per song; recomputes when the Serato database changes."""

    def __init__(self, serato_library):
        self.lib = serato_library
        self._sig = None
        self._cache = {}

    def check(self, songs):
        self.lib.load()
        sig = self.lib._sig
        if sig != self._sig:
            self._sig, self._cache = sig, {}
        available = bool(sig and sig[0])
        for s in songs:
            if not available:
                s["owned"] = None
                continue
            if s["key"] not in self._cache:
                v = self.lib.match({"artist": s["artist"], "title": s["title"]})
                self._cache[s["key"]] = len(v)
            s["versions"] = self._cache[s["key"]]
            s["owned"] = self._cache[s["key"]] > 0
        return available


def djs(jobs):
    counts = {}
    for j in jobs:
        if j.tracks():
            d = j.uploader or "Unknown DJ"
            counts[d] = counts.get(d, 0) + 1
    return sorted(({"name": k, "mixes": v} for k, v in counts.items()), key=lambda x: (-x["mixes"], x["name"].lower()))


def query(songs, q="", dj="", min_mixes=1, sort="count"):
    q = (q or "").strip().lower()
    res = []
    for s in songs:
        if s["count"] < min_mixes:
            continue
        if dj and dj not in s["djs"]:
            continue
        if q and q not in f"{s['title']} {s['artist']}".lower() and not any(q in m["title"].lower() for m in s["mixes"]):
            continue
        res.append(s)
    if sort == "name":
        res.sort(key=lambda s: (s["title"].lower(), s["artist"].lower()))
    elif sort == "recent":
        res.sort(key=lambda s: -s["last_seen"])
    else:
        res.sort(key=lambda s: (-s["count"], -s["last_seen"], s["title"].lower()))
    return res
