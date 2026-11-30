"""
Song memory: MixID's own local fingerprint library.

Uses the classic landmark technique (the same idea Shazam was built on, from Avery
Wang's 2003 paper): find the loudest peaks in the audio's spectrogram, pair nearby
peaks into hashes (freq1, freq2, time gap), and store them with the time they occur.
A clip matches a song when many of its hashes line up with the song's at one
consistent time offset. Background noise, crossfades and EQ knock out some peaks,
but the ones that survive still line up.

MixID learns from mixes: every song Shazam identifies gets fingerprinted from that
stretch of the mix. Later clips are checked against memory first, and a confident
match skips the Shazam lookup entirely.
"""

import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import numpy as np

SR = 11025
N_FFT = 512
HOP = 256                 # ~23 ms per frame
PEAKS_PER_SEC = 18
FANOUT = 4
DT_MAX = 63               # frames (~1.5 s) to look ahead for a pair
DF_MAX = 31               # frequency bins up/down for a pair
F_MIN_BIN = 4             # ignore rumble below ~90 Hz

# match rules (tuned on the benchmark; strict on purpose: a wrong ID is worse than a miss)
MIN_ALIGNED = 14          # hashes that must line up at one offset
MIN_RATIO = 2.8           # best song must beat the runner-up by this much
# a match found only after trying a tempo change needs more evidence, since each extra try is a chance to be fooled
VARIANT_RULES = ((40, 3.0), (22, 4.0))   # (min aligned, min ratio): pass either one
MIN_FRACTION = 0.035      # and cover this share of the clip's hashes
LEARN_MAX_S = 120         # fingerprint at most this much of each song
LEARN_MIN_S = 20


# ---------- audio ----------

