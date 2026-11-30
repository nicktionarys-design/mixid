"""
MixID core: shared by the app (server.py) and the Terminal tool (mixid.py).

A Job is one mix. Its state lives in sessions/<id>/state.json and is saved after
every sample, so a job can be paused, the app quit, and picked up later exactly
where it stopped.
"""

import asyncio
import collections
import csv
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
import safeio


# ---------- locations ----------

def _default_home() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MixID"
    return Path.home() / ".local" / "share" / "mixid"


HOME = Path(os.environ.get("MIXID_HOME", _default_home()))
SESSIONS = HOME / "sessions"
OUT_DIR = Path(os.environ.get("MIXID_OUT", Path.home() / "Music" / "MixID Tracklists"))


# ---------- small helpers ----------

def fmt_ts(seconds: float) -> str:
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_dur(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    m = seconds // 60
    if m < 60:
        return f"{m} min"
    return f"{m // 60} hr {m % 60} min"


def safe_name(s: str) -> str:
    s = re.sub(r"[^\w\-. ()&]+", "", s).strip()
    return (s or "mix")[:80]


def is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s.strip()))


def need(tool: str):
    if shutil.which(tool) is None:
        raise RuntimeError(f"'{tool}' is not installed (brew install {tool})")


async def run_cmd(*args) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"{args[0]} failed: {err.decode(errors='ignore').strip()[-300:]}")
    return out.decode(errors="ignore")


async def probe_duration(path: str) -> float:
    need("ffprobe")
    out = await run_cmd("ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=noprint_wrappers=1:nokey=1", path)
    return float(out.strip())


async def cut_sample(src: str, start: float, length: float, dest: Path):
    need("ffmpeg")
    await run_cmd("ffmpeg", "-y", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", f"{length:.2f}",
                  "-i", src, "-ac", "1", "-ar", "44100", str(dest))


# ---------- recognizers ----------

class ShazamResting(Exception):
    """Raised instead of waiting when Shazam is resting and the caller can set the check aside."""


class Throttled(Exception):
    """The recognizer answered 429: slow down and try this sample again later."""
    status = 429


class ShazamEngine:
    name = "shazam"

    def __init__(self):
        from shazamio import Shazam
        # ShazamIO's default client silently retries a throttled request up to 20 times with
        # waits of up to 60s, which hides throttling and keeps hammering Shazam. MixID makes
        # one attempt (plus one quick retry on a server hiccup) and handles pacing itself.
        try:
            from shazamio import HTTPClient
            from aiohttp_retry import ExponentialRetry
            client = HTTPClient(retry_options=ExponentialRetry(attempts=2, start_timeout=0.5, max_timeout=2,
                                                               statuses={500, 502, 503, 504}))
            self.shazam = Shazam(http_client=client)
            self.client = client
            self.hidden_retries = False
        except (ImportError, TypeError):
            self.shazam = Shazam()
            self.hidden_retries = True

    async def close(self):
        for obj in (getattr(self, "client", None), self.shazam):
            fn = getattr(obj, "close", None)
            if fn:
                try:
                    await fn()
                except Exception:
                    pass

    async def identify(self, wav: Path):
        fn = getattr(self.shazam, "recognize", None) or getattr(self.shazam, "recognize_song")
        try:
            res = await fn(str(wav))
        except Exception as e:
            if type(e).__name__ == "RateLimited" or "rate limited" in str(e).lower():
                raise Throttled(str(e)) from e
            raise
        track = (res or {}).get("track")
        if not track:
            return None
        out = {"title": track.get("title", "").strip(),
               "artist": track.get("subtitle", "").strip(),
               "link": track.get("url", "")}
        try:                                    # where in the song the clip is (seconds): lets the planner predict the song's end
            off = float((res.get("matches") or [{}])[0].get("offset"))
            if 0 <= off < 1800:
                out["pos"] = round(off, 1)
        except (TypeError, ValueError):
            pass
        return out


class AudDEngine:
    name = "audd"

    def __init__(self, token: str):
        if not token:
            raise RuntimeError("AudD needs an API token")
        import requests
        self.requests, self.token = requests, token

    async def identify(self, wav: Path):
        def call():
            with open(wav, "rb") as f:
                r = self.requests.post("https://api.audd.io/", timeout=60, files={"file": f},
                                       data={"api_token": self.token, "return": "spotify"})
            return r.json()
        res = await asyncio.to_thread(call)
        if res.get("status") != "success":
            raise RuntimeError(res.get("error", {}).get("error_message", "AudD error"))
        r = res.get("result")
        if not r:
            return None
        link = ((r.get("spotify") or {}).get("external_urls") or {}).get("spotify", "") or r.get("song_link", "")
        return {"title": r.get("title", "").strip(), "artist": r.get("artist", "").strip(), "link": link}


def make_engine(name="shazam", token=""):
    return AudDEngine(token) if name == "audd" else ShazamEngine()


from usage import Usage

USAGE = Usage(HOME / "usage.jsonl")
MAX_GAP = 15.0           # slowest pace auto pace will go to (seconds between lookups)
MIN_GAP = 0.6            # fastest pace auto pace will go to
THROTTLE_FLOOR = 0.6     # after a 429, never faster than this
NO_SPEEDUP_S = 60.0      # after a 429, hold off speeding up for this long
COOLDOWN_MAX_S = 10.0    # after a 429, pause new lookups for up to this long
BACKOFF = 1.4            # on a 429, multiply the gap by this
SPEEDUP = 0.9            # after a clean run, multiply the gap by this
CLEAN_RUN = 10           # clean lookups needed before speeding up
REST_START_S = 600.0     # Shazam penalty: first rest is 10 minutes...
REST_MAX_S = 3600.0      # ...doubling up to an hour if the test check is still refused
PENALTY_429S = 6         # this many 429s within PENALTY_WINDOW_S means "penalty", not "too fast"
PENALTY_WINDOW_S = 300.0
PROBE_TIMEOUT_S = 120.0  # if the test check vanishes (paused/cancelled), allow another
WARMUP_GAP = 20.0        # after any pause (rest, daily budget, recent block at launch): one lookup per this many seconds at first
WARMUP_HOLD = 15         # clean lookups at the slow pace before easing up
WARMUP_STEP = 8          # then halve the gap after each run of this many clean lookups
RESUME_GAP = 3.0         # after a rest, restart at this pace and let auto pace take it from there
SAFE_MARGIN = 1.3        # after a penalty, never go faster than 1.3x the pace that caused it


