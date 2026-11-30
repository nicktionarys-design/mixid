"""
Set builder: drafts a set from songs you own, following a tempo and energy plan.

Each next song is picked for a smooth, proven change: transitions DJs (and you) actually played
count most, then Camelot key fit and tempo, then how close it sits to where the set should be
(tempo and energy at that point). Your habits that clash are avoided. A small beam search keeps
the set from painting itself into a corner.
"""

import math

from finder import STEP_SCORE, _tempo_score
from insights import HARMONIC, key_step, tempo_change
from library import song_key

SHAPES = {
    "warmup": "Warm up to a peak",
    "peak": "Peak time all the way",
    "arc": "Build, peak, cool down",
    "wave": "Waves (up and down)",
}


def curve(shape, x):
    """0..1 intensity at position x (0..1) through the set."""
    if shape == "peak":
        return min(1.0, 0.75 + 0.5 * x)
    if shape == "arc":
        return math.sin(math.pi * min(1.0, x / 0.65) / 2) if x <= 0.65 else 1 - 0.6 * (x - 0.65) / 0.35
    if shape == "wave":
        return 0.5 + 0.5 * (x * 0.6 + 0.4 * (0.5 - 0.5 * math.cos(2 * math.pi * x * 2.5)))
    return min(1.0, x / 0.8) ** 0.8                   # warmup


def norm_genre(g):
    return " ".join((g or "").split()).lower()


def evidence(log):
    outs = {}
    for e in log:
        ka, kb = song_key(e["a"]["artist"], e["a"]["title"]), song_key(e["b"]["artist"], e["b"]["title"])
        if ka == kb:
            continue
        d = outs.setdefault(ka, {}).setdefault(kb, {"djs": set(), "mine": 0, "fav": False, "tags": set(), "ref": e["id"]})
        if e["kind"] == "mine":
            d["mine"] += 1
        else:
            d["djs"].add(e["dj"])
        d["fav"] = d["fav"] or e["fav"]
        d["tags"].update(e["tags"])
    return outs


def base_title(s):
    """The song without its version tags, so 'Donk (Clean)' and 'Donk (Quick Hit Clean)' count as one song."""
    import re
    t = re.sub(r"\s*[\(\[].*?[\)\]]", "", s["title"]).strip().lower()
    t = re.sub(r"\s+-\s+.*$", "", t)
    a = re.split(r",| ft\.? | feat\.? | & | x | vs\.? ", s["artist"].lower())[0].strip()
    return a + "|" + re.sub(r"[^a-z0-9]+", "", t)


def _fold(b):
    if not b:
        return None
    while b < 85:
        b *= 2
    while b > 175:
        b /= 2
    return b