def decode(path, start=0.0, dur=None):
    """Mono float32 at SR via ffmpeg."""
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, start):.2f}"]
    if dur:
        cmd += ["-t", f"{dur:.2f}"]
    cmd += ["-i", str(path), "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


# ---------- fingerprinting ----------

def _spectrogram(y, hop=HOP):
    if len(y) < N_FFT * 4:
        return np.zeros((N_FFT // 2 + 1, 0), np.float32)
    win = np.hanning(N_FFT).astype(np.float32)
    hop = max(32, int(round(hop)))
    y = np.ascontiguousarray(y, dtype=np.float32)
    n = 1 + (len(y) - N_FFT) // hop
    frames = np.lib.stride_tricks.as_strided(y, shape=(n, N_FFT), strides=(y.strides[0] * hop, y.strides[0]))
    spec = np.abs(np.fft.rfft(frames * win, axis=1)).T          # (freq, time)
    spec = np.log(np.maximum(spec, 1e-6))
    spec -= spec.mean()
    return spec


def _peaks(spec):
    """Local maxima in a (freq, time) neighbourhood, thinned to ~PEAKS_PER_SEC."""
    F, T = spec.shape
    if T < 3:
        return np.zeros((0, 2), int)
    pad_f, pad_t = 10, 7
    # separable max filter: max over frequency, then over time (same result, far cheaper)
    pf = np.pad(spec, ((pad_f, pad_f), (0, 0)), mode="constant", constant_values=-1e9)
    m1 = np.lib.stride_tricks.sliding_window_view(pf, 2 * pad_f + 1, axis=0).max(axis=-1)
    pt = np.pad(m1, ((0, 0), (pad_t, pad_t)), mode="constant", constant_values=-1e9)
    local_max = np.lib.stride_tricks.sliding_window_view(pt, 2 * pad_t + 1, axis=1).max(axis=-1)
    mask = (spec >= local_max) & (spec > np.percentile(spec, 80))
    mask[:F_MIN_BIN, :] = False
    f_idx, t_idx = np.nonzero(mask)
    if not len(f_idx):
        return np.zeros((0, 2), int)
    vals = spec[f_idx, t_idx]
    keep = int(PEAKS_PER_SEC * T * HOP / SR) + 1
    if len(vals) > keep:
        top = np.argpartition(-vals, keep)[:keep]
        f_idx, t_idx = f_idx[top], t_idx[top]
    order = np.argsort(t_idx, kind="stable")
    return np.stack([t_idx[order], f_idx[order]], axis=1)


def fingerprint(y, hop=HOP):
    """Returns array of (hash, t_anchor) int64 pairs (vectorized pairing)."""
    pk = _peaks(_spectrogram(y, hop))
    n = len(pk)
    if n < 2:
        return np.zeros((0, 2), np.int64)
    t, f = pk[:, 0].astype(np.int64), pk[:, 1].astype(np.int64)
    K = min(40, n - 1)
    idx = np.arange(n)[:, None] + np.arange(1, K + 1)[None, :]          # each anchor's next K peaks
    valid = idx < n
    idx = np.minimum(idx, n - 1)
    dt = t[idx] - t[:, None]
    df = f[idx] - f[:, None]
    ok = valid & (dt > 0) & (dt <= DT_MAX) & (np.abs(df) <= DF_MAX)
    rank = np.cumsum(ok, axis=1)
    ok &= rank <= FANOUT
    a, b = np.nonzero(ok)
    h = (f[a] << 12) | ((df[a, b] + DF_MAX) << 6) | dt[a, b]
    return np.stack([h, t[a]], axis=1)


def _resample(y, factor):
    """Play `y` faster by `factor` (pitch and tempo together, like a pitch fader without key lock)."""
    idx = np.arange(0, len(y) - 1, factor)
    return np.interp(idx, np.arange(len(y)), y).astype(np.float32)


# Tempo variants tried when the plain lookup misses. DJs commonly shift a few percent;
# each variant is a separate strict test, so a miss stays a miss.
SPEEDS = (1.02, 0.98, 1.04, 0.96, 1.06, 0.94)


# ---------- store ----------

class Memory:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()   # one shared connection: every query goes through this lock
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS songs (id INTEGER PRIMARY KEY, key TEXT UNIQUE, artist TEXT, title TEXT,
                                              link TEXT, seconds REAL DEFAULT 0, sources INTEGER DEFAULT 0, created REAL);
            CREATE TABLE IF NOT EXISTS hashes (hash INTEGER, song INTEGER, t INTEGER);
            CREATE INDEX IF NOT EXISTS hashes_hash ON hashes(hash);
            CREATE TABLE IF NOT EXISTS learned (source TEXT PRIMARY KEY, at REAL);
        """)
        self.db.execute("PRAGMA synchronous=NORMAL")      # safe with WAL, much faster commits
        self._local = threading.local()                  # one read-only connection per thread (WAL lets reads run during writes)
        self._stats = None
        self._hash_count = None

    def _r(self):
        c = getattr(self._local, "con", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=30)
            c.execute("PRAGMA query_only=1")
            self._local.con = c
        return c

    def maintain(self):
        """Occasional upkeep: refresh the query planner's statistics and fold the WAL back in."""
        with self._lock:
            self.db.execute("PRAGMA optimize")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    # learning
    def add(self, key, artist, title, link, y, source_id=""):
        """Fingerprint audio `y` for this song. Returns number of hashes stored."""
        fp = fingerprint(y)
        if not len(fp):
            return 0
        self._stats = None
        with self._lock:
            cur = self.db.execute("SELECT id, seconds FROM songs WHERE key=?", (key,)).fetchone()
            if cur is None:
                sid = self.db.execute("INSERT INTO songs(key, artist, title, link, created) VALUES (?,?,?,?,?)",
                                      (key, artist, title, link, time.time())).lastrowid
                base = 0
            else:
                sid = cur[0]
                if cur[1] >= LEARN_MAX_S * 3:      # plenty of this song already
                    return 0
                base = int(cur[1] * SR / HOP) + 10000   # keep each learned stretch on its own timeline
            self.db.executemany("INSERT INTO hashes(hash, song, t) VALUES (?,?,?)",
                                [(int(h), sid, int(t) + base) for h, t in fp])
            self.db.execute("UPDATE songs SET seconds = seconds + ?, sources = sources + 1, artist=?, title=?, "
                            "link=COALESCE(NULLIF(?, ''), link) WHERE id=?",
                            (len(y) / SR, artist, title, link, sid))
            self.db.commit()
        return len(fp)

    def mark_learned(self, source):
        with self._lock:
            self.db.execute("INSERT OR REPLACE INTO learned(source, at) VALUES (?,?)", (source, time.time()))
            self.db.commit()

    def learned(self, source):
        return self._r().execute("SELECT 1 FROM learned WHERE source=?", (source,)).fetchone() is not None

    # recognizing
    def _match(self, fp, variant=False):
        if len(fp) < 20:
            return None, {"hashes": len(fp)}
        qt = {}
        for h, t in fp:
            qt.setdefault(int(h), []).append(int(t))
        hashes = list(qt)
        rows = []
        rc = self._r()
        for i in range(0, len(hashes), 900):
            chunk = hashes[i:i + 900]
            rows += rc.execute(
                f"SELECT hash, song, t FROM hashes WHERE hash IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        dbg = {"hashes": len(fp)}
        if not rows:
            return None, dbg
        votes = {}
        for h, song, t in rows:
            for tq in qt[h]:
                k = (song, (t - tq) // 2)            # 2-frame offset bins tolerate small timing jitter
                votes[k] = votes.get(k, 0) + 1
        best = {}
        for (song, off), v in votes.items():
            v2 = v + votes.get((song, off + 1), 0)
            if v2 > best.get(song, 0):
                best[song] = v2
        ranked = sorted(best.items(), key=lambda kv: -kv[1])
        top_song, top = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0
        dbg.update(top=top, second=second)
        if top < MIN_ALIGNED or top < MIN_RATIO * max(second, 3) or top < MIN_FRACTION * len(fp):
            return None, dbg
        if variant and not any(top >= a and top >= r * max(second, 3) for a, r in VARIANT_RULES):
            return None, dbg
        r = self._r().execute("SELECT artist, title, link FROM songs WHERE id=?", (top_song,)).fetchone()
        if not r:
            return None, dbg
        return {"artist": r[0], "title": r[1], "link": r[2] or "", "via": "memory", "score": int(top)}, dbg

    def identify(self, y, speeds=True):
        """Plain lookup first; on a miss, try common DJ tempo changes, both pitch-shifted
        (resampled) and key-locked (time-stretched, same pitch). Returns (match|None, debug)."""
        m, dbg = self._match(fingerprint(y))
        if m or not speeds or not self.has_songs():
            return m, dbg
        for sp in SPEEDS:
            m, d = self._match(fingerprint(_resample(y, sp)), variant=True)   # vinyl-style: pitch moves with tempo
            if m:
                return {**m, "speed": sp, "keylock": False}, d
            m, d = self._match(fingerprint(y, hop=HOP * sp), variant=True)    # key lock: same pitch, stretched time
            if m:
                return {**m, "speed": sp, "keylock": True}, d
        return None, dbg

    def has_songs(self):
        return self._r().execute("SELECT 1 FROM songs LIMIT 1").fetchone() is not None

    def stats(self):
        if self._stats and time.time() - self._stats[0] < 60:          # counting millions of hashes is slow: cache a minute
            return self._stats[1]
        rc = self._r()
        s = rc.execute("SELECT COUNT(*), COALESCE(SUM(seconds),0) FROM songs").fetchone() or (0, 0)
        h = (rc.execute("SELECT MAX(rowid) FROM hashes").fetchone() or (0,))[0] or 0   # rows are only ever added: max rowid = count
        size = sum(p.stat().st_size for p in self.path.parent.glob(self.path.name + "*") if p.exists())
        st = {"songs": s[0], "minutes": round(s[1] / 60, 1), "hashes": h, "mb": round(size / 1e6, 1)}
        self._stats = (time.time(), st)
        return st

    def rename(self, old_key, new_key, artist, title):
        """Your fix in a tracklist also fixes memory."""
        with self._lock:
            old = self.db.execute("SELECT id FROM songs WHERE key=?", (old_key,)).fetchone()
            if not old or old_key == new_key:
                if old:
                    self.db.execute("UPDATE songs SET artist=?, title=? WHERE id=?", (artist, title, old[0]))
                    self.db.commit()
                return
            new = self.db.execute("SELECT id FROM songs WHERE key=?", (new_key,)).fetchone()
            if new:
                self.db.execute("UPDATE hashes SET song=? WHERE song=?", (new[0], old[0]))
                self.db.execute("DELETE FROM songs WHERE id=?", (old[0],))
            else:
                self.db.execute("UPDATE songs SET key=?, artist=?, title=? WHERE id=?", (new_key, artist, title, old[0]))
            self.db.commit()

    def knows(self, key):
        return self._r().execute("SELECT 1 FROM songs WHERE key=?", (key,)).fetchone() is not None

    def forget(self, key):
        with self._lock:
            r = self.db.execute("SELECT id FROM songs WHERE key=?", (key,)).fetchone()
            if r:
                self.db.execute("DELETE FROM hashes WHERE song=?", (r[0],))
                self.db.execute("DELETE FROM songs WHERE id=?", (r[0],))
                self.db.commit()

    def clear(self):
        with self._lock:
            self.db.executescript("DELETE FROM hashes; DELETE FROM songs; DELETE FROM learned;")
            self.db.commit()
            self.db.execute("VACUUM")
