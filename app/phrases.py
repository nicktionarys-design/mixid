"""
Phrase markers: where each song's sections start and what they are.

The song is laid out on a bar grid (from its Serato beatgrid when it has one, otherwise from the
song's BPM and the drum hits). For every bar we measure the bass, mids, highs and how busy the
drums are, then cut the song into sections of 4 to 32 bars where the sound changes most, favoring
8 and 16 bar lengths. Each section gets a label from how intense it is against the rest of the song:

  Intro   quieter opening before the song gets going
  Build   a rising section right before a drop
  Drop    the song's most intense sections (bass and drums full on)
  Break   a quieter section in the middle
  Main    everything else (verses, grooves)
  Outro   quieter ending after the last big section
"""

import json
import time
from pathlib import Path

import numpy as np

import memory as fp
import hotcues
import safeio

SR = fp.SR
VERSION = 1
LABELS = ("Intro", "Build", "Drop", "Break", "Main", "Outro")


# ---------- bar grid ----------

def _fold(bpm):
    if not bpm:
        return None
    while bpm < 70:
        bpm *= 2
    while bpm > 180:
        bpm /= 2
    return bpm


def _tempo_from_flux(flux, fps):
    """BPM from the onset envelope's autocorrelation, 70-180."""
    f = flux - flux.mean()
    ac = np.correlate(f, f, mode="full")[len(f) - 1:]
    lo, hi = int(fps * 60 / 180), int(fps * 60 / 70)
    if hi >= len(ac):
        return None
    lag = lo + int(np.argmax(ac[lo:hi]))
    # refine with neighbors (parabolic)
    if 0 < lag < len(ac) - 1:
        a, b, c = ac[lag - 1], ac[lag], ac[lag + 1]
        d = (a - c) / (2 * (a - 2 * b + c)) if (a - 2 * b + c) else 0
        lag = lag + float(np.clip(d, -0.5, 0.5))
    return 60 * fps / lag


def _phase(env, fps, period):
    """Offset (s) of the beat comb that lines up best with env."""
    best, best_v = 0.0, -1.0
    n = len(env)
    for k in range(int(period * fps)):
        idx = (k + np.arange(0, n / fps / period) * period * fps).astype(int)
        idx = idx[idx < n]
        v = env[idx].mean() if len(idx) else 0
        if v > best_v:
            best, best_v = k / fps, v
    return best


def grid_for(path, bpm, flux, low_flux, fps):
    """(first downbeat s, bpm, source)."""
    g = hotcues.read_beatgrid(path)
    if g and g[1] and 60 < g[1] < 200:
        return g[0], float(g[1]), "serato"
    est = _tempo_from_flux(flux, fps)
    b = _fold(bpm) or _fold(est)
    if bpm and est:
        # trust the tagged BPM but fix half/double time against what we hear
        cands = [b * m for m in (0.5, 1, 2) if 70 <= b * m <= 180]
        b = min(cands, key=lambda x: abs(x - est)) if cands else b
    if not b:
        return None
    env = low_flux / (low_flux.max() + 1e-9) + 0.3 * flux / (flux.max() + 1e-9)   # kicks lead, other hits help
    span = 0.6 if bpm else 1.5
    best_b, best_v, beat = b, -1.0, 0.0
    for cand in np.arange(b - span, b + span + 1e-6, 0.05):          # fine-tune tempo so the grid doesn't drift
        ph = _phase(env, fps, 60.0 / cand)
        idx = ((ph + np.arange(0, len(env) / fps * cand / 60) * 60.0 / cand) * fps).round().astype(int)
        idx = idx[idx < len(env)]
        v = env[idx].mean()
        if v > best_v:
            best_b, best_v, beat = cand, v, ph
    b, period = float(best_b), 60.0 / best_b
    # downbeat: of the 4 beat offsets, the one where kicks hit hardest
    bar = 4 * period
    best, best_v = beat, -1
    for k in range(4):
        off = beat + k * period
        idx = ((off + np.arange(0, len(low_flux) / fps / bar) * bar) * fps).round().astype(int)
        idx = idx[idx < len(low_flux)]
        v = low_flux[idx].mean() if len(idx) else 0
        if v > best_v:
            best, best_v = off, v
    return best % bar, b, "estimated"


# ---------- features ----------

