"""
Next-song finder and practice queue.

Finder: pick a song you own and get songs you own ranked as what to play next (or before it).
Evidence counts most (DJs played it that way, you did, you tagged or starred it); key and tempo fit
come next. Pairs DJs played that you don't own both halves of are listed separately.

Practice: transition pairs you want to drill, with a status and count, and a Serato crate.
"""

import json
import re
import time
from pathlib import Path

from insights import HARMONIC, bpm_value, camelot, key_step, tempo_change
from library import song_key
import safeio

STEP_SCORE = {"same": 3.0, "relative": 2.6, "adjacent": 2.6, "boost": 1.6, "clash": -1.5}


def _w(s):
    return re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower())


_TOOL = re.compile(r"\b(loops?|samples?|sfx|fx|drum ?kit|scratch|air ?horn|siren|one ?shot|sound ?effect|dj ?tool|beat ?\d+)\b", re.I)


def _not_a_song(t):
    """Serato's bundled samples, loops and DJ tools aren't songs to mix into."""
    p = t.get("path", "")
    return "/_Serato_/" in p or bool(_TOOL.search(t.get("title", "") + " " + Path(p).parent.name))


class Catalog:
    """Your Serato library collapsed to one entry per song (best-analysed version wins)."""

    def __init__(self, library):
        self.lib = library
        self._sig = None
        self.songs = {}

    def load(self):
        self.lib.load()
        if self._sig == self.lib._sig:
            return self
        songs = {}
        for t in self.lib.tracks:
            if _not_a_song(t):
                continue
            k = song_key(t["artist"], t["title"])
            bpm, key = bpm_value(t.get("bpm")), camelot(t.get("key"))
            cur = songs.get(k)
            score = (bool(bpm) + bool(key), not t.get("missing"))
            if cur is None or score > cur["_q"]:
                songs[k] = {"k": k, "artist": t["artist"], "title": t["title"], "bpm": bpm, "key": key,
                            "path": t["path"], "_q": score, "versions": (cur or {}).get("versions", 0) + 1,
                            "genre": (t.get("genre") or "").strip(), "length": t.get("length")}
            else:
                cur["versions"] += 1
        self.songs, self._sig = songs, self.lib._sig
        return self

    def search(self, q, limit=25):
        toks = _w(q).split()
        if not toks:
            return []
        out = []
        for s in self.load().songs.values():
            hay = _w(s["title"] + " " + s["artist"])
            if all(t in hay for t in toks):
                starts = _w(s["title"]).startswith(toks[0])
                out.append((not starts, len(s["title"]), s))
        out.sort(key=lambda x: (x[0], x[1]))
        return [public(s) for _, _, s in out[:limit]]


def public(s):
    return {"k": s["k"], "artist": s["artist"], "title": s["title"], "bpm": s["bpm"], "key": s["key"]}


def _tempo_score(tc):
    if tc is None:
        return 0.0
    a = abs(tc)
    return 2.0 if a <= 2 else 1.4 if a <= 4 else 0.6 if a <= 6 else -0.5 if a <= 10 else -2.0