class RateLimiter:
    """One limiter shared by every job, so running several mixes at once never hits
    Shazam faster than one lookup per `gap` seconds overall.

    Auto pace (when `auto`):
      - throttled (429): double the gap right away, pause briefly, and don't speed
        up again for 10 minutes
      - other failures piling up: double the gap
      - a run of clean lookups: shorten the gap by 15%, down to MIN_GAP
    """

    def __init__(self, gap: float = 1.5, auto=True):
        self.base = gap
        self.gap = gap
        self.auto = auto
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._clean = 0
        self._since_change = 0
        self._no_speedup_until = 0.0
        self._cooldown_until = 0.0
        self.note = ""
        # penalty rests
        self._recent429 = collections.deque()
        self.rest_until = 0.0          # monotonic
        self.rest_until_wall = 0.0     # for display
        self.rest_len = REST_START_S
        self.rests = 0
        self._probe = None             # None | "due" | "out"
        self.floor = 0.0               # learned: fastest pace that hasn't caused a penalty
        # adjustable (Usage page): whether to rest at all, how long, and how many refusals trigger it
        self.rest_enabled = True
        self.rest_start = REST_START_S
        self.rest_max = REST_MAX_S
        self.penalty_429s = PENALTY_429S
        self._episode_gap = None
        self._probe_at = 0.0
        # daily budget: stop just short of the point where Shazam starts blocking for the day
        self.budget_enabled = True
        self.budget = 1300              # successful lookups per rolling 24 hours
        # Shazam lets about this many lookups through per rolling minute (learned from the log, see limits.py)
        self.cap_enabled = True
        self.per_min = 3
        self.window = 60.0
        self._win = collections.deque()
        self._ok24 = None               # deque of successful lookup times in the last 24 h (loaded lazily)
        self.pushed_day = ""            # "YYYY-MM-DD" when you chose to go past today's budget
        self._day = ""
        self._used = 0
        # slow restart after a pause, so the backlog doesn't all hit Shazam at once
        self.warmup_enabled = True
        self.warmup_gap = WARMUP_GAP
        self._warm = None               # None, or {"gap": s, "clean": n, "held": bool}
        self._was_blocked = False
        self._checked_launch = False

    def _today(self):
        return time.strftime("%Y-%m-%d")

    def _load24(self):
        if self._ok24 is None:
            cut = time.time() - 86400
            try:
                self._ok24 = collections.deque(sorted(e["t"] for e in USAGE._iter() if e.get("svc") == "shazam"
                                                      and e.get("result") in ("match", "nomatch") and e.get("t", 0) >= cut))
            except Exception:
                self._ok24 = collections.deque()
        cut = time.time() - 86400
        while self._ok24 and self._ok24[0] < cut:
            self._ok24.popleft()
        return self._ok24

    def used_today(self):
        """Successful lookups in the last 24 hours (Shazam's daily limit is rolling, not a midnight reset)."""
        return len(self._load24())

    def frees_at(self):
        """When the rolling count drops back under the budget."""
        q = self._load24()
        over = len(q) - self.budget
        return (q[over] + 86400) if over >= 0 and over < len(q) else time.time()

    def min_gap(self):
        return self.window / self.per_min if self.cap_enabled and self.per_min else 0.0

    def over_budget(self):
        return (self.budget_enabled and self.budget > 0 and self.pushed_day != self._today()
                and self.used_today() >= self.budget)

    def budget_state(self):
        q = self._load24()
        used = len(q)
        now = time.time()
        last_h = sum(1 for t in q if t >= now - 3600)
        return {"enabled": self.budget_enabled, "budget": self.budget, "used": used, "rolling": True,
                "over": self.over_budget(), "pushed": self.pushed_day == self._today(),
                "resets_at": self.frees_at() if self.over_budget() else now + 86400, "pace_per_hour": last_h,
                "per_min": self.per_min if self.cap_enabled else None}

    def configure_budget(self, enabled=None, budget=None, push=None):
        if enabled is not None:
            self.budget_enabled = bool(enabled)
        if budget:
            self.budget = max(50, int(budget))
        if push is not None:
            self.pushed_day = self._today() if push else ""
            if push and self.note.startswith("Daily Shazam budget"):
                self.note = ""

    def start_warmup(self, why):
        if not self.warmup_enabled:
            return
        self._warm = {"gap": float(self.warmup_gap), "clean": 0, "held": False}
        self.note = (f"Easing back in after {why}: one lookup every {int(self.warmup_gap)} s, "
                     "speeding up as Shazam keeps answering.")
        USAGE.log("shazam", kind="warmup", why=why, gap=self.warmup_gap)

    def warm_gap(self):
        return self._warm["gap"] if self._warm else 0.0

    def _warm_report(self, ok, status):
        w = self._warm
        if not w:
            return
        if status == 429:                       # refused while easing in: back to the slowest pace
            w.update(gap=float(self.warmup_gap), clean=0, held=False)
            self.note = f"Shazam refused during the slow restart. Back to one lookup every {int(self.warmup_gap)} s."
            return
        if not ok:
            return
        w["clean"] += 1
        need = WARMUP_HOLD if not w["held"] else WARMUP_STEP
        if w["clean"] >= need:
            w["clean"], w["held"] = 0, True
            w["gap"] = round(w["gap"] / 2, 2)
            normal = max(RESUME_GAP, self.floor, self.gap)
            if w["gap"] <= normal:
                self._warm = None
                self.gap = max(self.gap, RESUME_GAP, self.floor)
                self._no_speedup_until = time.monotonic() + NO_SPEEDUP_S
                self.note = f"Slow restart done. Back to {self.gap:.1f}s between lookups."
            else:
                self.note = f"Easing back in: one lookup every {w['gap']:.0f} s."

    def _launch_check(self):
        """On the first lookup after the app opens: if Shazam blocked us in the last 24 hours, start slowly."""
        self._checked_launch = True
        try:
            cut = time.time() - 86400
            recent = sum(1 for e in USAGE._iter() if e.get("svc") == "shazam" and "result" in e and e.get("t", 0) >= cut)
            if self.budget_enabled and recent >= self.budget:
                self.start_warmup("yesterday's daily budget")
                return
            for e in USAGE._iter():
                if e.get("svc") == "shazam" and e.get("t", 0) >= cut and (e.get("kind") == "rest" or e.get("status") == 429
                                                                             or e.get("result") == "throttled"):
                    self.start_warmup("a recent Shazam block")
                    return
        except Exception:
            pass

    def configure_rests(self, enabled=None, start_s=None, max_s=None, trigger=None):
        if enabled is not None:
            self.rest_enabled = bool(enabled)
            if not self.rest_enabled:
                self.end_rest(probe=False)
        if start_s:
            self.rest_start = float(start_s)
            self.rest_len = min(max(self.rest_len, self.rest_start), self.rest_max)
            if self.rest_len > self.rest_start and not self.resting():
                self.rest_len = self.rest_start
        if max_s:
            self.rest_max = max(float(max_s), self.rest_start)
            self.rest_len = min(self.rest_len, self.rest_max)
        if trigger:
            self.penalty_429s = int(trigger)

    def end_rest(self, probe=True):
        """Cut the current rest short. With probe, one test check goes first, as after a normal rest."""
        if self.resting() or self._probe:
            self.rest_until = 0.0
            self._probe = "due" if probe else None
            self.note = "Rest ended early. Testing Shazam with one check..." if probe else ""

    def resting(self):
        return time.monotonic() < self.rest_until

    def blocked(self):
        """True while Shazam can't be asked: resting, waiting on the one test check, or out of today's budget."""
        return self.resting() or self._probe == "out" or self.over_budget()

    def state(self):
        return {"gap": self.gap, "base": self.base, "note": self.note, "auto": self.auto, "budget": self.budget_state(),
                "resting": self.resting(), "rest_until": self.rest_until_wall if self.resting() else None,
                "probing": self._probe in ("due", "out") and not self.resting(), "rests": self.rests,
                "floor": self.floor or None, "rest_enabled": self.rest_enabled,
                "rest_start": self.rest_start, "rest_max": self.rest_max, "rest_trigger": self.penalty_429s,
                "next_rest": self.rest_len, "warmup_enabled": self.warmup_enabled, "warmup_gap": self.warmup_gap,
                "warming": self.warm_gap() or None}

    def _enter_rest(self, now, why):
        self.rest_until = now + self.rest_len
        self.rest_until_wall = time.time() + self.rest_len
        self.rests += 1
        self._probe = "due"
        if self._episode_gap:
            self.floor = max(self.floor, round(self._episode_gap * SAFE_MARGIN, 2))
        self._episode_gap = None
        mins = int(round(self.rest_len / 60))
        self.note = f"Shazam's limit reached ({why}). Resting {mins} min, then testing with one check."
        USAGE.log("shazam", kind="rest", seconds=self.rest_len, why=why)
        self.rest_len = min(self.rest_max, self.rest_len * 2)
        self._recent429.clear()

    def set_base(self, gap: float):
        self.base = gap
        if not self.auto:
            self.gap = gap
        else:
            self.gap = max(self.gap, MIN_GAP) if self.gap < gap else self.gap

    def report(self, ok: bool, status=None):
        now = time.monotonic()
        if ok:
            self._load24().append(time.time())
        if self._warm and self._probe != "out":
            self._warm_report(ok, status)
        # --- penalty handling (always on) ---
        if self._probe == "out":
            if status == 429:
                if self.rest_enabled:
                    self._enter_rest(now, "test check refused")
                else:
                    self._probe = None
                return
            if ok:
                self._probe = None
                self.gap = max(RESUME_GAP, self.floor, self.base if not self.auto else 0)
                self._no_speedup_until = now + NO_SPEEDUP_S
                self._clean = 0
                self.note = f"Shazam is answering again. Resuming at {self.gap:.1f}s between lookups."
                self.start_warmup("the rest")
                return
            self._probe = "due"          # inconclusive (network error): test again
            return
        if status == 429:
            if not self._recent429:
                self._episode_gap = self.gap          # the pace that first got refused
            self._recent429.append(now)
            while self._recent429 and now - self._recent429[0] > PENALTY_WINDOW_S:
                self._recent429.popleft()
            at_slowest = self.gap >= MAX_GAP - 1e-6
            if self.rest_enabled and (len(self._recent429) >= self.penalty_429s
                                      or (at_slowest and len(self._recent429) >= min(3, self.penalty_429s))):
                self._enter_rest(now, "still refusing at the slowest pace" if at_slowest else "repeated refusals")
                return
            self._cooldown_until = max(self._cooldown_until, now + min(COOLDOWN_MAX_S, 2 * self.gap))
        if ok:
            self._clean_total = getattr(self, "_clean_total", 0) + 1
            if self._clean_total >= 30 and self.rest_len > self.rest_start:
                self.rest_len = self.rest_start   # a long clean stretch resets the rest length
        else:
            self._clean_total = 0
        if not self.auto or self._warm:
            return
        self._since_change += 1
        self._clean = self._clean + 1 if ok else 0
        if status == 429:
            self._no_speedup_until = now + NO_SPEEDUP_S
            if self._since_change >= 2 and self.gap < MAX_GAP:
                old, self.gap = self.gap, min(MAX_GAP, max(round(self.gap * BACKOFF, 3), THROTTLE_FLOOR))
                self._since_change = 0
                self.note = f"Shazam is throttling: slowed to {self.gap:.1f}s between lookups"
                USAGE.log("shazam", kind="slowdown", **{"from": old, "to": self.gap, "reason": "429"})
            return
        h = USAGE.health()
        if not ok and h["state"] != "healthy" and h["n"] >= 10 and self._since_change >= 5 and self.gap < MAX_GAP:
            old, self.gap = self.gap, min(MAX_GAP, max(self.gap * 2, self.base * 2))
            self._since_change = 0
            self.note = f"Slowed to {self.gap:.1f}s between lookups ({h['state']}, {int(h['fail_rate'] * 100)}% failing)"
            USAGE.log("shazam", kind="slowdown", **{"from": old, "to": self.gap, "reason": h["state"]})
        elif ok and self._clean >= CLEAN_RUN and now >= self._no_speedup_until and self.gap > max(MIN_GAP, self.floor):
            new = max(MIN_GAP, self.floor, round(self.gap * SPEEDUP, 3))
            if new >= self.gap:
                return
            self.gap = new
            self._clean = 0
            self._since_change = 0
            self.note = f"Pace adjusted: {self.gap:.1f}s between lookups"

    async def wait(self, bail=False):
        if not self._checked_launch:
            self._launch_check()
        while True:
            if self.over_budget():
                self._was_blocked = True
                self.note = (f"Daily Shazam budget reached ({self.budget:,} lookups). Song memory keeps going; "
                             "Shazam picks up as older lookups roll out of the last 24 hours, or push past it in Settings.")
                if bail:
                    raise ShazamResting()
                await asyncio.sleep(5)
                continue
            if self._was_blocked:                 # budget over -> new day or pushed past
                self._was_blocked = False
                self.start_warmup("the daily budget pause")
            now = time.monotonic()
            if now < self.rest_until:
                if bail:
                    raise ShazamResting()
                await asyncio.sleep(min(self.rest_until - now, 2.0))
                continue
            if self._probe == "due":
                self._probe, self._probe_at = "out", now      # this caller is the single test check
                self._last = now
                self.note = "Rest over. Testing Shazam with one check..."
                return
            if self._probe == "out":
                if now - self._probe_at > PROBE_TIMEOUT_S:
                    self._probe = "due"
                    continue
                if bail:
                    raise ShazamResting()
                await asyncio.sleep(0.5)                      # everyone else waits for the test result
                continue
            break
        async with self._lock:
            now = time.monotonic()
            delay = max(self._last + max(self.gap, self.warm_gap(), self.min_gap()) - now, self._cooldown_until - now)
            if self.cap_enabled and self.per_min:
                while self._win and self._win[0] < now - self.window:
                    self._win.popleft()
                if len(self._win) >= self.per_min:            # never ask for one more than Shazam allows per minute
                    delay = max(delay, self._win[0] + self.window + 0.5 * self.window / 60 - now)
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()
            self._win.append(self._last)