def _bands(path):
    y = fp.decode(path)
    if len(y) < SR * 30:
        return None
    hop = 256
    spec = np.exp(fp._spectrogram(y, hop))                  # magnitude [bins, frames]
    freqs = np.fft.rfftfreq(fp.N_FFT, 1 / SR)
    p = spec ** 2
    low = p[(freqs >= 30) & (freqs < 150)].sum(0)
    mid = p[(freqs >= 150) & (freqs < 2000)].sum(0)
    high = p[freqs >= 2000].sum(0)
    lg = np.log1p(spec * 10)
    flux = np.maximum(np.diff(lg, axis=1), 0).sum(0)
    flux = np.concatenate([[0], flux])
    lflux = np.maximum(np.diff(lg[(freqs >= 30) & (freqs < 150)], axis=1), 0).sum(0)
    lflux = np.concatenate([[0], lflux])
    fps = SR / hop
    return {"low": low, "mid": mid, "high": high, "flux": flux, "lflux": lflux, "fps": fps, "dur": len(y) / SR}


def _bar_features(b, first, bpm):
    fps, bar = b["fps"], 4 * 60.0 / bpm
    off = first % bar
    if off > 0.1 * bar:
        off -= bar                      # count the pickup before the first downbeat as bar 1
    starts = np.arange(off, b["dur"] - bar * 0.5, bar)
    feats = []
    for s in starts:
        i0, i1 = max(0, int(s * fps)), int((s + bar) * fps)
        if i1 - i0 < 4:
            continue
        seg = slice(i0, min(i1, len(b["low"])))
        feats.append([10 * np.log10(b["low"][seg].mean() + 1e-9), 10 * np.log10(b["mid"][seg].mean() + 1e-9),
                      10 * np.log10(b["high"][seg].mean() + 1e-9), b["flux"][seg].mean()])
    return starts[:len(feats)], np.array(feats), bar


# ---------- sections ----------

SEG_LENS = (4, 8, 12, 16, 24, 32)
LEN_PENALTY = {4: 1.6, 8: 0.0, 12: 1.2, 16: 0.0, 24: 0.6, 32: 0.3}


def segment(F, lam=2.0):
    """Split bars into sections, minimizing spread inside each section plus a cost per section."""
    n = len(F)
    if n < 4:
        return [(0, n)]
    Z = (F - F.mean(0)) / (F.std(0) + 1e-6)
    cs = np.vstack([np.zeros(Z.shape[1]), np.cumsum(Z, 0)])
    cs2 = np.vstack([np.zeros(Z.shape[1]), np.cumsum(Z ** 2, 0)])

    def cost(i, j):
        m = j - i
        s, s2 = cs[j] - cs[i], cs2[j] - cs2[i]
        return float((s2 - s * s / m).sum())

    best = [0.0] + [np.inf] * n
    back = [0] * (n + 1)
    for j in range(1, n + 1):
        for L in SEG_LENS:
            i = j - L
            if i < 0:
                continue
            c = best[i] + cost(i, j) + lam + LEN_PENALTY[L]
            if c < best[j]:
                best[j], back[j] = c, i
        if j == n and best[j] == np.inf:
            # leftovers shorter than 4 bars at the end/start: allow any length
            for i in range(max(0, j - 3), j):
                c = best[i] + cost(i, j) + lam + 2.0 if np.isfinite(best[i]) else np.inf
                if c < best[j]:
                    best[j], back[j] = c, i
    if not np.isfinite(best[n]):
        return [(0, n)]
    cuts, j = [], n
    while j > 0:
        cuts.append((back[j], j))
        j = back[j]
    return cuts[::-1]


def label(F, segs):
    """Name each section from how intense it is against the rest of the song."""
    Z = (F - F.mean(0)) / (F.std(0) + 1e-6)
    lvl_bar = 0.4 * Z[:, 0] + 0.2 * Z[:, 1] + 0.15 * Z[:, 2] + 0.25 * Z[:, 3]
    lv = np.array([lvl_bar[i:j].mean() for i, j in segs])
    slope = np.array([np.polyfit(np.arange(j - i), lvl_bar[i:j], 1)[0] if j - i >= 3 else 0.0 for i, j in segs])
    hi = max(lv.max() - 0.45, np.percentile(lv, 60))
    lo = np.percentile(lv, 35)
    out = ["Main"] * len(segs)
    drops = [k for k in range(len(segs)) if lv[k] >= hi and lv[k] > 0.15]
    for k in drops:
        out[k] = "Drop"
    if drops:
        first_big, last_big = drops[0], drops[-1]
    else:
        first_big, last_big = int(np.argmax(lv)), int(np.argmax(lv))
    for k in range(len(segs)):
        if out[k] == "Drop":
            continue
        if k < first_big and lv[k] <= lo + 0.1 and all(out[m] != "Drop" for m in range(k)):
            out[k] = "Intro"
        elif k > last_big and lv[k] <= lo + 0.1:
            out[k] = "Outro"
        elif first_big < k < last_big and lv[k] < lo:
            out[k] = "Break"
    for k in range(len(segs) - 1):
        if out[k + 1] == "Drop" and (out[k] in ("Main", "Break") or (out[k] == "Intro" and k > 0)) and (slope[k] > 0.04 or lv[k] < lv[k + 1] - 0.6):
            out[k] = "Build"
    # a quiet opening that runs into a Build is still the Intro
    if len(out) > 1 and out[0] in ("Main", "Break") and lv[0] <= lo:
        out[0] = "Intro"
    if len(out) > 1 and out[-1] in ("Main", "Break") and lv[-1] <= lo:
        out[-1] = "Outro"
    return out


