"""
DJ insights for MixID, built from your Serato library's analysis (BPM and key)
of the songs you own:

- per mix: the BPM line and key path through the set, how many transitions are
  harmonic (Camelot-compatible), and the big tempo jumps
- across mixes: transition pairs DJs played back to back, ranked, with the ones
  you own both halves of marked as ready to practice
- per DJ: mixes, top songs, how much of their music you own, typical BPM
"""

import re
import statistics

from library import song_key
from mixid_core import fmt_ts, is_url

# ---------- keys ----------

_MAJOR = {"B": 1, "F#": 2, "GB": 2, "DB": 3, "C#": 3, "AB": 4, "G#": 4, "EB": 5, "D#": 5, "BB": 6, "A#": 6,
          "F": 7, "C": 8, "G": 9, "D": 10, "A": 11, "E": 12}
_MINOR = {"AB": 1, "G#": 1, "EB": 2, "D#": 2, "BB": 3, "A#": 3, "F": 4, "C": 5, "G": 6, "D": 7, "A": 8,
          "E": 9, "B": 10, "F#": 11, "GB": 11, "C#": 12, "DB": 12}


def camelot(key: str):
    """'Am' / 'A minor' / '8A' / '08a' / '1m' (Open Key) -> '8A'. None if unknown."""
    if not key:
        return None
    k = key.strip().replace("♯", "#").replace("♭", "b").replace(" ", "")
    m = re.match(r"^0?(\d{1,2})([ABab])$", k)
    if m and 1 <= int(m.group(1)) <= 12:
        return f"{int(m.group(1))}{m.group(2).upper()}"
    m = re.match(r"^(\d{1,2})([mdMD])$", k)              # Open Key notation
    if m and 1 <= int(m.group(1)) <= 12:
        n = ((int(m.group(1)) + 6) % 12) + 1
        return f"{n}{'A' if m.group(2).lower() == 'm' else 'B'}"
    m = re.match(r"^([A-Ga-g])([#b]?)(m|min|minor|maj|major)?$", k)
    if not m:
        return None
    note = (m.group(1).upper() + (m.group(2) or "")).upper()
    minor = (m.group(3) or "").lower() in ("m", "min", "minor")
    n = (_MINOR if minor else _MAJOR).get(note)
    return f"{n}{'A' if minor else 'B'}" if n else None


def key_step(a: str, b: str):
    """How two Camelot keys relate: 'same', 'relative', 'adjacent', 'boost' (+2), or 'clash'."""
    if not a or not b:
        return None
    na, la, nb, lb = int(a[:-1]), a[-1], int(b[:-1]), b[-1]
    d = (nb - na) % 12
    if na == nb and la == lb:
        return "same"
    if na == nb:
        return "relative"
    if la == lb and d in (1, 11):
        return "adjacent"
    if la == lb and d == 2:
        return "boost"
    return "clash"


HARMONIC = {"same", "relative", "adjacent", "boost"}


def bpm_value(s):
    try:
        v = float(str(s).strip())
        return v if 40 <= v <= 250 else None
    except (TypeError, ValueError):
        return None


def tempo_change(a, b):
    """Percent change from a to b, treating half/double time as the same tempo."""
    if not a or not b:
        return None
    best = min((b * f for f in (0.5, 1, 2)), key=lambda x: abs(x - a))
    return round(100 * (best - a) / a, 1)


# ---------- song lookups ----------

class SongInfo:
    """BPM/key per song from Serato, cached until the Serato database changes."""

    def __init__(self, serato_library):
        self.lib = serato_library
        self._sig = None
        self._cache = {}

    def get(self, artist, title):
        self.lib.load()
        if self.lib._sig != self._sig:
            self._sig, self._cache = self.lib._sig, {}
        k = song_key(artist, title)
        if k not in self._cache:
            v = self.lib.match({"artist": artist, "title": title})
            best = next((x for x in v if bpm_value(x.get("bpm")) or camelot(x.get("key"))), v[0] if v else None)
            self._cache[k] = None if not best else {"bpm": bpm_value(best.get("bpm")),
                                                    "key": camelot(best.get("key")), "raw_key": best.get("key", ""),
                                                    "versions": len(v)}
        return self._cache[k]

    @property
    def available(self):
        self.lib.load()
        return bool(self.lib._sig and self.lib._sig[0])


# ---------- per mix ----------

