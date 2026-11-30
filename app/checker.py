"""
Crate checker: look at a crate in the order you'd play it, flag the rough changes, and suggest a
better order for the same songs.

A change is flagged for a key clash, a big tempo jump, a big energy jump, or vocals likely to
overlap (the outgoing song still singing at its end while the incoming one sings from the start).
The reorder keeps every song and searches for the order with the smoothest changes overall,
preferring transitions DJs and you have actually played.
"""

import itertools

import vocals as vox
from insights import key_step, tempo_change


def vocal_edges(line, length):
    """(vocal-free seconds at the start, vocal-free seconds at the end) of a song, or (None, None)."""
    if not line:
        return None, None
    sec = vox.sections(line)
    if not sec:
        return length or len(line) * vox.STEP_S, length or len(line) * vox.STEP_S
    dur = length or len(line) * vox.STEP_S
    return sec[0][0], max(0.0, dur - sec[-1][1])


def vocal_risk(a_edges, b_edges, entry=0.0, b_line=None):
    """True when A sings right up to its end and B sings within 8 s of where it comes in."""
    a_out = a_edges[1]
    if a_out is None:
        return None
    if b_line is not None and entry:
        share = vox.vocal_at(b_line, entry, entry + 8)
        b_sings = share is not None and share >= 0.4
    else:
        b_in = b_edges[0]
        if b_in is None:
            return None
        b_sings = b_in < 8
    return a_out < 8 and b_sings


class Checker:
    def __init__(self, builder, vocal_lines, lengths, matcher=None):
        self.b = builder                    # builder.Builder: pair scoring, evidence, energy
        self.vl = vocal_lines               # key -> vocal line
        self.len = lengths                  # key -> seconds
        self.m = matcher                    # match.Matcher

    def edges(self, k):
        return vocal_edges(self.vl.get(k), self.len.get(k))

    def pair_info(self, a, c):
        sc, step, tc, why = self.b.pair(a, c, fresh=False)
        ea, ec = self.b.energy.get(a["k"]), self.b.energy.get(c["k"])
        ej = (ec - ea) if ea is not None and ec is not None else None
        mt = self.m.score(a, c) if self.m else None
        vr = mt["vocals"] if mt and mt["vocals"] is not None else vocal_risk(self.edges(a["k"]), self.edges(c["k"]))
        flags = []
        if step == "clash":
            flags.append("clash")
        if tc is not None and abs(tc) > 8:
            flags.append("tempo")
        if ej is not None and abs(ej) >= 4:
            flags.append("energy")
        if vr:
            flags.append("vocals")
            sc -= 2.5
        return {"score": round(sc, 2), "match": mt, "step": step, "tempo": tc, "energy_jump": ej, "vocals": vr, "flags": flags,
                "why": why}

    def check(self, songs):
        rows = []
        for i, s in enumerate(songs):
            iv, ov = self.edges(s["k"])
            row = {"k": s["k"], "title": s["title"], "artist": s["artist"], "bpm": s["bpm"], "key": s["key"],
                   "energy": self.b.energy.get(s["k"]), "vocal_intro": iv, "vocal_outro": ov,
                   "vocals_known": s["k"] in self.vl}
            ph = self.m.ph.get(s["k"]) if self.m else None
            if ph:
                row["phrases"], row["dur"] = [p[:3] for p in ph["phrases"]], ph.get("dur")
            if i:
                row.update(self.pair_info(songs[i - 1], s))
            rows.append(row)
        tr = rows[1:]
        keyed = [r for r in tr if r.get("step")]
        summary = {"songs": len(rows), "flagged": sum(1 for r in tr if r["flags"]),
                   "harmonic": sum(1 for r in keyed if r["step"] != "clash"), "keyed": len(keyed),
                   "clashes": sum(1 for r in tr if "clash" in r["flags"]),
                   "tempo_jumps": sum(1 for r in tr if "tempo" in r["flags"]),
                   "energy_jumps": sum(1 for r in tr if "energy" in r["flags"]),
                   "vocal_risks": sum(1 for r in tr if "vocals" in r["flags"]),
                   "score": round(sum(r["score"] for r in tr), 1),
                   "match": round(sum(r["match"]["score"] for r in tr) / len(tr)) if tr and tr[0].get("match") else None}
        return {"rows": rows, "summary": summary}

    def reorder(self, songs, mode="flow", keep_first=False):
        """Best order for these songs. mode: 'flow' (smoothest) or 'build' (also favor rising tempo/energy)."""
        n = len(songs)
        if n < 3:
            return list(songs)
        S = [[0.0] * n for _ in range(n)]
        for i, j in itertools.permutations(range(n), 2):
            info = self.pair_info(songs[i], songs[j])
            v = info["match"]["score"] / 10 if info.get("match") else info["score"] - 2.0 * len(info["flags"])
            if mode == "build":
                a, b = songs[i], songs[j]
                if a["bpm"] and b["bpm"]:
                    d = tempo_change(a["bpm"], b["bpm"]) or 0
                    v += 0.25 * max(-6, min(6, d))
                ea, eb = self.b.energy.get(a["k"]), self.b.energy.get(b["k"])
                if ea is not None and eb is not None:
                    v += 0.4 * (eb - ea)
            S[i][j] = v

        def total(order):
            return sum(S[a][b] for a, b in zip(order, order[1:]))

        starts = [0] if keep_first else range(n)
        best = None
        for st in starts:                                   # greedy from each start...
            order, left = [st], set(range(n)) - {st}
            while left:
                nxt = max(left, key=lambda j: S[order[-1]][j])
                order.append(nxt)
                left.remove(nxt)
            if best is None or total(order) > total(best):
                best = order
        lo = 1 if keep_first else 0
        for _ in range(30):                                  # move single songs where they fit better
            moved = False
            for i in range(lo, n):
                x = best[i]
                p_ = best[i - 1] if i > 0 else None
                q_ = best[i + 1] if i + 1 < n else None
                gain_rm = (S[p_][q_] if p_ is not None and q_ is not None else 0) \
                    - (S[p_][x] if p_ is not None else 0) - (S[x][q_] if q_ is not None else 0)
                rest = best[:i] + best[i + 1:]
                best_j, best_d = None, 1e-9
                for j in range(lo, len(rest) + 1):
                    u = rest[j - 1] if j > 0 else None
                    v = rest[j] if j < len(rest) else None
                    d = gain_rm - (S[u][v] if u is not None and v is not None else 0) \
                        + (S[u][x] if u is not None else 0) + (S[x][v] if v is not None else 0)
                    if d > best_d and j != i:
                        best_j, best_d = j, d
                if best_j is not None:
                    rest.insert(best_j, x)
                    best, moved = rest, True
            if n <= 40:                                      # small crates: also try reversing runs
                for i in range(lo, n - 1):
                    for j in range(i + 1, n):
                        cand = best[:i] + best[i:j + 1][::-1] + best[j + 1:]
                        if total(cand) > total(best) + 1e-9:
                            best, moved = cand, True
            if not moved:
                break
        return [songs[i] for i in best]