def analyze(path, bpm=None):
    b = _bands(path)
    if not b:
        return None
    g = grid_for(path, bpm, b["flux"], b["lflux"], b["fps"])
    if not g:
        return None
    first, tempo, src = g
    starts, F, bar = _bar_features(b, first, tempo)
    if len(F) < 8:
        return None
    segs = segment(F)
    labels = label(F, segs)
    merged = []
    for (i, j), lab in zip(segs, labels):          # neighbors with the same label become one section
        if merged and merged[-1][2] == lab:
            merged[-1][1] = j
        else:
            merged.append([i, j, lab])
    dur = b["dur"]
    phrases = []
    for i, j, lab in merged:
        s = max(0.0, float(starts[i]))
        e = float(starts[j]) if j < len(starts) else dur
        phrases.append([round(s, 2), round(min(e, dur), 2), lab, j - i])
    if phrases:
        phrases[0][0] = 0.0
    return {"v": VERSION, "grid": [round(float(first), 3), round(float(tempo), 2), src], "phrases": phrases,
            "dur": round(dur, 2)}


# ---------- helpers for other features ----------

def intro_outro(ph):
    """(seconds of intro-ish mixable start, seconds of mixable end) from phrases, or (None, None).

    The mixable start runs to the first Build/Drop/Main section that isn't the Intro; the end is the
    Outro (or the last section when the song ends on a quieter one)."""
    if not ph or not ph.get("phrases"):
        return None, None
    P = ph["phrases"]
    intro = P[0][1] - P[0][0] if P[0][2] == "Intro" else 0.0
    outro = P[-1][1] - P[-1][0] if P[-1][2] == "Outro" else 0.0
    return intro, outro


def bars(ph, seconds):
    if not ph or not seconds:
        return 0
    return seconds / (4 * 60.0 / ph["grid"][1])


def compact(ph):
    """What the UI needs: [[start, end, label], ...]."""
    if not ph:
        return None
    return [p[:3] for p in ph["phrases"]]


class PhraseStore:
    def __init__(self, path: Path):
        self.path = path
        self.data = {}          # file path -> [mtime, result]
        if path.exists():
            try:
                self.data = json.loads(path.read_text())
            except ValueError:
                self.data = {}
        self.task = None
        self.compute = None      # set by the app to run in the background worker

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.path, json.dumps(self.data))

    def get(self, path):
        c = self.data.get(path)
        if not c or not c[1] or c[1].get("v") != VERSION:
            return None
        return c[1]

    def missing(self, songs):
        out = []
        for s in songs:
            try:
                m = Path(s["path"]).stat().st_mtime
            except OSError:
                continue
            c = self.data.get(s["path"])
            if not c or c[0] != m or (c[1] and c[1].get("v") != VERSION):
                out.append(s)
        return out

    def measure(self, songs, should_stop=lambda: False, priority=()):
        todo = self.missing(songs)
        pri = set(priority)
        todo.sort(key=lambda s: s["k"] not in pri)
        self.task = {"done": 0, "total": len(todo), "current": ""}
        try:
            for i, s in enumerate(todo):
                if should_stop():
                    break
                self.task["current"] = f"{s['artist']} - {s['title']}"
                try:
                    r = self.compute(s) if self.compute else analyze(s["path"], s.get("bpm"))
                    self.data[s["path"]] = [Path(s["path"]).stat().st_mtime, r]
                except Exception:
                    self.data[s["path"]] = [0, None]
                self.task["done"] = i + 1
                if i % 20 == 19:
                    self.save()
            self.save()
        finally:
            self.task = {**self.task, "finished": True, "at": time.time()}