def mix_flow(job, info: SongInfo, energy=None):
    tracks = job.tracks()
    rows = []
    for t in tracks:
        si = info.get(t["artist"], t["title"])
        rows.append({"start": t["start"], "ts": fmt_ts(t["start"]), "title": t["title"], "artist": t["artist"],
                     "owned": si is not None, "bpm": si and si["bpm"], "key": si and si["key"],
                     "energy": (energy or {}).get(song_key(t["artist"], t["title"]))})
    trans = []
    for a, b in zip(rows, rows[1:]):
        step = key_step(a["key"], b["key"])
        tc = tempo_change(a["bpm"], b["bpm"])
        trans.append({"from": a["title"], "to": b["title"], "at": b["ts"], "start": b["start"],
                      "key_from": a["key"], "key_to": b["key"], "step": step,
                      "bpm_from": a["bpm"], "bpm_to": b["bpm"], "tempo": tc,
                      "jump": tc is not None and abs(tc) > 8})
    known_keys = [t for t in trans if t["step"]]
    harmonic = sum(1 for t in known_keys if t["step"] in HARMONIC)
    bpms = [r["bpm"] for r in rows if r["bpm"]]
    return {
        "serato": info.available,
        "tracks": rows,
        "transitions": trans,
        "stats": {
            "songs": len(rows), "known": sum(1 for r in rows if r["bpm"] or r["key"]),
            "owned": sum(1 for r in rows if r["owned"]),
            "key_pairs": len(known_keys), "harmonic": harmonic,
            "harmonic_pct": round(100 * harmonic / len(known_keys)) if known_keys else None,
            "bpm_min": min(bpms) if bpms else None, "bpm_max": max(bpms) if bpms else None,
            "bpm_median": round(statistics.median(bpms), 1) if bpms else None,
            "jumps": sum(1 for t in trans if t["jump"]),
        },
        "duration": job.duration,
    }


# ---------- across mixes ----------

def transition_ideas(jobs, info: SongInfo, dj=""):
    pairs = {}
    for j in jobs:
        if dj and (j.uploader or "Unknown DJ") != dj:
            continue
        tr = j.tracks()
        for a, b in zip(tr, tr[1:]):
            ka, kb = song_key(a["artist"], a["title"]), song_key(b["artist"], b["title"])
            if ka == kb:
                continue
            p = pairs.setdefault((ka, kb), {"a": {"title": a["title"], "artist": a["artist"]},
                                            "b": {"title": b["title"], "artist": b["artist"]},
                                            "mixes": [], "djs": set()})
            if any(m["id"] == j.id for m in p["mixes"]):
                continue
            p["mixes"].append({"id": j.id, "title": j.display_title(), "at": fmt_ts(b["start"]),
                               "start": b["start"], "source": j.source if is_url(j.source) else ""})
            p["djs"].add(j.uploader or "Unknown DJ")
    out = []
    for p in pairs.values():
        ia = info.get(p["a"]["artist"], p["a"]["title"])
        ib = info.get(p["b"]["artist"], p["b"]["title"])
        step = key_step(ia and ia["key"], ib and ib["key"])
        tc = tempo_change(ia and ia["bpm"], ib and ib["bpm"])
        out.append({**p, "djs": sorted(p["djs"]), "count": len(p["mixes"]),
                    "own_a": ia is not None, "own_b": ib is not None, "ready": ia is not None and ib is not None,
                    "key_a": ia and ia["key"], "key_b": ib and ib["key"], "bpm_a": ia and ia["bpm"],
                    "bpm_b": ib and ib["bpm"], "step": step, "tempo": tc})
    out.sort(key=lambda x: (-x["count"], not x["ready"], x["step"] not in HARMONIC if x["step"] else True,
                            x["a"]["title"].lower()))
    return out


def dj_profiles(jobs, info: SongInfo):
    by = {}
    for j in jobs:
        if j.tracks():
            by.setdefault(j.uploader or "Unknown DJ", []).append(j)
    out = []
    for name, js in by.items():
        counts, titles = {}, {}
        for j in js:
            for t in j.tracks():
                k = song_key(t["artist"], t["title"])
                counts[k] = counts.get(k, 0) + 1
                titles[k] = (t["title"], t["artist"])
        owned, bpms, keys = 0, [], {}
        for k, (ti, ar) in titles.items():
            si = info.get(ar, ti)
            if si:
                owned += 1
                if si["bpm"]:
                    bpms.append(si["bpm"])
                if si["key"]:
                    keys[si["key"]] = keys.get(si["key"], 0) + 1
        top = sorted(counts.items(), key=lambda kv: (-kv[1], titles[kv[0]][0].lower()))[:12]
        out.append({
            "name": name, "mixes": [{"id": j.id, "title": j.display_title(), "status": j.status,
                                     "tracks": len(j.tracks()), "created": j.created} for j in sorted(js, key=lambda j: -j.created)],
            "unique_songs": len(titles), "owned": owned,
            "owned_pct": round(100 * owned / len(titles)) if titles else 0,
            "bpm_median": round(statistics.median(bpms)) if bpms else None,
            "bpm_low": round(min(bpms)) if bpms else None, "bpm_high": round(max(bpms)) if bpms else None,
            "top_keys": [k for k, _ in sorted(keys.items(), key=lambda kv: -kv[1])[:3]],
            "top_songs": [{"title": titles[k][0], "artist": titles[k][1], "count": c} for k, c in top],
        })
    out.sort(key=lambda d: (-len(d["mixes"]), d["name"].lower()))
    return out
