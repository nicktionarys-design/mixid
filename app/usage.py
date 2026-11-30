"""
Local usage tracking for MixID.

Shazam (via ShazamIO) has no account or dashboard and publishes no limits, so
MixID counts its own calls. Every Shazam lookup attempt and Spotify API call is
appended to usage.jsonl in the MixID folder. The app and the Terminal tool
share the file, so the totals cover both.
"""

import json
import os
import threading
import time
from collections import Counter, deque
from pathlib import Path

KEEP_DAYS = 120


class Usage:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.recent = deque(maxlen=400)     # in-memory window for health/pace
        self._load_recent()

    def _load_recent(self):
        if not self.path.exists():
            return
        cutoff = time.time() - 3600
        for e in self._iter():
            if e.get("svc") == "shazam" and e.get("t", 0) >= cutoff:
                self.recent.append(e)

    def _iter(self):
        if not self.path.exists():
            return
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue

    def log(self, svc: str, **fields):
        e = {"t": round(time.time(), 2), "svc": svc, **fields}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(e) + "\n")
        if svc == "shazam":
            self.recent.append(e)
        return e

    def prune(self):
        """Drop events older than KEEP_DAYS (rewrites the file atomically)."""
        if not self.path.exists():
            return
        cutoff = time.time() - KEEP_DAYS * 86400
        kept = [e for e in self._iter() if e.get("t", 0) >= cutoff]
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for e in kept:
                f.write(json.dumps(e) + "\n")
        os.replace(tmp, self.path)

    # ---------- daily budget ----------
    @staticmethod
    def day_start(t=None):
        lt = time.localtime(t or time.time())
        return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))

    def lookups_today(self):
        start = self.day_start()
        return sum(1 for e in self._iter() if e.get("svc") == "shazam" and "result" in e and e.get("t", 0) >= start)

    def budget_history(self, days=7):
        """Per day: lookups made, and how many it took before Shazam first forced a rest (its real limit)."""
        start = self.day_start() - (days - 1) * 86400
        out = {}
        for e in self._iter():
            t = e.get("t", 0)
            if e.get("svc") != "shazam" or t < start:
                continue
            d = out.setdefault(time.strftime("%Y-%m-%d", time.localtime(t)), {"lookups": 0, "blocked_after": None, "refused": 0})
            if "result" in e:
                d["lookups"] += 1
                d["refused"] += e.get("result") == "throttled"
            elif e.get("kind") == "rest" and d["blocked_after"] is None:
                d["blocked_after"] = d["lookups"]
        return [{"day": k, **v} for k, v in sorted(out.items())]

    # ---------- health (used by the auto-slowdown) ----------
    def health(self, window: int = 20):
        last = [e for e in self.recent if e.get("kind") not in ("slowdown", "rest")][-window:]
        if not last:
            return {"state": "idle", "fail_rate": 0.0, "n": 0}
        fails = sum(1 for e in last if e.get("result") in ("fail", "throttled"))
        rate = fails / len(last)
        throttled = any(e.get("result") == "throttled" or e.get("status") == 429 for e in last[-5:])
        state = "throttled" if (throttled or rate >= 0.5) else "strained" if rate >= 0.2 else "healthy"
        return {"state": state, "fail_rate": round(rate, 3), "n": len(last)}

    # ---------- report ----------
    def summary(self, jobs=None):
        now = time.time()
        lt = time.localtime(now)
        midnight = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        periods = {"today": midnight, "week": now - 7 * 86400, "all": 0}
        sh = {k: Counter() for k in periods}
        sp = {k: Counter() for k in periods}
        mem = {k: Counter() for k in periods}
        hourly = [Counter() for _ in range(24)]
        lat = deque(maxlen=50)
        first = None
        slowdowns = 0
        rests_today = 0
        for e in self._iter():
            t = e.get("t", 0)
            first = t if first is None else min(first, t)
            if e.get("svc") == "shazam":
                if e.get("kind") == "rest":
                    if t >= midnight:
                        rests_today += 1
                    continue
                if e.get("kind") == "slowdown":
                    if t >= midnight:
                        slowdowns += 1
                    continue
                r = e.get("result", "fail")
                if r == "throttled":
                    for k, since in periods.items():
                        if t >= since:
                            sh[k]["throttled"] += 1
                    age_h = int((now - t) // 3600)
                    if 0 <= age_h < 24:
                        hourly[23 - age_h]["throttled"] += 1
                    continue
                for k, since in periods.items():
                    if t >= since:
                        sh[k][r] += 1
                        sh[k]["total"] += 1
                age_h = int((now - t) // 3600)
                if 0 <= age_h < 24:
                    hourly[23 - age_h][r] += 1
                if e.get("ms") is not None and r != "fail":
                    lat.append(e["ms"])
            elif e.get("svc") == "memory":
                for k, since in periods.items():
                    if t >= since:
                        mem[k][e.get("result", "miss")] += 1
            elif e.get("svc") == "spotify":
                for k, since in periods.items():
                    if t >= since:
                        sp[k]["total"] += 1
                        st = e.get("status", 0)
                        if st == 429:
                            sp[k]["rate_limited"] += 1
                        elif st >= 400 or st == 0:
                            sp[k]["errors"] += 1
        ten_min = [e for e in self.recent if e.get("kind") not in ("slowdown", "rest") and e.get("t", 0) >= now - 600]
        pace = round(len(ten_min) / 10, 1) if ten_min else 0.0
        hours = []
        for i, c in enumerate(hourly):
            label_t = time.localtime(now - (23 - i) * 3600)
            hours.append({"hour": time.strftime("%-I%p", label_t).lower(), "match": c["match"],
                          "nomatch": c["nomatch"], "fail": c["fail"], "throttled": c["throttled"]})
        return {
            "shazam": {k: dict(v) for k, v in sh.items()},
            "spotify": {k: dict(v) for k, v in sp.items()},
            "memory": {k: dict(v) for k, v in mem.items()},
            "hourly": hours,
            "avg_ms": round(sum(lat) / len(lat)) if lat else None,
            "pace_per_min": pace,
            "health": self.health(),
            "slowdowns_today": slowdowns,
            "rests_today": rests_today,
            "tracking_since": first,
        }
