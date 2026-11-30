"""
Match score: one 0-100 number for how well song B follows song A.

  Key      30  same key 30, relative 27, next key over 26, energy boost 20, clash 0
  Tempo    25  within 1% 25, 3% 22, 5% 16, 8% 8, 12% 3
  Energy   15  a step of 0-1 is 15, 2 is 12, 3 is 7, 4 is 3
  Vocals   15  15 when the vocals won't overlap in the blend, 0 when they will
  Phrases  15  how long the blend can be: A's outro and B's intro both 16+ bars is 15, 8+ is 12, 4+ is 7
  History  up to +15 on top: DJs you follow played it (+8, +3 per extra DJ), you played it (+5), starred (+3)

Anything not measured yet gets partial credit, so a song isn't punished for missing data.
Excellent 90+, Good 70-89, OK 50-69, Rough under 50.
"""

import vocals as vox
from insights import key_step, tempo_change

KEY_PTS = {"same": 30, "relative": 27, "adjacent": 26, "boost": 20, "clash": 0}
KEY_TEXT = {"same": "same key", "relative": "relative key", "adjacent": "next key over", "boost": "energy boost key",
            "clash": "keys clash"}


def label(score):
    return "Excellent" if score >= 90 else "Good" if score >= 70 else "OK" if score >= 50 else "Rough"


def _tempo_pts(tc):
    if tc is None:
        return 12
    a = abs(tc)
    return 25 if a <= 1 else 22 if a <= 3 else 16 if a <= 5 else 8 if a <= 8 else 3 if a <= 12 else 0


def _energy_pts(ej):
    if ej is None:
        return 10
    return {0: 15, 1: 15, 2: 12, 3: 7, 4: 3}.get(abs(ej), 0)


def _phrase_pts(out_bars, in_bars):
    if out_bars is None or in_bars is None:
        return 9
    m = min(out_bars, in_bars)
    return 15 if m >= 15.5 else 12 if m >= 7.5 else 7 if m >= 3.5 else 3


class Matcher:
    def __init__(self, energy=None, vocal_lines=None, lengths=None, phrases=None, outs=None):
        self.energy = energy or {}          # key -> 1..10
        self.vl = vocal_lines or {}         # key -> vocal line (0.5 s steps)
        self.len = lengths or {}            # key -> seconds
        self.ph = phrases or {}             # key -> phrases.analyze() result
        self.outs = outs or {}              # builder.evidence(): ka -> kb -> {djs, mine, fav, ...}

    def mix_edges(self, k):
        """(intro bars, outro bars) where a song can be blended, from its phrases."""
        ph = self.ph.get(k)
        if not ph or not ph.get("phrases"):
            return None, None
        bar = 4 * 60.0 / ph["grid"][1]
        P = ph["phrases"]
        intro = (P[0][1] - P[0][0]) / bar if P[0][2] == "Intro" else 0.0
        outro = (P[-1][1] - P[-1][0]) / bar if P[-1][2] == "Outro" else 0.0
        return intro, outro

    def vocal_clash(self, ka, kb):
        """True/False whether vocals overlap in a phrase-length blend, None if unknown."""
        la, lb = self.vl.get(ka), self.vl.get(kb)
        if not la or not lb:
            return None
        len_a = self.len.get(ka) or len(la) * vox.STEP_S
        ia, oa = self.mix_edges(ka)
        ib, ob = self.mix_edges(kb)
        bar_a = 4 * 60.0 / self.ph[ka]["grid"][1] if ka in self.ph else 2.0
        bar_b = 4 * 60.0 / self.ph[kb]["grid"][1] if kb in self.ph else 2.0
        # blend length: as long as both songs allow, at least 4 bars, at most 16
        a_room = (oa if oa else 8) * bar_a
        b_room = (ib if ib else 8) * bar_b
        ov = max(4 * max(bar_a, bar_b), min(a_room, b_room, 16 * max(bar_a, bar_b)))
        va = vox.vocal_at(la, len_a - ov, len_a)
        vb = vox.vocal_at(lb, 0, ov)
        if va is None or vb is None:
            return None
        return va >= 0.4 and vb >= 0.4

    def score(self, a, b, history=True):
        ka, kb = a["k"], b["k"]
        parts = []
        step = key_step(a.get("key"), b.get("key"))
        kp = KEY_PTS.get(step, 15)
        parts.append(["Key", kp, 30, KEY_TEXT.get(step, "key unknown")])
        tc = tempo_change(a.get("bpm"), b.get("bpm"))
        parts.append(["Tempo", _tempo_pts(tc), 25, f"{'+' if tc and tc > 0 else ''}{tc}% tempo" if tc is not None else "tempo unknown"])
        ea, eb = self.energy.get(ka), self.energy.get(kb)
        ej = eb - ea if ea is not None and eb is not None else None
        parts.append(["Energy", _energy_pts(ej), 15, (f"energy {ea} to {eb}" if ej is not None else "energy not measured yet")])
        vc = self.vocal_clash(ka, kb)
        parts.append(["Vocals", 10 if vc is None else (0 if vc else 15), 15,
                      "vocals not measured yet" if vc is None else ("vocals overlap in the blend" if vc else "no vocal overlap")])
        _, oa = self.mix_edges(ka)
        ib, _ = self.mix_edges(kb)
        pp = _phrase_pts(oa, ib)
        ptxt = "phrases not measured yet" if oa is None or ib is None else \
            f"{round(oa)}-bar outro into {round(ib)}-bar intro" if (oa and ib) else \
            ("no outro to blend from" if not oa else "no intro to blend into")
        parts.append(["Phrases", pp, 15, ptxt])
        base = sum(p[1] for p in parts)
        bonus, htxt = 0, []
        ev = self.outs.get(ka, {}).get(kb) if history else None
        if ev:
            n = len(ev.get("djs") or ())
            if n:
                bonus += 8 + 3 * (n - 1)
                htxt.append(f"{n} DJ{'s' if n > 1 else ''} played it")
            if ev.get("mine"):
                bonus += 5
                htxt.append("you've played it")
            if ev.get("fav"):
                bonus += 3
                htxt.append("starred")
        bonus = min(15, bonus)
        if bonus:
            parts.append(["History", bonus, 15, ", ".join(htxt)])
        sc = int(round(min(100, base + bonus)))
        return {"score": sc, "label": label(sc), "parts": parts, "step": step, "tempo": tc, "energy_jump": ej,
                "vocals": vc}