def find(catalog, log, artist, title, direction="next", harmonic_only=False, tempo_max=None, limit=40):
    """Rank songs you own to play after (or before) this one."""
    cat = catalog.load()
    k0 = song_key(artist, title)
    me = cat.songs.get(k0) or {"k": k0, "artist": artist, "title": title, "bpm": None, "key": None}
    nxt = direction != "prev"

    # evidence from the transition log
    ev = {}
    for e in log:
        a, b = (e["a"], e["b"]) if nxt else (e["b"], e["a"])
        if song_key(a["artist"], a["title"]) != k0:
            continue
        kb = song_key(b["artist"], b["title"])
        d = ev.setdefault(kb, {"song": b, "djs": set(), "plays": [], "mine": 0, "tags": set(), "fav": False})
        d["djs"].add(e["dj"])
        d["mine"] += e["kind"] == "mine"
        d["tags"].update(e["tags"])
        d["fav"] = d["fav"] or e["fav"]
        d["plays"].append({"id": e["id"], "dj": e["dj"], "set": e["set_title"], "at": e["at_label"],
                           "preview": e["preview"], "kind": e["kind"]})

    def fit(s):
        a, b = (me, s) if nxt else (s, me)
        step = key_step(a["key"], b["key"])
        tc = tempo_change(a["bpm"], b["bpm"])
        return step, tc

    rows = []
    for k, s in cat.songs.items():
        if k == k0:
            continue
        step, tc = fit(s)
        d = ev.get(k)
        if harmonic_only and step not in HARMONIC:
            continue
        if tempo_max is not None and (tc is None or abs(tc) > tempo_max) and not d:
            continue
        score = STEP_SCORE.get(step, 0.0) + _tempo_score(tc)
        reasons = []
        if d:
            others = sorted(x for x in d["djs"] if x != "Me")
            score += 6 + 2.5 * len(others) + 3 * d["mine"] + (4 if d["fav"] else 0) + len(d["tags"])
            if others:
                reasons.append(("dj", f"{', '.join(others[:3])}{' +' + str(len(others) - 3) if len(others) > 3 else ''} played it"))
            if d["mine"]:
                reasons.append(("mine", f"you played it {d['mine']}x" if d["mine"] > 1 else "you played it"))
            if d["fav"]:
                reasons.append(("fav", "starred"))
        elif score < 3.5:      # without evidence, only show strong key + tempo fits
            continue
        rows.append({**public(s), "step": step, "tempo": tc, "score": round(score, 2), "reasons": reasons,
                     "tags": sorted(d["tags"]) if d else [], "plays": d["plays"][:6] if d else [],
                     "proven": bool(d)})
    rows.sort(key=lambda r: (-r["score"], r["title"].lower()))
    proven = [r for r in rows if r["proven"]]
    fits = [r for r in rows if not r["proven"]][:limit]

    # proven pairs you can't play yet
    missing = []
    for kb, d in ev.items():
        if kb in cat.songs or kb == k0:
            continue
        missing.append({"artist": d["song"]["artist"], "title": d["song"]["title"],
                        "djs": sorted(d["djs"]), "count": len(d["plays"]), "plays": d["plays"][:3]})
    missing.sort(key=lambda m: -m["count"])
    return {"song": public(me), "owned": k0 in cat.songs, "direction": "next" if nxt else "prev",
            "proven": proven, "fits": fits, "missing": missing[:20]}


# ---------- practice ----------

class Practice:
    def __init__(self, path: Path):
        self.path = path
        self.items = []
        if path.exists():
            try:
                self.items = json.loads(path.read_text())
            except ValueError:
                self.items = []

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.path, json.dumps(self.items))

    @staticmethod
    def pair_id(a, b):
        return f"{song_key(a['artist'], a['title'])}>{song_key(b['artist'], b['title'])}"

    def add(self, a, b, ref="", note=""):
        pid = self.pair_id(a, b)
        it = next((x for x in self.items if x["id"] == pid), None)
        if it:
            if ref and not it.get("ref"):
                it["ref"] = ref
            if it["status"] == "nailed":
                it["status"] = "todo"
        else:
            it = {"id": pid, "a": {"artist": a["artist"], "title": a["title"]},
                  "b": {"artist": b["artist"], "title": b["title"]}, "status": "todo", "reps": 0,
                  "added": time.time(), "last": None, "ref": ref, "note": note}
            self.items.append(it)
        self.save()
        return it

    def update(self, pid, action, note=None):
        it = next((x for x in self.items if x["id"] == pid), None)
        if not it:
            raise KeyError(pid)
        if action == "rep":
            it["reps"] += 1
            it["last"] = time.time()
            if it["status"] == "todo":
                it["status"] = "practicing"
        elif action in ("todo", "practicing", "nailed"):
            it["status"] = action
        elif action == "remove":
            self.items = [x for x in self.items if x["id"] != pid]
        elif action == "up":
            i = self.items.index(it)
            if i > 0:
                self.items[i - 1], self.items[i] = self.items[i], self.items[i - 1]
        if note is not None and action != "remove":
            it["note"] = str(note)[:500]
        self.save()

    def crate_tracks(self, library, include_nailed=False):
        """Library files in practice order: A then B for each pair still being worked on."""
        lib = library.load()
        out, missing = [], []
        for it in self.items:
            if it["status"] == "nailed" and not include_nailed:
                continue
            for s in (it["a"], it["b"]):
                m = lib.match(s)
                if m:
                    out.append(m[0])
                else:
                    missing.append(s["title"])
        return out, sorted(set(missing))