def _status_of(e):
    st = getattr(e, "status", None) or getattr(e, "status_code", None)
    if isinstance(st, int):
        return st
    import re as _re
    m = _re.search(r"\b(429|403|5\d\d)\b", str(e))
    return int(m.group(1)) if m else None


async def identify_with_retry(engine, wav: Path, tries: int = 3, limiter=None, job_id="", on_state=None,
                              defer_on_rest=False):
    """Returns (match_or_None, ok). ok=False means the lookup itself failed.
    A throttled lookup (429) waits for the limiter to back off and tries again
    (up to 8 times) instead of being recorded as a miss. Every attempt is logged."""
    errors = throttles = 0
    while True:
        t0 = time.monotonic()
        try:
            res = await engine.identify(wav)
            ms = int((time.monotonic() - t0) * 1000)
            USAGE.log("shazam", job=job_id, result="match" if res else "nomatch", ms=ms,
                      engine=getattr(engine, "name", ""), throttled_before=throttles)
            if limiter:
                limiter.report(True)
            return res, True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            st = _status_of(e)
            USAGE.log("shazam", job=job_id, result="throttled" if st == 429 else "fail",
                      ms=int((time.monotonic() - t0) * 1000), status=st,
                      err=(type(e).__name__ + ": " + str(e))[:160], engine=getattr(engine, "name", ""))
            if limiter:
                limiter.report(False, st)
            if st == 429:
                throttles += 1
                if throttles >= 60:          # hours of refusals: give up on this one sample
                    return None, False
            else:
                errors += 1
                if errors >= tries:
                    return None, False
                await asyncio.sleep(3 * errors)
            if defer_on_rest and limiter and limiter.blocked():
                raise ShazamResting()
            if on_state:
                on_state("throttled" if st == 429 else "retrying")
            if limiter:
                await limiter.wait(bail=defer_on_rest)
            if on_state:
                on_state("asking")


