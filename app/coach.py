"""
Coach: every song in your Serato library, with the transition help MixID can give for it.

For each song it pulls together everything learned so far:
- what DJs (and you) actually played after it and before it, best options you own first
- where DJs bring it in (cue points from measured mixes)
- how often you play it, and your habits with it that clash in key or jump in tempo,
  with a better option to try instead
- for songs nobody has played around yet, the best key and tempo fits in your library
"""

from insights import HARMONIC, key_step, tempo_change
from library import song_key
from finder import STEP_SCORE, _tempo_score

ISSUE_TEMPO = 8


def _fit_score(a, b):
    step = key_step(a["key"], b["key"])
    tc = tempo_change(a["bpm"], b["bpm"])
    return STEP_SCORE.get(step, 0.0) + _tempo_score(tc), step, tc


def _brief(s):
    return {"k": s["k"], "title": s["title"], "artist": s["artist"], "key": s["key"], "bpm": s["bpm"]}


def build(catalog, log, my_sets, mine_jobs, cues, practice_ids, pair_id):
    cat = catalog.load().songs
    outs, ins = {}, {}
    for e in log:
        ka, kb = song_key(e["a"]["artist"], e["a"]["title"]), song_key(e["b"]["artist"], e["b"]["title"])
        for book, frm, to, other in ((outs, ka, kb, e["b"]), (ins, kb, ka, e["a"])):
            d = book.setdefault(frm, {}).setdefault(to, {"song": other, "djs": set(), "mine": 0, "tags": set(),
                                                          "fav": False, "ids": []})
            if e["kind"] == "mine":
                d["mine"] += 1
            else:
                d["djs"].add(e["dj"])
            d["tags"].update(e["tags"])
            d["fav"] = d["fav"] or e["fav"]
            d["ids"].append(e["id"])

    plays = {}
    for s in my_sets:
        for t in s["tracks"]:
            k = song_key(t["artist"], t["title"])
            plays[k] = plays.get(k, 0) + 1
    for j in mine_jobs:
        for t in j.tracks():
            k = song_key(t["artist"], t["title"])
            plays[k] = plays.get(k, 0) + 1

    def ranked(book, k0, nxt):
        me = cat[k0]
        res = []
        for k, d in book.get(k0, {}).items():
            if k == k0:
                continue
            s = cat.get(k)
            a, b = (me, s) if nxt else (s, me)
            if s:
                sc, step, tc = _fit_score(a, b)
            else:
                sc, step, tc = 0, None, None
            weight = 6 + 2.5 * len(d["djs"]) + 3 * d["mine"] + (4 if d["fav"] else 0) + len(d["tags"]) + sc
            res.append({"k": k, "title": (s or d["song"])["title"], "artist": (s or d["song"])["artist"],
                        "owned": s is not None, "djs": sorted(d["djs"]), "mine": d["mine"], "tags": sorted(d["tags"]),
                        "fav": d["fav"], "step": step, "tempo": tc, "weight": round(weight, 1), "ref": d["ids"][-1],
                        "practice": pair_id(a or d["song"], b or d["song"]) in practice_ids})
        res.sort(key=lambda r: (not r["owned"], -r["weight"]))
        return res

    def best_fits(k0, exclude, n=2):
        me = cat[k0]
        if not me["key"] and not me["bpm"]:
            return []
        scored = []
        for k, s in cat.items():
            if k == k0 or k in exclude:
                continue
            sc, step, tc = _fit_score(me, s)
            if sc >= 3.5:
                scored.append((sc, s, step, tc))
        scored.sort(key=lambda x: (-x[0], x[1]["title"].lower()))
        return [{**_brief(s), "step": step, "tempo": tc} for sc, s, step, tc in scored[:n]]

    rows, habits = [], []
    for k, me in cat.items():
        o, i = ranked(outs, k, True), ranked(ins, k, False)
        own_o = [x for x in o if x["owned"]]
        cue = cues.get(k, [])
        issues = []
        # your own repeat moves out of this song that clash or jump, with something better to try
        for x in o:
            if x["mine"] >= 1 and x["owned"] and (x["step"] == "clash" or (x["tempo"] is not None and abs(x["tempo"]) > ISSUE_TEMPO)):
                why = []
                if x["step"] == "clash":
                    why.append(f"key clash {me['key']} to {cat[x['k']]['key']}")
                if x["tempo"] is not None and abs(x["tempo"]) > ISSUE_TEMPO:
                    why.append(f"{'+' if x['tempo'] > 0 else ''}{x['tempo']}% tempo jump")
                alt = next((y for y in own_o if y["k"] != x["k"] and y["step"] in HARMONIC
                            and (y["tempo"] is None or abs(y["tempo"]) <= 6)), None)
                alt_kind = "proven"
                if not alt:
                    f = best_fits(k, {x["k"]}, 1)
                    alt, alt_kind = (f[0], "fit") if f else (None, "")
                issues.append({"to": {"k": x["k"], "title": x["title"], "artist": x["artist"]}, "times": x["mine"],
                               "why": why, "alt": alt and {k2: alt.get(k2) for k2 in ("k", "title", "artist", "step", "tempo", "djs")},
                               "alt_kind": alt_kind, "ref": x["ref"]})
        issues.sort(key=lambda z: -z["times"])
        for z in issues:
            if z["times"] >= 2:                    # a habit is something you've done more than once
                habits.append({"from": _brief(me), **z})
        fits = best_fits(k, {x["k"] for x in o}) if not own_o else []
        status = ("habit" if any(z["times"] >= 2 for z in issues) else "proven" if own_o or [x for x in i if x["owned"]] else
                  "fits" if fits else "none")
        rows.append({**_brief(me), "plays": plays.get(k, 0), "outs": o[:4], "ins": i[:3], "fits": fits,
                     "cues": cue[:6], "issues": issues[:2], "status": status,
                     "dj_outs": sum(1 for x in o if x["djs"]), "n_outs": len(o), "n_ins": len(i)})
    habits.sort(key=lambda h: -h["times"])
    summary = {
        "songs": len(rows),
        "with_dj_ideas": sum(1 for r in rows if any(x["djs"] for x in r["outs"] + r["ins"])),
        "with_cues": sum(1 for r in rows if r["cues"]),
        "habits": len(habits),
        "rough_moves": sum(len(r["issues"]) for r in rows),
        "played": sum(1 for r in rows if r["plays"]),
        "never_played": sum(1 for r in rows if not r["plays"]),
        "no_ideas": sum(1 for r in rows if r["status"] == "none"),
    }
    return {"rows": rows, "habits": habits[:25], "summary": summary}
