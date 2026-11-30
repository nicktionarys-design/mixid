"""
Transition analysis: listens to each song change in a mix and measures how it was done.

For every transition it works out, from the mix audio:
- cue points: where in the next song the DJ brought it in, and how much of the outgoing song
  was left, by matching the mix against your own copies of both songs (so both must be in
  your Serato library). Handles pitch-fader and key-lock tempo changes.
- the real overlap: when the outgoing song stops being audible and the new one starts
- loudness: dips in volume through the change, and dead air
- beat sync (beta): whether the beats got messier while both songs played, a sign they
  weren't lined up
Then it scores each transition and the whole set.
"""

import math

import numpy as np

import memory as fp

SR = fp.SR
HOP_S = fp.HOP / SR
FACTORS = [round(1 + d / 100, 2) for d in range(-10, 11)]     # 0.90 .. 1.10


# ---------- matching a stretch of the mix against a song file ----------

class SongIndex:
    def __init__(self, path, max_s=600):
        y = fp.decode(path, 0, max_s)
        self.duration = len(y) / SR
        f = fp.fingerprint(y)
        order = np.argsort(f[:, 0], kind="stable")
        self.h, self.t = f[order, 0], f[order, 1]

    def offsets(self, q):
        """(song_frame - query_frame, weight) for every hash the query shares with this song.
        Music repeats (the same kick every beat, a looped bar), so a hash that shows up many times
        says little about *where* we are: each match is weighted by 1 / how often its hash repeats."""
        if not len(q):
            return np.zeros(0, np.int64), np.zeros(0)
        lo = np.searchsorted(self.h, q[:, 0], "left")
        hi = np.searchsorted(self.h, q[:, 0], "right")
        n = hi - lo
        if not n.sum():
            return np.zeros(0, np.int64), np.zeros(0)
        _, qinv, qcnt = np.unique(q[:, 0], return_inverse=True, return_counts=True)
        qi = np.repeat(np.arange(len(q)), n)
        si = np.concatenate([np.arange(a, b) for a, b in zip(lo, hi) if b > a])
        w = 1.0 / (np.repeat(n, n) * qcnt[qinv][qi])
        return self.t[si] - q[qi, 1], w


def _variant(y, factor, keylock):
    """Undo a tempo change of `factor` (mix played that much faster) so the clip lines up with the file."""
    if factor == 1.0:
        return fp.fingerprint(y)
    if keylock:
        return fp.fingerprint(y, hop=fp.HOP * factor)
    return fp.fingerprint(fp._resample(y, factor))


def best_alignment(index, y, factors=FACTORS, prefer="best", refine=True, min_pos=None, max_pos=None):
    """Find the tempo factor and song position of a mix clip. Returns dict or None.
    pos(mix_t) = song_start + (mix_t - clip_start) / factor."""
    cands = []          # (votes, noise, factor, keylock, song_start) for each variant's strong spots
    for f in factors:
        for kl in ((False, True) if abs(f - 1.0) > 1e-9 else (False,)):
            off, w = index.offsets(_variant(y, f, kl))
            if len(off) < 10:
                continue
            bins = (off - off.min()) // 2
            c = np.bincount(bins, weights=w)
            c2 = c + np.append(c[1:], 0)
            noise = float(np.percentile(c2[c2 > 0], 99)) if (c2 > 0).any() else 1
            # rule out positions the song can't be at (e.g. it has already played longer than that)
            pos_of = (off.min() + 2 * np.arange(len(c2)) + 1) * fp.HOP / SR
            allowed = np.ones(len(c2), bool)
            if min_pos is not None:
                allowed &= pos_of >= min_pos
            if max_pos is not None:
                allowed &= pos_of <= max_pos
            c2 = np.where(allowed, c2, 0)
            if not c2.any():
                continue
            for k in np.argsort(-c2)[:4]:
                if c2[k] <= 0:
                    break
                centre = off.min() + 2 * k + 1
                m = np.abs(off - centre) <= 3                 # sub-frame estimate from the matches around the peak
                centre = float(np.average(off[m], weights=w[m])) if m.any() else centre
                cands.append((float(c2[k]), noise, f, kl, centre * fp.HOP / SR))
    if not cands:
        return None
    # best evidence for each distinct spot in the song (any tempo variant)
    spots = []
    for c in sorted(cands, key=lambda c: -c[0]):
        if all(abs(c[4] - s[4]) > 1.0 for s in spots):
            spots.append(c)
    top = spots[0]
    # songs repeat (a chorus comes back): among near-equal spots, an incoming song was most likely
    # started at the earlier one and an outgoing song left at the later one
    near = [s for s in spots if s[0] >= 0.6 * top[0]]
    pick = (min(near, key=lambda s: s[4]) if prefer == "early" else
            max(near, key=lambda s: s[4]) if prefer == "late" else top)
    best = {"votes": pick[0], "noise": pick[1], "factor": pick[2], "keylock": pick[3], "song_start": pick[4],
            "ambiguous": len(near) > 1}
    if best["votes"] < 3 or best["votes"] < 2.5 * best["noise"]:
        return None
    if refine:          # refine the tempo in finer steps around the winner, at this spot
        fine = [round(best["factor"] + d / 1000, 4) for d in (-6, -4, -2, 2, 4, 6)]
        fb = best_alignment(index, y, factors=fine + [best["factor"]], refine=False,
                            min_pos=best["song_start"] - 1, max_pos=best["song_start"] + 1)
        if fb and fb["votes"] > best["votes"] and fb["keylock"] == best["keylock"]:
            fb["ambiguous"] = best["ambiguous"]
            best = fb
    return best


