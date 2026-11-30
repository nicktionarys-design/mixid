"""
Transition log: every song-to-song change, from DJs' mixes you scanned and from your own sets.

Each entry carries what MixID can work out on its own (songs, DJ or set, time, BPM and key change,
blend length for your own sets) plus what you add: technique tags, a note, a star.
"""

import json
import statistics
import time
from pathlib import Path

from insights import HARMONIC, key_step, tempo_change, fmt_ts
from library import song_key
import safeio

PRESET_TAGS = ["Blend", "Quick cut", "Echo out", "Wordplay", "Acapella over", "Drop swap", "Bass swap",
               "Filter sweep", "Loop roll", "Spinback", "Scratch in", "Double drop", "Tempo ride", "Mashup",
               "Backspin", "Teaser"]


class TagStore:
    def __init__(self, path: Path):
        self.path = path
        self.data = {"entries": {}, "custom": []}
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text()))
            except ValueError:
                pass

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.path, json.dumps(self.data))

    def get(self, tid):
        return self.data["entries"].get(tid, {})

    def set(self, tid, tags=None, note=None, fav=None):
        e = self.data["entries"].setdefault(tid, {"tags": [], "note": "", "fav": False})
        if tags is not None:
            clean = []
            for t in tags:
                t = " ".join(str(t).split())[:40]
                if t and t.lower() not in (c.lower() for c in clean):
                    clean.append(t)
            e["tags"] = clean
            for t in clean:
                if t.lower() not in (p.lower() for p in PRESET_TAGS + self.data["custom"]):
                    self.data["custom"].append(t)
        if note is not None:
            e["note"] = str(note)[:500]
        if fav is not None:
            e["fav"] = bool(fav)
        e["updated"] = time.time()
        if not e["tags"] and not e["note"] and not e["fav"]:
            self.data["entries"].pop(tid, None)
        self.save()
        return e

    def all_tags(self):
        return PRESET_TAGS + [c for c in self.data["custom"] if c.lower() not in (p.lower() for p in PRESET_TAGS)]


def _song(info, artist, title, bpm_raw="", key_raw=""):
    from insights import bpm_value, camelot
    si = info.get(artist, title) if info else None
    bpm = (si and si["bpm"]) or bpm_value(bpm_raw)
    key = (si and si["key"]) or camelot(key_raw)
    return {"title": title, "artist": artist, "bpm": bpm, "key": key, "owned": si is not None}


def _suggest(e):
    s = []
    an = e.get("analysis")
    if an and an.get("bass_swap_at") is not None:
        s.append("Bass swap")
    if e.get("blend") is not None:
        if e["blend"] <= 4:
            s.append("Quick cut")
        elif e["blend"] >= 16:
            s.append("Blend")
    return s


def _finish(e, store):
    e["step"] = key_step(e["a"]["key"], e["b"]["key"])
    e["tempo"] = tempo_change(e["a"]["bpm"], e["b"]["bpm"])
    e["harmonic"] = e["step"] in HARMONIC if e["step"] else None
    e["jump"] = e["tempo"] is not None and abs(e["tempo"]) > 8
    saved = store.get(e["id"])
    e["tags"], e["note"], e["fav"] = saved.get("tags", []), saved.get("note", ""), saved.get("fav", False)
    e["suggest"] = [t for t in _suggest(e) if t not in e["tags"]]
    return e


FLAG_TEXT = {"vocals": "Vocals overlapped", "dead_air": "Dead air", "beats": "Beats not lined up", "dip": "Volume dip", "level": "Volume jump",
             "clash": "Key clash", "tempo": "Tempo jump"}


def compact(r):
    """What the log needs from a transition analysis (no curves)."""
    if not r or not r.get("ok"):
        return None
    cue = r.get("cue") or {}
    return {"score": r["score"], "flags": r["flags"], "overlap": r.get("overlap"), "fades": r.get("fades"),
            "b_from": cue.get("b_from"), "b_from_label": cue.get("b_from_label"), "b_len": cue.get("b_len"),
            "a_left": cue.get("a_left"), "a_left_label": cue.get("a_left_label"),
            "b_tempo": cue.get("b_tempo"), "a_tempo": cue.get("a_tempo"),
            "beat": {k: r["beat"][k] for k in ("offset_ms", "drift_ms")} if r.get("beat") else None,
            "bass_swap_at": r.get("bass_swap_at"), "dip_db": r.get("dip_db"), "dead_air_s": r.get("dead_air_s"),
            "has_curves": bool(r.get("curves"))}


def from_mix(job, info, store, video_id, analysis=None):
    tr = job.tracks()
    mine = bool(getattr(job, "mine", False))
    vid = video_id(job.source) if job.source.startswith("http") else None
    local = bool(job.audio and Path(job.audio).exists())
    out = []
    for i, (a, b) in enumerate(zip(tr, tr[1:])):
        ka, kb = song_key(a["artist"], a["title"]), song_key(b["artist"], b["title"])
        if ka == kb:
            continue
        at = float(b["start"])
        # A's last identified moment to B's first: how long the change took to become clear
        gap = round(at - float(a.get("last", a["start"])))
        an = compact(((analysis or {}).get("results") or {}).get(f"{ka}>{kb}:{int(at)}"))
        e = {"id": f"mix:{job.id}:{ka}>{kb}:{int(at)}", "kind": "mine" if mine else "dj", "analysis": an,
             "akey": f"{ka}>{kb}:{int(at)}",
             "origin": "recording" if mine else "mix",
             "set_id": job.id, "set_title": job.display_title(), "dj": "Me" if mine else (job.uploader or "Unknown DJ"),
             "when": job.created, "at": at, "at_label": fmt_ts(at), "order": i,
             "a": _song(info, a["artist"], a["title"]), "b": _song(info, b["artist"], b["title"]),
             "blend": (round(an["overlap"]) if an and an.get("overlap") is not None and an["overlap"] >= 0 else None),
             "gap": gap if gap >= 0 else None}
        # play from a little before B was first heard so the whole change is in the clip
        start = max(0, int(at - 25))
        if local:
            e["preview"] = {"kind": "local", "url": f"/api/preview/mix/{job.id}?t={start}", "start": start}
        elif vid:
            e["preview"] = {"kind": "youtube", "video": vid, "start": start}
        else:
            e["preview"] = None
        out.append(_finish(e, store))
    return out