# ---------- merging samples into a tracklist ----------

def _norm(s: str) -> str:
    s = s.lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", "", s)
    s = re.sub(r"\b(feat|ft)\.?\b.*", "", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def merge(hits, min_hits: int = 1):
    segs = []
    for t, m in sorted(hits, key=lambda h: h[0]):
        if not m:
            continue
        key = (_norm(m["title"]), _norm(m["artist"]))
        via_mem = 1 if m.get("via") == "memory" else 0
        if segs and segs[-1]["key"] == key:
            segs[-1]["hits"] += 1
            segs[-1]["mem"] += via_mem
            segs[-1]["last"] = t
        else:
            segs.append({"key": key, "start": t, "last": t, "hits": 1, "mem": via_mem,
                         **{k: v for k, v in m.items() if k not in ("via", "score", "speed", "keylock")}})
    changed = True
    while changed:  # bridge A, B(single blip), A -> A
        changed = False
        for i in range(1, len(segs) - 1):
            a, b, c = segs[i - 1], segs[i], segs[i + 1]
            if a["key"] == c["key"] and b["hits"] == 1:
                a["hits"] += c["hits"]
                a["mem"] += c["mem"]
                a["last"] = c["last"]
                del segs[i:i + 2]
                changed = True
                break
    out = []
    for s in segs:
        if out and out[-1]["key"] == s["key"]:
            out[-1]["hits"] += s["hits"]
            out[-1]["mem"] += s["mem"]
            out[-1]["last"] = s["last"]
        else:
            out.append(s)
    return [{k: v for k, v in s.items() if k != "key"} for s in out if s["hits"] >= min_hits]


# ---------- playlists & channels ----------

ANALYZER = None     # set by the app: async fn(job) that measures transitions while the audio is still here


def _upload_epoch(info):
    if info.get("timestamp"):
        return float(info["timestamp"])
    d = info.get("upload_date")
    if d and len(d) == 8:
        try:
            return time.mktime(time.strptime(d, "%Y%m%d"))
        except ValueError:
            return None
    return None


def video_id(url: str):
    from urllib.parse import urlparse, parse_qs
    u = urlparse(url.strip())
    if "youtu.be" in u.netloc:
        return u.path.strip("/").split("/")[0] or None
    if "youtube.com" in u.netloc:
        q = parse_qs(u.query)
        if "v" in q:
            return q["v"][0]
        m = re.match(r"^/(shorts|live|embed)/([\w-]{6,})", u.path)
        if m:
            return m.group(2)
    return None


def collection_kind(url: str):
    """'playlist' / 'channel' for YouTube URLs that hold many videos, else None.
    A watch link that also carries &list= counts as the single video."""
    from urllib.parse import urlparse, parse_qs
    u = urlparse(url.strip())
    if not re.search(r"(^|\.)youtube\.com$", u.netloc) or video_id(url):
        return None
    if u.path.rstrip("/") == "/playlist" and "list" in parse_qs(u.query):
        return "playlist"
    if re.match(r"^/(@[^/]+|channel/[^/]+|c/[^/]+|user/[^/]+)(/(videos|streams|featured))?/?$", u.path):
        return "channel"
    return None


async def expand_collection(url: str, limit: int = 200):
    """Returns (title, [(video_url, title), ...]) for a playlist or channel."""
    need("yt-dlp")
    kind = collection_kind(url)
    if kind == "channel" and not re.search(r"/(videos|streams)/?$", url):
        url = url.rstrip("/") + "/videos"
    raw = await run_cmd("yt-dlp", "--flat-playlist", "--playlist-end", str(limit), "-J", url)
    info = json.loads(raw)
    out = []
    for e in info.get("entries") or []:
        vid = e.get("id")
        if not vid or e.get("_type") == "playlist":
            continue
        out.append((f"https://www.youtube.com/watch?v={vid}", e.get("title") or vid))
    return info.get("title") or "Playlist", out


# ---------- song memory ----------

MEMORY_ON = True
MIN_HITS = 1          # 2 = hide songs heard only once (your edited/added songs always stay)
_MEMORY = None
SONG_LENGTH = None       # set by the app: (artist, title) -> seconds or None (from your library or Apple)


def get_memory():
    """The local fingerprint library, or None if numpy isn't available."""
    global _MEMORY
    if _MEMORY is None:
        try:
            import memory as _m
            _MEMORY = _m.Memory(HOME / "memory.sqlite")
        except Exception:
            _MEMORY = False
    return _MEMORY or None


def _memory_lookup(wav: Path):
    mem = get_memory()
    if not mem or not MEMORY_ON:
        return None
    import memory as _m
    try:
        y = _m.decode(wav)
        m, _ = mem.identify(y)
        return m
    except Exception:
        return None


# ---------- the Job ----------

ACTIVE = ("downloading", "scanning")


class Job:
    FIELDS = ["id", "source", "title", "interval", "sample", "engine", "status", "error",
              "audio", "downloaded", "duration", "total", "hits", "fail_count", "created", "updated",
              "finished_early", "mode", "deferred", "schedule", "uploader", "edits", "creator_tracks", "creator_source", "creator_checked", "playlist_url", "mine", "uploaded", "offline"]

    def __init__(self, source: str, interval: float = 15, sample: float = 12, engine: str = "shazam",
                 mode: str = "smart"):
        self.id = uuid.uuid4().hex[:10]
        self.source = source.strip()
        self.title = ""
        self.interval = float(interval)
        self.sample = float(sample)
        self.engine = engine
        self.status = "queued"
        self.error = ""
        self.audio = ""
        self.downloaded = False
        self.duration = 0.0
        self.total = 0
        self.hits = []          # [[offset, match_or_None], ...]
        self.fail_count = 0
        self.created = self.updated = time.time()
        self.finished_early = False
        self.mode = mode if mode in ("smart", "fast", "thorough") else "smart"
        self.edits = {"renamed": {}, "deleted": [], "added": []}   # your fixes, applied on top of what Shazam heard
        self.schedule = "now"         # "now" | "night"
        self.deferred = []            # spots memory couldn't answer while Shazam was resting
        self.uploader = ""
        self.creator_tracks = []      # tracklist the uploader wrote (chapters or description)
        self.creator_source = ""      # "chapters" | "description" | ""
        self.creator_checked = False
        self.playlist_url = ""
        self.mine = False
        self.uploaded = None          # when the mix was posted (epoch), for what's rising
        self.offline = False          # identify with song memory only (your own recordings): no Shazam lookups
        self.analyzing = None         # {"done", "total", "current"} while measuring transitions
        self.analysis_error = ""
        # runtime only
        self.dl_progress = 0.0
        self._done_at = collections.deque(maxlen=25)   # completion times, for pace/ETA
        self.parallel = 2
        self.activity = {}            # offset -> what that in-flight check is doing right now
        self.recent = collections.deque(maxlen=8)
        self.memory_hits = 0
        self.last_check_at = 0.0
        self._limiter = None

    # persistence
    @property
    def dir(self) -> Path:
        return SESSIONS / self.id

    def save(self):
        self.updated = time.time()
        self.dir.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.dir / "state.json", json.dumps({k: getattr(self, k) for k in self.FIELDS}))

    @classmethod
    def load(cls, folder: Path):
        data = json.loads((folder / "state.json").read_text())
        job = cls(data["source"])
        for k in cls.FIELDS:
            if k in data:
                setattr(job, k, data[k])
        return job

    @classmethod
    def load_all(cls):
        jobs = []
        if SESSIONS.exists():
            for d in SESSIONS.iterdir():
                if (d / "state.json").exists():
                    try:
                        jobs.append(cls.load(d))
                    except Exception:
                        pass
        return sorted(jobs, key=lambda j: j.created)

    # derived info
    def offsets(self):
        out, t = [], 0.0
        while t + 5 < self.duration:
            out.append(round(t, 2))
            t += self.interval
        return out

    @staticmethod
    def track_key(t):
        return f"{_norm(t.get('title', ''))}|{_norm(t.get('artist', ''))}"

    def raw_tracks(self, min_hits=1):
        return merge(self.hits, min_hits)

    def tracks(self, min_hits=None, include_deleted=False):
        """MixID's tracklist with your fixes applied. Everything downstream (tracklist,
        comparison, Spotify, Serato, exports) reads from here."""
        ed = self.edits or {}
        renamed, deleted = ed.get("renamed", {}), set(ed.get("deleted", []))
        mh = MIN_HITS if min_hits is None else min_hits
        out = []
        for t in merge(self.hits, 1):
            key = self.track_key(t)
            if t["hits"] < mh and key not in renamed:
                continue
            t = {**t, "key": key, "check": t["hits"] == 1 and len(self.hits) >= 8,
                 "memory": t.get("mem", 0) > 0 and t.get("mem", 0) == t["hits"]}
            if key in renamed:
                t.update(artist=renamed[key]["artist"], title=renamed[key]["title"], edited=True, check=False)
            if key in deleted:
                if not include_deleted:
                    continue
                t["deleted"] = True
            out.append(t)
        for i, a in enumerate(ed.get("added", [])):
            out.append({"start": float(a["start"]), "last": float(a["start"]), "hits": 0, "artist": a["artist"],
                        "title": a["title"], "link": "", "key": f"added:{i}", "added": True})
        return sorted(out, key=lambda t: t["start"])

    def edit(self, action, key="", artist="", title="", start=None):
        ed = self.edits = self.edits or {"renamed": {}, "deleted": [], "added": []}
        ed.setdefault("renamed", {}); ed.setdefault("deleted", []); ed.setdefault("added", [])
        if key.startswith("added:"):
            i = int(key.split(":")[1])
            if action == "delete" and 0 <= i < len(ed["added"]):
                ed["added"].pop(i)
            elif action == "rename" and 0 <= i < len(ed["added"]):
                ed["added"][i].update(artist=artist.strip(), title=title.strip())
        elif action == "rename":
            if not title.strip():
                raise ValueError("Song title can't be empty")
            before = next((t for t in self.tracks() if t["key"] == key), None)
            ed["renamed"][key] = {"artist": artist.strip(), "title": title.strip()}
            mem = get_memory()
            if mem and before:
                from library import song_key
                mem.rename(song_key(before["artist"], before["title"]), song_key(artist, title), artist.strip(), title.strip())
        elif action == "delete":
            before = next((t for t in self.tracks() if t["key"] == key), None)
            if key not in ed["deleted"]:
                ed["deleted"].append(key)
            mem = get_memory()
            if mem and before:                 # a song you removed may have been a wrong ID: don't remember it
                from library import song_key
                mem.forget(song_key(before["artist"], before["title"]))
        elif action == "restore":
            ed["deleted"] = [k for k in ed["deleted"] if k != key]
            ed["renamed"].pop(key, None)
        elif action == "add":
            if not title.strip():
                raise ValueError("Song title can't be empty")
            ed["added"].append({"start": max(0.0, float(start or 0)), "artist": artist.strip(), "title": title.strip()})
        else:
            raise ValueError(f"Unknown edit: {action}")
        self.save()

    def eta(self):
        if self.status != "scanning" or len(self._done_at) < 4:
            return None
        span = self._done_at[-1] - self._done_at[0]
        if span <= 0:
            return None
        per = span / (len(self._done_at) - 1)
        import planner
        rest = 0.0
        if self._limiter is not None and getattr(self._limiter, "resting", lambda: False)():
            rest = max(0.0, self._limiter.rest_until - time.monotonic())
        return per * max(0, planner.estimate_total(self) - len(self.hits)) + rest

    def display_title(self):
        if self.title:
            return self.title
        return "Getting video info..." if is_url(self.source) else Path(self.source).name

    def summary(self):
        done = len(self.hits)
        import planner
        if self.status == "downloading":
            progress = self.dl_progress
        elif self.status == "done":
            progress = 1.0
        elif self.duration:
            progress = planner.coverage(self)
        else:
            progress = 0.0
        if self.duration and self.status != "downloading":
            self.total = len(self.hits) if self.status == "done" else planner.estimate_total(self)
        eta = self.eta()
        return {
            "id": self.id, "source": self.source, "title": self.display_title(),
            "status": self.status, "error": self.error, "interval": self.interval,
            "duration": self.duration, "duration_str": fmt_ts(self.duration) if self.duration else "",
            "done": done, "total": self.total, "progress": round(progress, 4),
            "matched": sum(1 for _, m in self.hits if m), "tracks": len(self.tracks()),
            "to_check": sum(1 for t in self.tracks() if t.get("check")),
            "single_hits": sum(1 for t in self.tracks(min_hits=1) if t["hits"] == 1 and not t.get("edited")),
            "memory_tracks": sum(1 for t in self.tracks() if t.get("memory")),
            "memory_checks": sum(1 for _, m in self.hits if m and m.get("via") == "memory"),
            "edited": bool(self.edits and (self.edits.get("renamed") or self.edits.get("deleted") or self.edits.get("added"))),
            "fail_count": self.fail_count, "eta": eta, "eta_str": fmt_dur(eta) if eta else "",
            "created": self.created, "updated": self.updated, "finished_early": self.finished_early,
            "is_url": is_url(self.source),
            "schedule": self.schedule, "uploader": self.uploader, "mine": bool(self.mine), "offline": bool(self.offline),
            "analyzing": self.analyzing, "analyzed": (self.dir / "analysis.json").exists(),
            "mode": self.mode, "effective_mode": planner.effective_mode(self) if self.duration else self.mode,
            "total_is_estimate": self.status != "done" and (planner.effective_mode(self) != "thorough" if self.duration else True),
            "creator": self._creator_headline(),
            "live": self._live() if self.status == "scanning" else None,
            "timeline": self._timeline() if self.duration else None,
            "playlist_url": self.playlist_url,
        }

    def _live(self):
        lim = self._limiter
        cooldown = 0.0
        if lim is not None:
            cooldown = max(0.0, getattr(lim, "_cooldown_until", 0) - time.monotonic())
        return {
            "checking": [{"t": t, "ts": fmt_ts(t), "state": st} for t, st in sorted(self.activity.items())],
            "recent": [{**r, "ts": fmt_ts(r["t"])} for r in list(self.recent)[:6]],
            "since_last": round(time.time() - self.last_check_at, 1) if self.last_check_at else None,
            "cooldown": round(cooldown, 1),
            "gap": getattr(lim, "gap", None),
            "rest_until": lim.state()["rest_until"] if lim is not None and hasattr(lim, "state") else None,
            "deferred": len(self.deferred), "memory_on": bool(MEMORY_ON and get_memory()),
            "probing": lim.state()["probing"] if lim is not None and hasattr(lim, "state") else False,
            "budget_until": (lim.budget_state()["resets_at"] if lim is not None and hasattr(lim, "over_budget")
                             and lim.over_budget() else None),
        }

    def _timeline(self):
        tracks = self.tracks()
        return {
            "duration": self.duration,
            "songs": [{"s": t["start"], "e": t.get("last", t["start"]), "label": f"{t['artist']} - {t['title']}"}
                      for t in tracks],
            "points": [[round(h[0], 1), 1 if h[1] else 0] for h in self.hits],
            "checking": sorted(self.activity),
        }

    def _creator_headline(self):
        if not is_url(self.source):
            return None
        if not self.creator_checked:
            return {"state": "unchecked"}
        if not self.creator_tracks:
            return {"state": "none"}
        c = self.comparison()
        return {"state": "ok", "listed": c["listed"], "checked": c["checked"], "found": c["found"],
                "pct": c["pct"], "source": self.creator_source}

    # exports
    def tracklist_text(self):
        partial = "" if self.status == "done" else f"  (in progress: {len(self.hits)}/{self.total} samples)"
        lines = [f"{self.display_title()}{partial}", f"Source: {self.source}", ""]
        for n, s in enumerate(self.tracks(), 1):
            lines.append(f"{n:>2}. {fmt_ts(s['start']):>8}  {s['artist']} - {s['title']}")
        return "\n".join(lines) + "\n"

    def tracklist_csv(self):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["#", "timestamp", "seconds", "artist", "title", "samples_matched", "link"])
        for n, s in enumerate(self.tracks(), 1):
            w.writerow([n, fmt_ts(s["start"]), int(s["start"]), s["artist"], s["title"], s["hits"], s["link"]])
        return buf.getvalue()

    def export(self, out_dir: Path = OUT_DIR) -> Path:
        out_dir = Path(out_dir).expanduser()
        out_dir.mkdir(parents=True, exist_ok=True)
        base = out_dir / safe_name(self.display_title())
        Path(f"{base}.txt").write_text(self.tracklist_text())
        Path(f"{base}.csv").write_text(self.tracklist_csv())
        return Path(f"{base}.txt")

    def finish(self, early=False):
        self.status = "done"
        self.finished_early = early
        if self.downloaded and self.audio:
            Path(self.audio).unlink(missing_ok=True)   # free disk space; tracklist is kept
            self.audio = ""
        for f in self.dir.glob("sample*.wav"):
            f.unlink(missing_ok=True)
        self.save()

    # work
    async def fetch_info(self):
        """Title, duration, and the creator's own tracklist (chapters/description)."""
        if not is_url(self.source):
            self.creator_checked = True
            return
        need("yt-dlp")
        try:
            raw = await run_cmd("yt-dlp", "--no-playlist", "--skip-download", "-J", self.source)
            info = json.loads(raw)
        except (RuntimeError, ValueError):
            return
        self.title = info.get("title") or self.title
        self.uploader = info.get("channel") or info.get("uploader") or self.uploader
        self.uploaded = _upload_epoch(info) or self.uploaded
        if info.get("duration") and not self.duration:
            self.duration = float(info["duration"])
            self.total = len(self.offsets())
        from creator import parse_tracklist, tracklist_from_comments
        try:
            self.creator_tracks, self.creator_source = parse_tracklist(
                info.get("description") or "", info.get("chapters"))
        except Exception:
            self.creator_tracks, self.creator_source = [], ""
        if not self.creator_tracks:
            # many uploaders post the tracklist in a pinned comment instead
            try:
                raw = await run_cmd("yt-dlp", "--no-playlist", "--skip-download", "--write-comments",
                                    "--extractor-args", "youtube:max_comments=40,all,0,0;comment_sort=top",
                                    "-J", self.source)
                comments = json.loads(raw).get("comments") or []
                tracks, src = tracklist_from_comments(comments)
                if tracks:
                    self.creator_tracks, self.creator_source = tracks, src
            except (RuntimeError, ValueError):
                pass
        self.creator_checked = True
        self.save()

    async def fetch_uploader(self):
        """Light lookup for older sessions that never recorded the channel name."""
        if not is_url(self.source) or (self.uploader and self.uploaded):
            return
        try:
            info = json.loads(await run_cmd("yt-dlp", "--no-playlist", "--skip-download", "-J", self.source))
            self.uploader = self.uploader or info.get("channel") or info.get("uploader") or "Unknown DJ"
            self.uploaded = _upload_epoch(info) or self.uploaded
            self.title = self.title or info.get("title") or ""
            self.save()
        except (RuntimeError, ValueError):
            pass

    def comparison(self):
        if not self.creator_tracks:
            return None
        from creator import compare
        scanned_to = None
        if self.status != "done":
            scanned_to = max((h[0] for h in self.hits), default=-1)
        return compare(self.creator_tracks, self.tracks(), scanned_to)

    async def _download(self):
        need("yt-dlp")
        await self.fetch_info()
        try:
            await self._download_once()
        except RuntimeError as e:
            import ytdlp
            if not ytdlp.looks_outdated(str(e)):
                raise
            self.error = "Download failed; updating yt-dlp and trying again..."
            self.save()
            res = await ytdlp.updater(HOME).update("download failed")
            self.error = ""
            if not res["ok"]:
                raise RuntimeError(f"{e} (tried updating yt-dlp, but the update failed)")
            await self._download_once()

    async def _download_once(self):
        proc = await asyncio.create_subprocess_exec(
            "yt-dlp", "--no-playlist", "--newline", "-f", "bestaudio/best",
            "-o", str(self.dir / "source.%(ext)s"), self.source,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        tail = collections.deque(maxlen=5)
        try:
            async for raw in proc.stdout:
                line = raw.decode(errors="ignore").strip()
                tail.append(line)
                m = re.search(r"\[download\]\s+([\d.]+)%", line)
                if m:
                    self.dl_progress = float(m.group(1)) / 100
            rc = await proc.wait()
        except asyncio.CancelledError:
            proc.kill()
            raise
        if rc != 0:
            raise RuntimeError("Download failed: " + " | ".join(tail)[-300:])
        files = [f for f in self.dir.glob("source.*")
                 if not f.name.endswith((".part", ".ytdl")) and ".part-" not in f.name]
        if not files:
            raise RuntimeError("Download finished but no audio file was found")
        self.audio = str(files[0])
        self.downloaded = True

    def _learn_sync(self):
        """Fingerprint each song Shazam confirmed in this mix into memory."""
        mem = get_memory()
        if not mem or not self.audio or not Path(self.audio).exists():
            return 0
        import memory as _m
        from library import song_key
        learned = 0
        for t in self.tracks():
            if t.get("added") or t["hits"] - t.get("mem", 0) < 1 or t["hits"] < 2:
                continue                       # only learn from stretches Shazam itself vouched for
            start, end = t["start"], t.get("last", t["start"]) + self.sample
            if end - start < 15:
                continue
            if end - start > _m.LEARN_MAX_S:
                mid = (start + end) / 2
                start, end = mid - _m.LEARN_MAX_S / 2, mid + _m.LEARN_MAX_S / 2
            try:
                y = _m.decode(self.audio, start, end - start)
                if mem.add(song_key(t["artist"], t["title"]), t["artist"], t["title"], t.get("link", ""), y, self.id):
                    learned += 1
            except Exception:
                continue
        mem.mark_learned(self.id)
        return learned

    async def learn(self):
        if not get_memory():
            return 0
        try:
            return await asyncio.to_thread(self._learn_sync)
        except Exception:
            return 0

    async def relearn(self):
        """For mixes finished before memory existed: fetch the audio again (no Shazam), learn, delete it."""
        if not is_url(self.source):
            return 0
        self.dir.mkdir(parents=True, exist_ok=True)
        await self._download_once()
        try:
            return await self.learn()
        finally:
            if self.audio:
                Path(self.audio).unlink(missing_ok=True)
            self.audio, self.downloaded = "", False
            self.save()

    async def _check(self, off, engine, limiter):
        self.dir.mkdir(parents=True, exist_ok=True)
        wav = self.dir / f"sample_{int(off * 100)}.wav"
        try:
            self.activity[off] = "cutting"
            await cut_sample(self.audio, off, min(self.sample, self.duration - off), wav)   # cut before waiting
            if MEMORY_ON and get_memory():
                self.activity[off] = "memory"
                t0 = time.monotonic()
                hit = await asyncio.to_thread(_memory_lookup, wav)
                USAGE.log("memory", job=self.id, result="hit" if hit else "miss", ms=int((time.monotonic() - t0) * 1000))
                if hit:
                    self.memory_hits += 1
                    return hit, True
            if self.offline:
                return None, True                # memory only: a miss is just a miss, Shazam isn't asked
            # with memory on, a rest doesn't stall the scan: set this spot aside for Shazam later
            can_defer = bool(MEMORY_ON and get_memory())
            if can_defer and limiter.blocked():
                return None, "deferred"
            self.activity[off] = "waiting"
            try:
                await limiter.wait(bail=can_defer)
                self.activity[off] = "asking"
                return await identify_with_retry(engine, wav, limiter=limiter, job_id=self.id, defer_on_rest=can_defer,
                                                 on_state=lambda st: self.activity.__setitem__(off, st))
            except ShazamResting:
                return None, "deferred"
        finally:
            self.activity.pop(off, None)
            wav.unlink(missing_ok=True)

    async def _scan(self, engine, limiter, on_hit=None):
        """Ask the planner what to check, keep up to `parallel` checks in flight."""
        import planner
        self._limiter = limiter
        in_flight = {}
        try:
            while True:
                room = self.parallel - len(in_flight)
                if room > 0:
                    cands = []
                    if self.deferred and not limiter.blocked():
                        # Shazam is available again: bring back set-aside spots that still matter
                        self.deferred = [d for d in sorted(self.deferred) if planner.still_needed(self, d)]
                        while self.deferred and len(cands) < room:
                            cands.append(self.deferred.pop(0))
                    if len(cands) < room:
                        cands += planner.candidates(self, pending=list(in_flight) + list(self.deferred),
                                                    k=room - len(cands))
                    for off in cands:
                        in_flight[off] = asyncio.ensure_future(self._check(off, engine, limiter))
                if not in_flight:
                    if self.deferred:                  # only set-aside spots left: wait for Shazam's rest to end
                        await asyncio.sleep(2)
                        continue
                    break
                done, _ = await asyncio.wait(list(in_flight.values()), timeout=2, return_when=asyncio.FIRST_COMPLETED)
                for off in [o for o, t in in_flight.items() if t in done]:
                    match, ok = in_flight.pop(off).result()
                    if ok == "deferred":
                        if off not in self.deferred:
                            self.deferred.append(off)
                        self.save()
                        continue
                    if not ok:
                        self.fail_count += 1
                    if match and match.get("pos") is not None and SONG_LENGTH and not match.get("len"):
                        try:
                            ln = SONG_LENGTH(match["artist"], match["title"])
                            if ln:
                                match["len"] = ln
                        except Exception:
                            pass
                    self.hits.append([off, match])
                    self._done_at.append(time.monotonic())
                    self.last_check_at = time.time()
                    self.recent.appendleft({"t": off, "ok": ok, "memory": bool(match and match.get("via") == "memory"),
                                            "label": f"{match['artist']} - {match['title']}" if match else ""})
                    self.save()
                    if on_hit:
                        on_hit(self, off, match, ok)
        except BaseException:
            for t in in_flight.values():
                t.cancel()
            await asyncio.gather(*in_flight.values(), return_exceptions=True)
            raise

    async def run(self, engine, limiter: RateLimiter, on_hit=None):
        self.error = ""
        try:
            if is_url(self.source) and not self.creator_checked and self.audio and Path(self.audio).exists():
                await self.fetch_info()
            if not self.audio or not Path(self.audio).exists():
                if is_url(self.source):
                    self.status = "downloading"
                    self.dl_progress = 0.0
                    self.save()
                    await self._download()
                else:
                    p = Path(self.source).expanduser()
                    if not p.exists():
                        raise RuntimeError(f"File not found: {p}")
                    self.audio, self.downloaded = str(p), False
                    self.title = self.title or p.stem
                    self.uploaded = self.uploaded or p.stat().st_mtime
            self.duration = await probe_duration(self.audio)
            self.status = "scanning"
            self.save()
            await self._scan(engine, limiter, on_hit)
            await self.learn()
            if ANALYZER:
                try:
                    await ANALYZER(self)
                except Exception:
                    pass
            self.finish()
        except asyncio.CancelledError:
            if self.status in ACTIVE or self.status == "queued":
                self.status = "paused"
            self.save()
            raise
        except Exception as e:
            self.status = "error"
            self.error = str(e) or e.__class__.__name__
            self.save()
