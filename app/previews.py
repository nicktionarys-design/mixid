"""
Song previews and lengths from Apple's free iTunes Search API.

1. Preview learning: before and during a scan, MixID downloads the 30-second preview of each song
   the creator listed (and songs DJs play a lot) and adds it to song memory, so memory can answer
   those spots on your Mac instead of asking Shazam.
2. Song length: how long each song runs, so the planner can predict when a song will end.

Apple asks for roughly 20 requests a minute at most; MixID stays well under that.
"""

import json
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path
import safeio

SEARCH = "https://itunes.apple.com/search"
MIN_GAP = 3.5            # seconds between Apple requests (about 17 a minute)
FORGET_MISS = 14 * 86400  # look a song up again after two weeks if Apple didn't have it


def _norm(s):
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", (s or "").lower())
    s = re.sub(r"\b(feat|ft|featuring)\b.*", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def _words(s):
    return set(_norm(s).split())


def _similar(a, b):
    A, B = _words(a), _words(b)
    if not A or not B:
        return 0.0
    return len(A & B) / min(len(A), len(B))


class Previews:
    def __init__(self, path: Path):
        self.path = path
        self.data = {}          # song key -> {"len", "preview", "url", "a", "t", "at"} or {"none": True, "at"}
        try:
            self.data = json.loads(path.read_text())
        except (OSError, ValueError):
            self.data = {}
        self._lock = threading.Lock()
        self._last = 0.0
        self.task = None        # {"done", "total", "learned", "current", "finished"}
        self.stats = {"searched": 0, "learned": 0, "failed": 0}

    def save(self):
        safeio.atomic_write(self.path, json.dumps(self.data))

    def _get(self, url, timeout=20):
        with self._lock:
            wait = self._last + MIN_GAP - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": "MixID/4 (personal DJ tool)"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()

    def lookup(self, key, artist, title, fetch=True):
        """Apple's info for a song (cached). None if Apple doesn't have it or fetch=False and not cached."""
        c = self.data.get(key)
        if c and (not c.get("none") or time.time() - c.get("at", 0) < FORGET_MISS):
            return None if c.get("none") else c
        if not fetch:
            return None
        term = f"{artist} {title}".strip()
        q = urllib.parse.urlencode({"term": re.sub(r"[\(\)\[\]]", " ", term)[:120], "media": "music",
                                    "entity": "song", "limit": 8})
        try:
            res = json.loads(self._get(f"{SEARCH}?{q}")).get("results", [])
        except Exception:
            return None                       # network trouble: don't cache, try again later
        self.stats["searched"] += 1
        best, best_s = None, 0.0
        for r in res:
            ts = _similar(title, r.get("trackName", ""))
            as_ = _similar(artist, r.get("artistName", "")) if artist else 0.5
            s = ts * 0.7 + as_ * 0.3
            if ts >= 0.6 and as_ >= 0.3 and s > best_s:
                best, best_s = r, s
        if not best:
            self.data[key] = {"none": True, "at": time.time()}
        else:
            self.data[key] = {"len": round(best.get("trackTimeMillis", 0) / 1000, 1) or None,
                              "preview": best.get("previewUrl"), "url": best.get("trackViewUrl", ""),
                              "a": best.get("artistName"), "t": best.get("trackName"), "at": time.time()}
        return None if self.data[key].get("none") else self.data[key]

    def length(self, key):
        c = self.data.get(key)
        return c.get("len") if c and not c.get("none") else None

    def learn(self, mem, decode, songs, should_stop=lambda: False):
        """Add each song's preview to song memory. songs: [{"k", "artist", "title"}]. Returns songs learned."""
        todo = [s for s in songs if not mem.knows(s["k"]) and not (self.data.get(s["k"]) or {}).get("learned")]
        if not todo:
            return 0
        self.task = {"done": 0, "total": len(todo), "learned": 0, "current": "", "finished": False}
        n = 0
        try:
            for s in todo:
                if should_stop():
                    break
                self.task["current"] = f"{s['artist']} - {s['title']}"
                info = self.lookup(s["k"], s["artist"], s["title"])
                if info and info.get("preview"):
                    try:
                        with tempfile.TemporaryDirectory() as d:
                            p = Path(d) / "preview.m4a"
                            p.write_bytes(self._get(info["preview"], timeout=40))
                            y = decode(p)
                        if len(y) and mem.add(s["k"], s["artist"], s["title"], "", y, "preview"):
                            info["learned"] = True
                            n += 1
                            self.stats["learned"] += 1
                            self.task["learned"] = n
                    except Exception:
                        self.stats["failed"] += 1
                self.task["done"] += 1
            self.save()
        finally:
            self.task = {**self.task, "finished": True, "current": "", "at": time.time()}
        return n