def from_set(s, info, store):
    tr = s["tracks"]
    out = []
    for i, (a, b) in enumerate(zip(tr, tr[1:])):
        if song_key(a["artist"], a["title"]) == song_key(b["artist"], b["title"]):
            continue                                  # same song reloaded or another version of it
        # Serato logs when a song was loaded and unloaded, not when it was mixed in or out,
        # so history can't tell how long a blend was (a recording of the set can)
        blend = None
        at = (b["start"] - tr[0]["start"]) if (b.get("start") and tr[0].get("start")) else None
        e = {"id": f"set:{s['id']}:{i}", "kind": "mine", "origin": "serato", "set_id": s["id"], "set_title": s["name"],
             "dj": "Me", "when": s["started"], "at": at, "at_label": f"#{i + 2}",
             "order": i, "a": _song(info, a["artist"], a["title"], a.get("bpm"), a.get("key")),
             "b": _song(info, b["artist"], b["title"], b.get("bpm"), b.get("key")), "blend": blend, "gap": None,
             "analysis": None,
             "preview": {"kind": "rebuilt", "url": f"/api/preview/set/{s['id']}/{i}"}}
        e["preview"]["playable"] = e["a"]["owned"] and e["b"]["owned"]
        out.append(_finish(e, store))
    return out


def build(jobs, sets, info, store, video_id, analyses=None):
    log = []
    for j in jobs:
        if j.tracks():
            log += from_mix(j, info, store, video_id, (analyses or {}).get(j.id))
    for s in sets.values():
        log += from_set(s, info, store)
    log.sort(key=lambda e: (-(e["when"] or 0), e["set_id"], e["order"]))
    return log


def filter_log(log, source="", dj="", tag="", q="", untagged=False, fav=False, harmonic=False, set_id=""):
    q = q.lower().strip()
    out = []
    for e in log:
        if source == "mine" and e["kind"] != "mine":
            continue
        if source == "dj" and e["kind"] != "dj":
            continue
        if dj and e["dj"] != dj:
            continue
        if set_id and e["set_id"] != set_id:
            continue
        if tag and tag.lower() not in (t.lower() for t in e["tags"]):
            continue
        if untagged and e["tags"]:
            continue
        if fav and not e["fav"]:
            continue
        if harmonic and not e["harmonic"]:
            continue
        if q and q not in " ".join([e["a"]["title"], e["a"]["artist"], e["b"]["title"], e["b"]["artist"],
                                    e["set_title"], e["note"], " ".join(e["tags"])]).lower():
            continue
        out.append(e)
    return out


def stats(log):
    """Tag counts overall and per DJ, so you can see who does what and how you compare."""
    by_dj, overall = {}, {}
    for e in log:
        d = by_dj.setdefault(e["dj"], {"total": 0, "tagged": 0, "tags": {}, "harmonic": 0, "keyed": 0, "blends": []})
        d["total"] += 1
        if e["tags"]:
            d["tagged"] += 1
        for t in e["tags"]:
            d["tags"][t] = d["tags"].get(t, 0) + 1
            overall[t] = overall.get(t, 0) + 1
        if e["harmonic"] is not None:
            d["keyed"] += 1
            d["harmonic"] += e["harmonic"]
        if e["blend"] is not None:
            d["blends"].append(e["blend"])
    djs = []
    for name, d in by_dj.items():
        djs.append({"name": name, "total": d["total"], "tagged": d["tagged"],
                    "top_tags": sorted(d["tags"].items(), key=lambda kv: -kv[1])[:5],
                    "harmonic_pct": round(100 * d["harmonic"] / d["keyed"]) if d["keyed"] else None,
                    "blend_median": round(statistics.median(d["blends"])) if d["blends"] else None})
    djs.sort(key=lambda d: (d["name"] != "Me", -d["tagged"], -d["total"]))
    return {"tags": sorted(overall.items(), key=lambda kv: -kv[1]), "djs": djs,
            "total": len(log), "tagged": sum(1 for e in log if e["tags"]),
            "mine": sum(1 for e in log if e["kind"] == "mine")}


def to_csv(log):
    import csv
    import io
    from datetime import datetime
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Date", "DJ", "Set", "Time", "From artist", "From title", "To artist", "To title", "BPM from", "BPM to",
                "Tempo change %", "Key from", "Key to", "Key move", "Blend seconds", "Tags", "Note", "Starred"])
    for e in log:
        w.writerow([datetime.fromtimestamp(e["when"]).strftime("%Y-%m-%d") if e["when"] else "", e["dj"], e["set_title"],
                    e["at_label"], e["a"]["artist"], e["a"]["title"], e["b"]["artist"], e["b"]["title"],
                    e["a"]["bpm"] or "", e["b"]["bpm"] or "", e["tempo"] if e["tempo"] is not None else "",
                    e["a"]["key"] or "", e["b"]["key"] or "", e["step"] or "", e["blend"] if e["blend"] is not None else "",
                    ", ".join(e["tags"]), e["note"], "yes" if e["fav"] else ""])
    return buf.getvalue()