class Builder:
    def __init__(self, songs, outs, energy, recent, cues=None):
        self.songs = songs                  # key -> catalog song
        self.outs = outs
        self.energy = energy                # key -> 1..10
        self.recent = recent                # keys played in your recent sets
        self.cues = cues or {}
        self.vedges = {}                    # key -> (vocal-free start s, vocal-free end s)

    def pair(self, a, c, target_bpm=None, target_e=None, fresh=True):
        """Score playing c right after a (plus how well c fits where the set is)."""
        step = key_step(a["key"], c["key"])
        tc = tempo_change(a["bpm"], c["bpm"])
        ev = self.outs.get(a["k"], {}).get(c["k"])
        sc = STEP_SCORE.get(step, -0.5 if a["key"] and c["key"] else 0) + _tempo_score(tc)
        if tc is not None and abs(tc) > 12:
            sc -= 4                                    # a jump that big is hard to mix, whatever the plan says
        why = []
        if ev:
            others = sorted(ev["djs"])
            if others:
                sc += 4 + 2 * len(others)
                why.append(("dj", f"{', '.join(others[:2])}{' +' + str(len(others) - 2) if len(others) > 2 else ''} played it"))
            if ev["mine"] and step != "clash":
                sc += 1.5
                why.append(("mine", "you've played it"))
            if ev["fav"]:
                sc += 2
                why.append(("fav", "starred"))
        ea_, ec_ = self.vedges.get(a["k"]), self.vedges.get(c["k"])
        if ea_ and ec_ and ea_[1] is not None and ec_[0] is not None and ea_[1] < 8 and ec_[0] < 8:
            sc -= 2.5
            why.append(("vocal", "vocals may overlap"))
        if target_bpm and c["bpm"]:
            off = abs(tempo_change(target_bpm, c["bpm"]) or 0)
            sc -= off / 3
        e = self.energy.get(c["k"])
        if target_e is not None and e is not None:
            sc -= 0.6 * abs(e - target_e)
        if fresh and c["k"] in self.recent:
            sc -= 1.5
        if step in HARMONIC and not ev:
            why.append(("key", {"same": "same key", "relative": "relative key", "adjacent": "next key over",
                                "boost": "energy boost key"}[step]))
        return sc, step, tc, why

    def targets(self, n, start_bpm, peak_bpm, end_bpm, e_lo, e_hi, shape):
        out = []
        for i in range(n):
            x = i / max(1, n - 1)
            k = curve(shape, x)
            if shape == "arc" and x > 0.65 and end_bpm:
                bpm = peak_bpm + (end_bpm - peak_bpm) * (x - 0.65) / 0.35
            else:
                bpm = start_bpm + (peak_bpm - start_bpm) * k
            out.append((bpm, e_lo + (e_hi - e_lo) * k))
        return out

    def build(self, n, start_bpm, peak_bpm, end_bpm=None, e_lo=3, e_hi=9, shape="warmup", genres=None,
              start_key=None, fresh=True, exclude=(), beam=6, branch=10):
        genres = {norm_genre(g) for g in (genres or []) if g}
        pool = [s for k, s in self.songs.items() if k not in exclude
                and (not genres or norm_genre(s.get("genre")) in genres)]
        pool = [s for s in pool if s["bpm"] or s["key"]]
        if not pool:
            return []
        tg = self.targets(n, start_bpm, peak_bpm, end_bpm, e_lo, e_hi, shape)
        if start_key and start_key in self.songs:
            first = [self.songs[start_key]]
        else:
            def start_score(s):
                sc = -abs(tempo_change(tg[0][0], s["bpm"]) or 10) / 2 if s["bpm"] else -6
                e = self.energy.get(s["k"])
                if e is not None:
                    sc -= 0.6 * abs(e - tg[0][1])
                sc += 0.5 * min(4, len(self.outs.get(s["k"], {})))      # songs with known ways out
                if fresh and s["k"] in self.recent:
                    sc -= 1.5
                return sc
            first = sorted(pool, key=start_score, reverse=True)[:beam]
        beams = [(0.0, [s]) for s in first]
        for i in range(1, n):
            bpm_t, e_t = tg[i]
            nxt = []
            for total, path in beams:
                used = {p["k"] for p in path}
                used_base = {base_title(p) for p in path}
                a = path[-1]
                cands = []
                for c in pool:
                    if c["k"] in used or base_title(c) in used_base:
                        continue
                    sc, *_ = self.pair(a, c, bpm_t, e_t, fresh)
                    cands.append((sc, c))
                cands.sort(key=lambda x: -x[0])
                for sc, c in cands[:branch]:
                    nxt.append((total + sc, path + [c]))
            if not nxt:
                break
            nxt.sort(key=lambda x: -x[0])
            seen, beams = set(), []
            for total, path in nxt:
                sig = (path[-1]["k"], path[-2]["k"] if len(path) > 1 else "")
                if sig in seen:
                    continue
                seen.add(sig)
                beams.append((total, path))
                if len(beams) >= beam:
                    break
        best = max(beams, key=lambda b: b[0])[1]
        return self.describe(best, tg, fresh)

    def describe(self, path, tg, fresh=True):
        out = []
        for i, s in enumerate(path):
            row = {"k": s["k"], "title": s["title"], "artist": s["artist"], "bpm": s["bpm"], "key": s["key"],
                   "genre": s.get("genre", ""), "energy": self.energy.get(s["k"]), "fresh": s["k"] not in self.recent,
                   "target_bpm": round(tg[i][0]) if i < len(tg) else None,
                   "target_energy": round(tg[i][1], 1) if i < len(tg) else None,
                   "cues": self.cues.get(s["k"], [])[:4]}
            if i:
                sc, step, tc, why = self.pair(path[i - 1], s, fresh=fresh)
                ev = self.outs.get(path[i - 1]["k"], {}).get(s["k"])
                row.update(step=step, tempo=tc, why=why, ref=ev["ref"] if ev else None, proven=bool(ev and ev["djs"]))
            out.append(row)
        return out

    def alternatives(self, path_keys, i, tg=None, fresh=True, n=8):
        """Other songs for slot i that fit between its neighbours."""
        path = [self.songs[k] for k in path_keys if k in self.songs]
        prev = path[i - 1] if i > 0 else None
        nxt = path[i + 1] if i + 1 < len(path) else None
        used = {p["k"] for p in path}               # including the song being replaced
        used_base = {base_title(p) for j, p in enumerate(path) if j != i}
        bpm_t, e_t = tg[i] if tg and i < len(tg) else (None, None)
        res = []
        for c in self.songs.values():
            if c["k"] in used or base_title(c) in used_base or not (c["bpm"] or c["key"]):
                continue
            sc = 0.0
            why = []
            if prev:
                s1, *_r, w1 = self.pair(prev, c, bpm_t, e_t, fresh)
                sc += s1
                why += w1
            if nxt:
                s2, *_r, _w = self.pair(c, nxt, None, None, fresh)
                sc += s2
            res.append((sc, c, why))
        res.sort(key=lambda x: -x[0])
        return [{"k": c["k"], "title": c["title"], "artist": c["artist"], "bpm": c["bpm"], "key": c["key"],
                 "energy": self.energy.get(c["k"]), "why": why,
                 "step_in": key_step(prev["key"], c["key"]) if prev else None,
                 "step_out": key_step(c["key"], nxt["key"]) if nxt else None} for sc, c, why in res[:n]]
