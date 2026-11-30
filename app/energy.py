"""
Energy for each song in your library, 1 (chill) to 10 (peak time), measured from your files.

It listens to about 90 seconds from the body of the song and combines how loud it is, how busy the
drums are (onsets per second), how bright it sounds, and its tempo. Scores are relative to your own
library, so a 10 is among the most intense songs you own.
"""

import json
import time
from pathlib import Path

import numpy as np

import memory as fp
import safeio

SR = fp.SR


def features(path, length=None):
    start = max(20.0, (length or 200) * 0.3)
    y = fp.decode(path, start, 90)
    if len(y) < SR * 20:
        y = fp.decode(path, 0, 90)
    if len(y) < SR * 10:
        return None
    rms = float(np.sqrt(np.mean(y ** 2)) + 1e-9)
    spec = np.exp(fp._spectrogram(y))                       # magnitude
    freqs = np.fft.rfftfreq(fp.N_FFT, 1 / SR)
    power = spec ** 2
    centroid = float(np.sum(freqs[:, None] * power) / (np.sum(power) + 1e-9))
    flux = np.maximum(np.diff(np.log1p(spec * 10), axis=1), 0).sum(axis=0)
    flux = flux - np.convolve(flux, np.ones(9) / 9, mode="same")
    thr = flux.mean() + flux.std()
    peaks = int(np.sum((flux[1:-1] > thr) & (flux[1:-1] >= flux[:-2]) & (flux[1:-1] >= flux[2:])))
    secs = len(y) / SR
    return {"loud": round(20 * np.log10(rms), 2), "onsets": round(peaks / secs, 3), "bright": round(centroid, 1)}


def _z(v):
    v = np.asarray(v, float)
    sd = v.std()
    return (v - v.mean()) / sd if sd > 0 else v * 0


def _bpm_norm(b):
    if not b:
        return None
    while b < 85:
        b *= 2
    while b > 175:
        b /= 2
    return b


class EnergyStore:
    def __init__(self, path: Path):
        self.path = path
        self.raw = {}           # file path -> [mtime, features]
        if path.exists():
            try:
                self.raw = json.loads(path.read_text())
            except ValueError:
                self.raw = {}
        self.task = None
        self._scores = None

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.path, json.dumps(self.raw))

    def missing(self, songs):
        out = []
        for s in songs:
            try:
                m = Path(s["path"]).stat().st_mtime
            except OSError:
                continue
            c = self.raw.get(s["path"])
            if not c or c[0] != m:
                out.append(s)
        return out

    compute = None               # set by the app to run in the background worker

    def measure(self, songs, should_stop=lambda: False):
        todo = self.missing(songs)
        self.task = {"done": 0, "total": len(todo), "current": ""}
        try:
            for i, s in enumerate(todo):
                if should_stop():
                    break
                self.task["current"] = f"{s['artist']} - {s['title']}"
                try:
                    f = (self.compute or (lambda x: features(x["path"], x.get("length"))))(s)
                    self.raw[s["path"]] = [Path(s["path"]).stat().st_mtime, f]
                except Exception:
                    self.raw[s["path"]] = [0, None]
                self.task["done"] = i + 1
                if i % 25 == 24:
                    self.save()
            self.save()
        finally:
            self.task = {**self.task, "finished": True, "at": time.time()}
            self._scores = None

    def scores(self, songs):
        """song key -> energy 1..10 for songs measured so far."""
        rows = []
        for s in songs:
            c = self.raw.get(s["path"])
            if c and c[1]:
                rows.append((s["k"], c[1], _bpm_norm(s.get("bpm"))))
        if len(rows) < 5:
            return {}
        loud = _z([r[1]["loud"] for r in rows])
        ons = _z([r[1]["onsets"] for r in rows])
        bright = _z([r[1]["bright"] for r in rows])
        bpms = [r[2] for r in rows]
        mb = np.mean([b for b in bpms if b]) if any(bpms) else 0
        bz = _z([b if b else mb for b in bpms])
        raw = 0.3 * loud + 0.35 * ons + 0.2 * bright + 0.15 * bz
        ranks = raw.argsort().argsort() / max(1, len(raw) - 1)
        return {r[0]: int(round(1 + 9 * q)) for r, q in zip(rows, ranks)}
