"""
What's rising: songs showing up more in the DJs' recent mixes than before, and brand-new ones.
Uses each mix's upload date (scan date if unknown). Your own sets are left out.
"""

import time

from library import song_key


def rising(jobs, owned_fn, days=45, now=None):
    now = now or time.time()
    cut = now - days * 86400
    songs, mixes_recent, djs_recent = {}, set(), set()
    for j in jobs:
        if getattr(j, "mine", False):
            continue
        tr = j.tracks()
        if not tr:
            continue
        when = j.uploaded or j.created
        dj = j.uploader or "Unknown DJ"
        if when >= cut:
            mixes_recent.add(j.id)
            djs_recent.add(dj)
        seen = set()
        for t in tr:
            k = song_key(t["artist"], t["title"])
            if k in seen:
                continue
            seen.add(k)
            s = songs.setdefault(k, {"title": t["title"], "artist": t["artist"], "plays": []})
            s["plays"].append({"when": when, "dj": dj, "id": j.id, "mix": j.display_title(), "at": t["start"],
                               "source": j.source})
    out = []
    for k, s in songs.items():
        recent = [p for p in s["plays"] if p["when"] >= cut]
        older = [p for p in s["plays"] if p["when"] < cut]
        r_djs = sorted({p["dj"] for p in recent})
        if len(recent) < 2 and len(r_djs) < 2:
            continue
        first = min(p["when"] for p in s["plays"])
        is_new = not older
        if not is_new and len(recent) <= len(older):
            continue                                  # steady or fading, not rising
        score = 2 * len(r_djs) + len(recent) - 0.5 * len(older) + (2 if is_new else 0)
        out.append({"key": k, "title": s["title"], "artist": s["artist"], "new": is_new,
                    "recent_mixes": len(recent), "older_mixes": len(older), "djs": r_djs,
                    "first_seen": first, "score": score, "owned": bool(owned_fn(s["artist"], s["title"])),
                    "plays": sorted(recent, key=lambda p: -p["when"])[:5]})
    out.sort(key=lambda x: (-x["score"], -x["first_seen"]))
    return {"songs": out, "days": days, "mixes": len(mixes_recent), "djs": len(djs_recent)}