def presence(index, y, t0, align, win=4.0, step=1.0):
    """Votes per window at the offset the alignment predicts (high = the song is audible there)."""
    out = []
    n = int((len(y) / SR - win) / step) + 1
    for i in range(max(0, n)):
        s = i * step
        clip = y[int(s * SR): int((s + win) * SR)]
        q = _variant(clip, align["factor"], align["keylock"])
        off, w = index.offsets(q)
        # expected song frame minus query frame at this window
        exp = align["pos"](t0 + s) / (fp.HOP / SR)
        near = np.abs(off - exp) <= 40              # allow ~1 s of drift from a slightly-off tempo estimate
        if near.any():
            c = np.bincount(((off[near] - exp + 40) // 2).astype(int), weights=w[near])
            hit = float((c + np.append(c[1:], 0)).max())
        else:
            hit = 0.0
        out.append((t0 + s + win / 2, hit))
    return out


# ---------- how loud each song is, moment to moment ----------

GAIN_NFFT = 1024
_FREQS = np.fft.rfftfreq(GAIN_NFFT, 1 / SR)
_USE = np.nonzero((_FREQS >= 40) & (_FREQS <= 5000))[0]      # spectrum bins compared
_LOW = np.nonzero(_FREQS[_USE] < 180)[0]
_HIGH = np.nonzero(_FREQS[_USE] >= 180)[0]
FRAME_S = 0.05


def _spec_at(sig, centers):
    """Magnitude spectra (len(centers), bins) of `sig` around the given sample positions."""
    win = np.hanning(GAIN_NFFT).astype(np.float32)
    half = GAIN_NFFT // 2
    centers = np.asarray(centers).astype(int)
    ok = (centers - half >= 0) & (centers + half <= len(sig))
    out = np.zeros((len(centers), len(_USE)), np.float32)
    if ok.any():
        idx = centers[ok][:, None] + np.arange(-half, half)[None, :]
        out[ok] = np.abs(np.fft.rfft(sig[idx] * win, axis=1))[:, _USE]
    return out, ok


class _Source:
    """A stretch of a song file, ready to read its spectrum at any song position as it was played
    in the mix (with the pitch shift a pitch fader causes, or not, with key lock)."""

    def __init__(self, path, align, lo, hi):
        self.f, self.keylock, self.lo = align["factor"], align["keylock"], max(0.0, lo)
        seg = fp.decode(path, self.lo, max(1.0, hi - self.lo))
        self.sig = seg if self.keylock else fp._resample(seg, 1 / self.f)
        self.scale = SR if self.keylock else self.f * SR

    def spec(self, pos):
        out, ok = _spec_at(self.sig, (np.asarray(pos) - self.lo) * self.scale)
        return out


def _predicted(path, align, times, duration):
    """The song's own spectrum at the moment it should be playing at each of these mix times
    (zeros where the song wouldn't be playing: before its start or after its end)."""
    pos = np.array([align["pos"](t) for t in times])
    valid = (pos >= 0) & (pos <= duration)
    if not valid.any():
        return np.zeros((len(times), len(_USE)), np.float32)
    src = _Source(path, align, pos[valid].min() - 1, pos[valid].max() + 1)
    spec = src.spec(pos)
    spec[~valid] = 0
    return spec


def refine_shift(path, align, y, t0, cs, dur=8.0, span=0.15, step=0.005):
    """Fingerprints place a song to within ~50 ms; spectra need better. Slide the song +/- span
    seconds around the guess and keep the shift where it explains the mix best."""
    ft = np.arange(cs, cs + dur, FRAME_S)
    mix, ok = _spec_at(y, (ft - t0) * SR)
    pos = np.array([align["pos"](t) for t in ft])
    src = _Source(path, align, pos.min() - span - 1, pos.max() + span + 1)
    M = mix[ok].ravel()
    best = (np.inf, 0.0)
    for d in np.arange(-span, span + 1e-9, step):
        X = src.spec(pos + d)[ok].ravel()[:, None]
        g = _nnls(X, M)
        r = float(np.sum((M - X @ g) ** 2))
        if r < best[0]:
            best = (r, float(d))
    rel = best[0] / max(float(np.sum(M ** 2)), 1e-9)
    return best[1], rel


def _nnls(X, M):
    g = np.zeros(X.shape[1])
    live = [j for j in range(X.shape[1]) if X[:, j].any()]
    while live:
        sol, *_ = np.linalg.lstsq(X[:, live], M, rcond=None)
        if (sol >= 0).all():
            g[live] = sol
            break
        live = [j for j, v in zip(live, sol) if v > 0]
    return g


def gain_curves(y, t0, sides, step=0.25, win=1.0):
    """For each moment, how loud A and B are in the mix (dB vs. their own full level), overall and
    in the low (bass) and high bands. Fits the mix's spectrum as a mix of each song's own spectrum
    at the right spot, so a song quietly under another still shows up.
    sides: {"a": (path, align, duration), ...}."""
    dur = len(y) / SR
    ft = np.arange(t0 + 0.6, t0 + dur - 0.6, FRAME_S)                 # frame grid
    mix, _ = _spec_at(y, (ft - t0) * SR)
    keys = list(sides)
    preds = [_predicted(p, al, ft, d) for p, al, d in sides.values()]
    per = int(win / FRAME_S)
    hop = int(step / FRAME_S)
    starts = range(0, len(ft) - per, hop)
    times = np.array([ft[i + per // 2] for i in starts])
    out = {"t": times.round(2).tolist()}
    for group, bins in (("all", slice(None)), ("low", _LOW), ("high", _HIGH)):
        G = np.zeros((len(times), len(keys)))
        E = np.zeros((len(times), len(keys)))       # share of the mix only this song explains
        for w, i in enumerate(starts):
            M = mix[i:i + per][:, bins].ravel()
            X = np.stack([p[i:i + per][:, bins].ravel() for p in preds], axis=1)
            G[w] = _nnls(X, M)
            if group == "all" and len(keys) == 2:
                full = np.sum((M - X @ G[w]) ** 2)
                for j in range(2):
                    o = 1 - j
                    alone = np.sum((M - X[:, [o]] @ _nnls(X[:, [o]], M)) ** 2)
                    E[w, j] = (alone - full) / alone if alone > 0 else 0
        if group == "all" and len(keys) == 2:
            for j, k in enumerate(keys):
                out[f"{k}_expl"] = E[:, j].round(3).tolist()
        for j, k in enumerate(keys):
            col = G[:, j]
            ref = np.percentile(col[col > 0], 90) if (col > 0).any() else 1
            db = 20 * np.log10(np.maximum(col, 1e-6) / max(ref, 1e-9))
            out[f"{k}_{group}"] = np.clip(db, -40, 6).round(1).tolist()
    return out


def _sustained(mask, n):
    """Indices where mask holds for n samples in a row (start of each run)."""
    run, hits = 0, []
    for i, m in enumerate(mask):
        run = run + 1 if m else 0
        if run == n:
            hits.append(i - n + 1)
    return hits


def read_curves(c, audible=-18.0):
    """Turn gain curves into when each song came in / left, fade lengths and a bass swap guess."""
    t = np.array(c["t"])
    r = {}
    two = "a_expl" in c

    def heard(k):
        g = np.array(c[f"{k}_all"]) > audible
        if two:                              # and the song actually explains part of the sound
            g &= np.array(c[f"{k}_expl"]) > 0.04
        return g

    if "b_all" in c:
        b = np.array(c["b_all"])
        st = _sustained(heard("b"), 6)
        if st:
            i = st[0]
            r["b_in"] = float(t[i])
            full = np.nonzero(b[i:] > -4)[0]
            r["b_fade"] = round(float(t[i + full[0]] - t[i]), 1) if len(full) else None
    if "a_all" in c:
        a = np.array(c["a_all"])
        h = heard("a")
        # last stretch of A that's connected to its start of the window (later blips are noise)
        st = _sustained(~h, 6)
        first_gone = next((i for i in st if h[:i].any()), None)
        end_i = (first_gone - 1) if first_gone is not None else len(a) - 1
        on = np.nonzero(h[: end_i + 1])[0]
        if len(on):
            i = int(on.max())
            r["a_out"] = float(t[i])
            full = np.nonzero(a[: i + 1] > -4)[0]
            r["a_fade"] = round(float(t[i] - t[full[-1]]), 1) if len(full) else None
    if "a_low" in c and "b_low" in c and r.get("b_in") is not None and r.get("a_out") is not None:
        al, bl, bh = np.array(c["a_low"]), np.array(c["b_low"]), np.array(c["b_high"])
        both = (t >= r["b_in"]) & (t <= r["a_out"] + 1)
        # new song playing without its bass for a while, then its bass snaps in as the old one's drops
        held = (bl < -20) & (bh > audible) & both
        if held.sum() >= 8:
            last_held = int(np.nonzero(held)[0].max())
            after = np.nonzero(bl[last_held:last_held + 8] > -8)[0]
            if len(after):
                j = last_held + int(after[0])
                a_before = np.median(al[max(0, j - 12): max(1, j - 4)])
                a_after = np.median(al[j + 1: j + 9]) if j + 1 < len(al) else a_before
                if a_before - a_after >= 4:
                    r["bass_swap_at"] = float(t[j])
    return r


# ---------- beat sync: are the two songs' beats on top of each other? ----------

def _flux(y, hop=64):
    spec = fp._spectrogram(y, hop)
    if spec.shape[1] < 10:
        return None
    fl = np.maximum(np.diff(spec, axis=1), 0)[8:120].sum(axis=0)      # ~170 Hz to 2.6 kHz: kicks, snares, hats
    fl -= np.convolve(fl, np.ones(15) / 15, mode="same")
    fl = np.maximum(fl, 0)
    return (fl - fl.mean()) / (fl.std() + 1e-9)


def _played(src, pos_fn, t, dur):
    """The song's audio for mix time t..t+dur, as it sounded in the mix."""
    p = pos_fn(t)
    i0 = int((p - src.lo) * src.scale)
    if src.keylock:
        n = int(dur / src.f * SR)
        seg = src.sig[i0:i0 + n]
        if len(seg) < n or i0 < 0:
            return None
        return np.interp(np.linspace(0, len(seg) - 1, int(dur * SR)), np.arange(len(seg)), seg).astype(np.float32)
    n = int(dur * SR)
    seg = src.sig[i0:i0 + n] if i0 >= 0 else None
    return seg if seg is not None and len(seg) == n else None


def beat_sync(src_a, pos_a, src_b, pos_b, start, end, win=4.0, step=2.0):
    """How far apart the two songs' beats were (ms, + = new song late) through the overlap."""
    hop = 64
    dt = hop / SR
    lags = []
    t = start
    while t + win <= end:
        ya, yb = _played(src_a, pos_a, t, win), _played(src_b, pos_b, t, win)
        t += step
        if ya is None or yb is None:
            continue
        ea, eb = _flux(ya, hop), _flux(yb, hop)
        if ea is None or eb is None:
            continue
        n = min(len(ea), len(eb))
        ea, eb = ea[:n], eb[:n]
        ac = np.correlate(ea, ea, "full")[n - 1:]
        lo_l, hi_l = int(0.3 / dt), int(1.0 / dt)
        if hi_l >= n:
            continue
        period = (lo_l + int(np.argmax(ac[lo_l:hi_l]))) * dt
        maxl = int(0.35 / dt)
        xc = np.array([np.dot(ea[max(0, -k): n - max(0, k)], eb[max(0, k): n - max(0, -k)]) for k in range(-maxl, maxl + 1)])
        k = int(np.argmax(xc))
        if 0 < k < len(xc) - 1:               # parabolic peak for sub-frame precision
            a_, b_, c_ = xc[k - 1], xc[k], xc[k + 1]
            frac = 0.5 * (a_ - c_) / (a_ - 2 * b_ + c_ + 1e-12)
        else:
            frac = 0.0
        lag = (k - maxl + frac) * dt
        lag = (lag + period / 2) % period - period / 2           # a whole beat off still lines up
        lags.append(round(lag * 1000))
    return lags


# ---------- loudness and beats ----------

def loudness_db(y, block=0.5):
    n = int(block * SR)
    k = len(y) // n
    if not k:
        return np.zeros(0)
    r = np.sqrt(np.mean(y[: k * n].reshape(k, n) ** 2, axis=1) + 1e-12)
    return 20 * np.log10(r)


def _onset_env(y):
    spec = np.exp(fp._spectrogram(y))          # undo log
    spec = np.log1p(spec * 10)
    flux = np.maximum(np.diff(spec, axis=1), 0).sum(axis=0)
    flux -= np.convolve(flux, np.ones(9) / 9, mode="same")
    return np.maximum(flux, 0)


def beat_stats(y):
    """(clarity, flam) for a clip: how strongly the onsets repeat at one beat period, and how much
    energy sits just after each onset (two kicks a little apart)."""
    if len(y) < SR * 3:
        return None
    env = _onset_env(y)
    if len(env) < 200 or env.std() == 0:
        return None
    env = (env - env.mean()) / (env.std() + 1e-9)
    ac = np.correlate(env, env, "full")[len(env) - 1:]
    ac /= ac[0] + 1e-9
    lag = lambda s: int(round(s / HOP_S))
    beat = ac[lag(0.33): lag(0.75)]                  # 80 to 180 BPM
    flam = ac[lag(0.04): lag(0.12)]
    if not len(beat):
        return None
    return float(beat.max()), float(flam.max())


# ---------- per transition ----------

def fmt(t):
    t = max(0, int(round(t)))
    return f"{t // 60}:{t % 60:02d}"


def analyze_transition(mix_path, a, b, file_a=None, file_b=None, idx_cache=None, bpm_a=None, bpm_b=None):
    """a, b: tracks from Job.tracks() (start, last). Returns a dict of measurements."""
    idx_cache = idx_cache if idx_cache is not None else {}
    at = float(b["start"])
    a_last = float(a.get("last", a["start"]))
    t0 = max(float(a["start"]), min(a_last, at) - 40)
    t1 = at + 40
    y = fp.decode(mix_path, t0, t1 - t0)
    if len(y) < SR * 10:
        return {"ok": False, "reason": "too short"}
    res = {"ok": True, "window": [round(t0, 1), round(t1, 1)], "flags": [], "cue": None}

    # where each song is audible
    a_out = b_in = None
    aligns = {}
    for side, path, ref in (("a", file_a, a), ("b", file_b, b)):
        if not path:
            continue
        idx = idx_cache.get(path)
        if idx is None:
            try:
                idx = idx_cache[path] = SongIndex(path)
            except Exception:
                idx = idx_cache[path] = False
        if not idx:
            continue
        # align on a stretch where only this song should be playing
        cs = (max(t0, a_last - 14) if side == "a" else min(t1 - 12, at + 4))
        clip = y[int((cs - t0) * SR): int((cs - t0 + 12) * SR)]
        if side == "a":   # A has been playing since Shazam first heard it, so it's at least that far in
            al = best_alignment(idx, clip, prefer="late", min_pos=(cs - float(a["start"])) * 0.9 - 8)
        else:             # B keeps playing until Shazam last heard it, so it can't be too close to its end
            al = best_alignment(idx, clip, prefer="early",
                                max_pos=idx.duration - (float(b.get("last", b["start"])) - cs) * 0.9 + 8)
        if not al:
            continue
        # pin the tempo down by finding the song again a bit away: the gap in song time over the gap
        # in mix time is the exact speed it was played at
        cs2 = max(t0, cs - 24) if side == "a" else min(t1 - 12, cs + 20)
        if abs(cs2 - cs) >= 8:
            clip2 = y[int((cs2 - t0) * SR): int((cs2 - t0 + 12) * SR)]
            guess = al["song_start"] + (cs2 - cs) / al["factor"]
            al2 = best_alignment(idx, clip2, factors=[al["factor"]], refine=False, min_pos=guess - 1.5, max_pos=guess + 1.5)
            if al2 and al2["keylock"] == al["keylock"]:
                rate = (al2["song_start"] - al["song_start"]) / (cs2 - cs)
                if 0.85 < rate < 1.15:
                    al["factor"] = 1 / rate
        # the clip was sped up by `factor` to match the file, so the song moves 1/factor seconds per mix second
        al["pos"] = (lambda s0, cs0, f: (lambda t: s0 + (t - cs0) / f))(al["song_start"], cs, al["factor"])
        # then fine-tune position and speed on the actual sound at two spots
        try:
            d1, r1 = refine_shift(path, al, y, t0, cs + 2)
            d2, r2 = (refine_shift(path, al, y, t0, cs2 + 2) if abs(cs2 - cs) >= 8 else (d1, 1))
            if r1 < 0.6:
                s1 = al["pos"](cs + 6) + d1
                if r2 < 0.6 and abs(cs2 - cs) >= 8:
                    s2 = al["pos"](cs2 + 6) + d2
                    rate = (s2 - s1) / (cs2 - cs)
                    if 0.85 < rate < 1.15:
                        al["factor"] = 1 / rate
                al["pos"] = (lambda s0, c0, f: (lambda t: s0 + (t - c0) / f))(s1, cs + 6, al["factor"])
                al["fit"] = round(r1, 3)
        except Exception:
            pass
        aligns[side] = (idx, al, path)

    # how loud each song is through the change, from your own copies of them
    if aligns:
        try:
            curves = gain_curves(y, t0, {k: (v[2], v[1], v[0].duration) for k, v in aligns.items()})
            rc = read_curves(curves)
            res["curves"] = curves
            res["fades"] = {k: rc.get(k) for k in ("b_fade", "a_fade")}
            if rc.get("bass_swap_at") is not None:
                res["bass_swap_at"] = round(rc["bass_swap_at"], 1)
            a_out, b_in = rc.get("a_out"), rc.get("b_in")
        except Exception as e:
            res["curves_error"] = str(e)[:200]

    if "b" in aligns:
        idx, al, _ = aligns["b"]
        b_in_t = b_in if b_in is not None else at
        pos = al["pos"](b_in_t)
        res["cue"] = {"b_in_at": round(b_in_t, 1), "b_from": round(max(0, pos), 1), "b_from_label": fmt(pos),
                      "b_len": round(idx.duration, 1), "b_tempo": round((1 / al["factor"] - 1) * 100, 1),
                      "b_repeat": bool(al.get("ambiguous")),
                      "b_keylock": al["keylock"]}
    if "a" in aligns:
        idx, al, _ = aligns["a"]
        a_out_t = a_out if a_out is not None else a_last
        pos = al["pos"](a_out_t)
        res.setdefault("cue", None)
        res["cue"] = {**(res["cue"] or {}), "a_out_at": round(a_out_t, 1), "a_to": round(pos, 1),
                      "a_to_label": fmt(pos), "a_left": round(max(0, idx.duration - pos), 1),
                      "a_left_label": fmt(idx.duration - pos), "a_len": round(idx.duration, 1),
                      "a_tempo": round((1 / al["factor"] - 1) * 100, 1)}
    if a_out is not None and b_in is not None:
        res["overlap"] = round(a_out - b_in, 1)
    else:
        res["overlap"] = None

    # loudness through the change
    db = loudness_db(y)
    tt = t0 + 0.25 + 0.5 * np.arange(len(db))
    mid = b_in if (b_in is not None and a_out is not None) else at
    lo_t, hi_t = (min(b_in, a_out), max(b_in, a_out)) if (b_in is not None and a_out is not None) else (at - 8, at + 4)
    before = db[(tt >= t0 + 2) & (tt < lo_t - 2)]
    after = db[(tt > hi_t + 2) & (tt <= t1 - 2)]
    during = db[(tt >= lo_t - 2) & (tt <= hi_t + 2)]
    if len(before) > 4 and len(after) > 4 and len(during) > 2:
        ref = min(np.median(before), np.median(after))
        # sustained dip: 3 s rolling median through the change
        k = 6
        roll = np.array([np.median(during[i:i + k]) for i in range(max(1, len(during) - k + 1))])
        dip = float(ref - roll.min())
        res["dip_db"] = round(dip, 1)
        res["level_change_db"] = round(float(np.median(after) - np.median(before)), 1)
        if dip >= 6 and res.get("dead_air_s", 0) < 1:
            res["flags"].append("dip")
        if abs(res["level_change_db"]) >= 6:
            res["flags"].append("level")
    silent = db < -45
    run = best = 0
    for s in silent[(tt >= at - 30) & (tt <= at + 20)]:
        run = run + 1 if s else 0
        best = max(best, run)
    res["dead_air_s"] = best * 0.5
    if best * 0.5 >= 1.0:
        res["flags"].append("dead_air")

    # beat sync while both play: line up each song's own drums as they were played and see how far apart they sit
    if res["overlap"] and res["overlap"] >= 4 and "a" in aligns and "b" in aligns:
        try:
            (ia_, ala, pa), (ib_, alb, pb) = aligns["a"], aligns["b"]
            sa = _Source(pa, ala, ala["pos"](b_in) - 2, ala["pos"](a_out) + 6)
            sb = _Source(pb, alb, alb["pos"](b_in) - 2, alb["pos"](a_out) + 6)
            lags = beat_sync(sa, ala["pos"], sb, alb["pos"], b_in, a_out)
            if len(lags) >= 2:
                med = float(np.median(np.abs(lags)))
                spread = max(lags) - min(lags)
                res["beat"] = {"lags_ms": lags, "offset_ms": int(np.median(lags)), "drift_ms": int(spread)}
                if med > 45 or spread > 90:
                    res["flags"].append("beats")
        except Exception as e:
            res["beat_error"] = str(e)[:200]

    if "dead_air" in res["flags"] and "dip" in res["flags"]:
        res["flags"].remove("dip")            # silence already says it
    res["score"] = score(res)
    return res


PENALTY = {"dead_air": 30, "beats": 20, "dip": 15, "level": 10, "clash": 10, "tempo": 10}


def score(res):
    s = 100
    for f in res["flags"]:
        s -= PENALTY.get(f, 0)
    return max(0, s)


# ---------- whole mix ----------

def analyze_mix(mix_path, tracks, files, info=None, progress=None):
    """tracks: Job.tracks(); files: {(artist,title): path or None}. Returns {key: result} keyed like
    the transition log ("ka>kb:at")."""
    from library import song_key
    cache, out = {}, {}
    pairs = [(a, b) for a, b in zip(tracks, tracks[1:])
             if song_key(a["artist"], a["title"]) != song_key(b["artist"], b["title"])]
    for i, (a, b) in enumerate(pairs):
        ka, kb = song_key(a["artist"], a["title"]), song_key(b["artist"], b["title"])
        k = f"{ka}>{kb}:{int(float(b['start']))}"
        if progress:
            progress(i, len(pairs), b["title"])
        try:
            out[k] = analyze_transition(mix_path, a, b, files.get(ka), files.get(kb), cache)
        except Exception as e:
            out[k] = {"ok": False, "reason": str(e)[:200]}
    return out


def summarize(results):
    ok = [r for r in results.values() if r.get("ok")]
    if not ok:
        return None
    flags = {}
    for r in ok:
        for f in r["flags"]:
            flags[f] = flags.get(f, 0) + 1
    ov = [r["overlap"] for r in ok if r.get("overlap") is not None]
    cues = [r["cue"] for r in ok if r.get("cue") and "b_from" in r["cue"]]
    return {"score": round(sum(r["score"] for r in ok) / len(ok)), "count": len(ok), "flags": flags,
            "blend_median": round(float(np.median(ov))) if ov else None,
            "cue_known": len(cues),
            "from_top": sum(1 for c in cues if c["b_from"] < 8),
            "clean": sum(1 for r in ok if not r["flags"])}
