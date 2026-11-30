#!/usr/bin/env python3
"""
MixID app: a small local server + window.
Runs several mixes at once (shared Shazam rate limit), with pause/resume and
saved sessions. Opens in its own window (pywebview) or, as a fallback, the browser.
"""

import argparse
import asyncio
import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from aiohttp import web

import mixid_core as core
from mixid_core import Job, RateLimiter
import safeio

HERE = Path(__file__).resolve().parent
SETTINGS_FILE = core.HOME / "settings.json"
APP_VERSION = "4.3.2"
DEFAULT_SETTINGS = {"hide_single": False, "rest_enabled": True, "rest_start_min": 10, "rest_max_min": 60, "rest_trigger": 6,
                    "memory_enabled": True, "wishlist_hidden": [], "night_start": "23:00", "night_end": "07:00", "max_concurrent": 2, "delay": 1.5, "default_interval": 15, "default_mode": "smart",
                    "spotify_client_id": "",
                    "auto_slowdown": True, "analyze_after_scan": True,
                    "budget_enabled": True, "daily_budget": 1300, "warmup_enabled": True, "warmup_gap": 20, "limits_auto": True, "per_min": 3, "per_min_cap": True, "memory_auto_library": True,
                    "watch_recordings": True, "vocal_detection": True}
PREFERRED_PORT = 8765   # fixed so the Spotify redirect URI never changes


def mac_notify(title, msg):
    if sys.platform == "darwin":
        subprocess.Popen(["osascript", "-e", f'display notification {json.dumps(msg)} with title {json.dumps(title)}'])
        subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])


class Manager:
    def __init__(self, engine_factory=core.make_engine):
        core.SESSIONS.mkdir(parents=True, exist_ok=True)
        self.settings = dict(DEFAULT_SETTINGS)
        if SETTINGS_FILE.exists():
            try:
                self.settings.update(json.loads(SETTINGS_FILE.read_text()))
            except Exception:
                pass
        if not self.settings.get("bookmark_token"):
            import secrets
            self.settings["bookmark_token"] = secrets.token_urlsafe(12)
            self.save_settings_file()
        import ytdlp
        self.updater = ytdlp.updater(core.HOME)
        self.limiter = RateLimiter(self.settings["delay"], auto=bool(self.settings.get("auto_slowdown", True)))
        self.limits = None
        import notify as notify_mod
        self.notify_mod = notify_mod
        for k_, v_ in notify_mod.DEFAULTS.items():
            self.settings.setdefault(k_, v_)
        self.notifier = notify_mod.Notifier(self.settings)
        import bgworker
        self.worker = bgworker.Worker(core.HOME, log=self.crash_note)
        self.health = {}
        self._progress = {}             # job id -> (fingerprint, since) for the stalled-scan watchdog
        import previews as previews_mod
        self.previews = previews_mod.Previews(core.HOME / "itunes.json")
        self.settings.setdefault("learn_previews", True)
        core.SONG_LENGTH = self.song_length
        self.apply_rest_settings()
        try:
            core.USAGE.prune()
        except Exception:
            pass
        self.learn_limits()                 # learn Shazam's limits before the first lookup
        self.engine_factory = engine_factory
        self._engine = None
        self.jobs = {}
        self.tasks = {}
        self._caff = None
        self.port = PREFERRED_PORT
        core.MEMORY_ON = bool(self.settings.get("memory_enabled", True))
        core.MIN_HITS = 2 if self.settings.get("hide_single") else 1
        self.mem_task = None          # {"kind", "done", "total", "current", "learned"} while teaching memory
        import serato
        self.serato = serato
        self.library = serato.Library()
        import library as lib_mod
        self.lib_mod = lib_mod
        self.ownership = lib_mod.Ownership(self.library)
        import insights
        self.insights = insights
        self.songinfo = insights.SongInfo(self.library)
        import sets as sets_mod
        import transitions as trans_mod
        self.sets_mod, self.trans_mod = sets_mod, trans_mod
        self.sets = sets_mod.SetStore(core.HOME / "my_sets.json")
        self.tags = trans_mod.TagStore(core.HOME / "transition_tags.json")
        self.preview_dir = core.HOME / "previews"
        import finder as finder_mod
        self.finder_mod = finder_mod
        self.catalog = finder_mod.Catalog(self.library)
        self.practice = finder_mod.Practice(core.HOME / "practice.json")
        import energy as energy_mod
        import hotcues as hotcues_mod
        self.energy = energy_mod.EnergyStore(core.HOME / "energy.json")
        self.cuecache = hotcues_mod.CueCache(core.HOME / "hotcues.json")
        self.hotcues_mod = hotcues_mod
        self._energy_cache = (None, {})
        import vocals as vocals_mod
        self.vocals_mod = vocals_mod
        self.vox = vocals_mod.VocalStore(core.HOME / "vocals.json", core.HOME)
        import phrases as phrases_mod
        self.phrases_mod = phrases_mod
        self.phr = phrases_mod.PhraseStore(core.HOME / "phrases.json")
        self.vox.compute = self._vocals_job
        self.phr.compute = lambda s_: self.worker.call("phrases", {"path": s_["path"], "bpm": s_.get("bpm")}, timeout=240)
        self.energy.compute = lambda s_: self.worker.call("energy", {"path": s_["path"], "length": s_.get("length")}, timeout=240)
        self.cue_batches = {}
        try:
            self.cue_batches = json.loads((core.HOME / "cue_backups.json").read_text())
        except (OSError, ValueError):
            pass
        self.recordings = {}
        try:
            self.recordings = json.loads((core.HOME / "recordings.json").read_text())
        except (OSError, ValueError):
            pass
        self.analysis_tasks = {}
        self.learn_all = None
        self._analysis_cache = {}
        core.ANALYZER = self._analyze_after_scan
        try:   # keep the clip cache small
            clips = sorted(self.preview_dir.glob("*.m4a"), key=lambda p: p.stat().st_mtime)
            for c in clips[:-150]:
                c.unlink(missing_ok=True)
        except OSError:
            pass
        self._spotify = None
        for job in Job.load_all():
            if job.status in core.ACTIVE and job.schedule == "night":
                job.status = "scheduled"
                job.save()
            if job.status in core.ACTIVE:      # app was closed mid-run
                job.status = "paused"
                job.save()
            self.jobs[job.id] = job

    @property
    def engine(self):
        if self._engine is None:
            self._engine = self.engine_factory()
        return self._engine

    # ---- spotify ----
    @property
    def redirect_uri(self):
        return f"http://127.0.0.1:{self.port}/spotify/callback"

    @property
    def spotify(self):
        cid = self.settings.get("spotify_client_id", "").strip()
        if not cid:
            return None
        if self._spotify is None or self._spotify.client_id != cid or self._spotify.redirect_uri != self.redirect_uri:
            from spotify import Spotify
            self._spotify = Spotify(core.HOME / "spotify_tokens.json", cid, self.redirect_uri)
        return self._spotify

    def spotify_state(self):
        sp = self.spotify
        return {"client_id_set": bool(sp), "connected": bool(sp and sp.connected),
                "redirect_uri": self.redirect_uri, "port_ok": self.port == PREFERRED_PORT}

    # ---------- stability ----------
    def _vocals_job(self, s_):
        try:
            return self.worker.call("vocals", {"path": s_["path"]}, timeout=900)
        except TimeoutError:
            self._vox_timeouts = getattr(self, "_vox_timeouts", 0) + 1
            if self._vox_timeouts >= 2 and self.worker.engine == "mlx" and not self.worker.no_mlx:
                self.worker.no_mlx = True           # the GPU path keeps hanging: switch to the CPU model
                self.crash_note("vocal measuring hung twice on the GPU; switched to the CPU model for this session")
            raise

    def crash_note(self, msg, exc=None):
        """Append to crash.log (kept small); the diagnostics include its tail."""
        import traceback
        try:
            p_ = core.HOME / "crash.log"
            if p_.exists() and p_.stat().st_size > 400_000:
                p_.write_text(p_.read_text(errors="ignore")[-200_000:])
            tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)) if exc else ""
            with open(p_, "a") as f:
                f.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n{tb}")
        except Exception:
            pass

    def self_check(self, repair=True):
        """Startup health check: tools, packages, disk, models. Repairs what it safely can."""
        import importlib
        import sys as _sys
        out = {}
        out["ffmpeg"] = bool(shutil.which("ffmpeg"))
        out["yt-dlp"] = bool(shutil.which("yt-dlp")) or importlib.util.find_spec("yt_dlp") is not None
        missing = [m for m in ("shazamio", "aiohttp", "numpy", "mutagen") if importlib.util.find_spec(m) is None]
        if missing and repair:
            pipname = {"shazamio": "shazamio", "aiohttp": "aiohttp", "numpy": "numpy", "mutagen": "mutagen"}
            subprocess.run([_sys.executable, "-m", "pip", "install", "-q"] + [pipname[m] for m in missing],
                           capture_output=True, timeout=900)
            importlib.invalidate_caches()
            missing = [m for m in missing if importlib.util.find_spec(m) is None]
        out["packages_missing"] = missing
        try:
            free = shutil.disk_usage(core.HOME).free
            out["disk_free_gb"] = round(free / 1e9, 1)
        except OSError:
            out["disk_free_gb"] = None
        try:
            t_ = core.HOME / ".write_test"
            t_.write_text("ok")
            t_.unlink()
            out["writable"] = True
        except OSError:
            out["writable"] = False
        m_ = core.HOME / "models" / "UVR-MDX-NET-Voc_FT.onnx"
        if m_.exists() and m_.stat().st_size < 50_000_000:          # half-downloaded model: delete so it re-downloads
            m_.unlink()
            out["model_repaired"] = True
        try:
            out["worker"] = self.worker.call("ping", {}, timeout=60) == "pong"
        except Exception as e:
            out["worker"] = False
            self.crash_note("background worker failed its startup check", e)
        problems = []
        if not out["ffmpeg"]:
            problems.append("ffmpeg is missing (needed to read audio). Run the MixID setup again.")
        if not out["yt-dlp"]:
            problems.append("yt-dlp is missing (needed to download mixes). Run the MixID setup again.")
        if missing:
            problems.append("Missing Python packages: " + ", ".join(missing))
        if out["disk_free_gb"] is not None and out["disk_free_gb"] < 2:
            problems.append(f"Only {out['disk_free_gb']} GB free on disk. Scans download audio; free up some space.")
        if not out["writable"]:
            problems.append("MixID can't write to its data folder.")
        if not out["worker"]:
            problems.append("The background worker didn't start; vocal, phrase and energy measuring are paused.")
        out["problems"] = problems
        out["at"] = time.time()
        self.health = out
        return out

    def watchdog_check(self):
        """Restart a scan that has made no progress for 15 minutes while nothing should be holding it."""
        lim = self.limiter
        held = lim.over_budget() or lim.resting()
        now = time.time()
        stuck = []
        for jid, task in list(self.tasks.items()):
            j = self.jobs.get(jid)
            if not j or j.status not in ("scanning", "downloading") or task.done():
                self._progress.pop(jid, None)
                continue
            sm = j.summary()
            fp_ = (j.status, round(sm.get("progress") or 0, 4), len(j.hits), sm.get("done"))
            prev = self._progress.get(jid)
            if not prev or prev[0] != fp_ or held:
                self._progress[jid] = (fp_, now)
                continue
            if now - prev[1] > 15 * 60:
                stuck.append(jid)
                self._progress.pop(jid, None)
        return stuck

    async def restart_stuck(self, jid):
        j = self.jobs.get(jid)
        self.crash_note(f"watchdog: '{j.display_title()[:60] if j else jid}' made no progress for 15 minutes; restarting it")
        await self._halt(jid)
        if j and j.status in ("scanning", "downloading"):
            j.status = "queued"
            j.save()
        self.pump()

    async def stability_loop(self):
        await asyncio.to_thread(self.self_check)
        last_maint = self.settings.get("_mem_maint", 0)
        while True:
            await asyncio.sleep(60)
            try:
                for jid in self.watchdog_check():
                    await self.restart_stuck(jid)
                mem = core.get_memory()
                if mem and time.time() - last_maint > 7 * 86400 and not self.running():
                    await asyncio.to_thread(mem.maintain)
                    last_maint = self.settings["_mem_maint"] = time.time()
                    self.save_settings_file()
            except Exception as e:
                self.crash_note("stability loop", e)

    # ---------- previews ----------
    def song_length(self, artist, title):
        from library import song_key
        k = song_key(artist, title)
        try:
            s_ = self.catalog.load().songs.get(k)
            if s_ and s_.get("length"):
                return s_["length"]
        except Exception:
            pass
        return self.previews.length(k)

    def preview_targets(self):
        """Songs the creators listed for mixes that are waiting or scanning, earliest-queued mix first."""
        from library import song_key
        out, seen = [], set()
        mem = core.get_memory()
        if not mem:
            return []
        jobs = [j for j in self.jobs.values() if j.status in core.ACTIVE or j.status in ("queued", "scheduled", "paused")]
        jobs.sort(key=lambda j: (j.status not in core.ACTIVE, j.created))
        for j in jobs:
            for c in (j.creator_tracks or []):
                if not c.get("title") or __import__("re").fullmatch(r"\s*(id|unknown|tba|tbc|\?+)\s*", c["title"].lower()):
                    continue
                k = song_key(c.get("artist", ""), c["title"])
                if k in seen:
                    continue
                seen.add(k)
                info = self.previews.data.get(k) or {}
                if info.get("learned") or (info.get("none") and time.time() - info.get("at", 0) < 14 * 86400):
                    continue
                out.append({"k": k, "artist": c.get("artist", ""), "title": c["title"], "job": j.id})
        return out

    async def preview_loop(self):
        """Learn the 30-second previews of songs creators listed, so song memory can answer them without Shazam."""
        import memory as fp_mod
        while True:
            await asyncio.sleep(20)
            try:
                if not (self.settings.get("learn_previews", True) and core.MEMORY_ON):
                    continue
                todo = await asyncio.to_thread(self.preview_targets)
                mem = core.get_memory()
                todo = [t for t in todo if not mem.knows(t["k"])] if mem else []
                if todo:
                    await asyncio.to_thread(self.previews.learn, mem, fp_mod.decode, todo[:40],
                                            lambda: not self.settings.get("learn_previews", True))
            except Exception:
                pass

    # ---------- status updates ----------
    def _fmt_clock(self, t):
        day = time.strftime("%Y-%m-%d", time.localtime(t))
        today = time.strftime("%Y-%m-%d")
        tmr = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))
        pre = "" if day == today else "tomorrow " if day == tmr else time.strftime("%a ", time.localtime(t))
        return pre + time.strftime("%-I:%M %p", time.localtime(t))

    def shazam_line(self):
        lim = self.limiter
        b = lim.budget_state()
        if b["over"] and not b["pushed"]:
            return f"Shazam: budget full ({b['used']:,} of {b['budget']:,} in 24 h), picks up about {self._fmt_clock(b['resets_at'])}."
        if lim.resting():
            return f"Shazam: resting until {self._fmt_clock(lim.rest_until_wall)}."
        return f"Shazam: {b['used']:,} of {b['budget']:,} in the last 24 h" + (f", {lim.per_min}/min." if lim.cap_enabled else ".")

    def status_text(self):
        lines = []
        for j in self.jobs.values():
            if j.status in core.ACTIVE:
                sm = j.summary()
                pct = int(round(100 * (sm["progress"] or 0)))
                eta = f", about {sm['eta_str']} left" if sm.get("eta_str") else ""
                lines.append(f"{sm['title'][:60]}: {pct}%, {self.notify_mod.plural(sm['tracks'], 'track')}{eta}")
        la = self.learn_all
        if la and not la.get("finished"):
            lines.append(f"Learning from mixes: {la['done']} of {la['total']}")
        return lines

    async def notify(self, title, body, event):
        if self.notifier.enabled(event):
            await asyncio.to_thread(self.notifier.send, title, body, event)

    async def notify_loop(self):
        """Watch for finished scans, report cards, Shazam pauses and batches; status every 20 min while running."""
        prev = {j.id: (j.status, (j.dir / "analysis.json").exists()) for j in self.jobs.values()}
        lim = self.limiter
        was_over, was_resting = lim.over_budget(), lim.resting()
        la_running = bool(self.learn_all and not self.learn_all.get("finished"))
        tasks_prev = {"vocals": None, "phrases": None}
        last_status = None
        while True:
            await asyncio.sleep(15)
            try:
                for j in list(self.jobs.values()):
                    st, an = j.status, (j.dir / "analysis.json").exists()
                    ps, pa = prev.get(j.id, (None, an))
                    if st == "done" and ps in core.ACTIVE:
                        sm = j.summary()
                        chk = f", {sm['to_check']} to check" if sm.get("to_check") else ""
                        await self.notify("Scan finished", f"{sm['title'][:80]}: {self.notify_mod.plural(sm['tracks'], 'track')}{chk}.", "scan_done")
                    if an and not pa and j.mine:
                        d = self.analysis_of(j)
                        sc = d and d.get("summary") and d["summary"].get("score")
                        await self.notify("Report card ready", f"{j.display_title()[:80]}" + (f": scored {sc}." if sc is not None else "."), "report")
                    prev[j.id] = (st, an)
                over, resting = lim.over_budget(), lim.resting()
                if over and not was_over and not lim.budget_state()["pushed"]:
                    await self.notify("Shazam paused", self.shazam_line() + " Song memory keeps scanning.", "shazam")
                elif resting and not was_resting:
                    await self.notify("Shazam paused", f"Shazam started refusing, so MixID is resting until {self._fmt_clock(lim.rest_until_wall)}.", "shazam")
                elif (was_over and not over) or (was_resting and not resting):
                    if self.status_text():
                        await self.notify("Shazam back on", "Lookups are picking back up (slowly at first).", "shazam")
                was_over, was_resting = over, resting
                la = self.learn_all
                if la_running and la and la.get("finished"):
                    await self.notify("Learning finished", f"Measured {la['done'] - la['failed']} of {la['total']} mixes" + (f" ({la['failed']} failed)." if la['failed'] else "."), "batch")
                la_running = bool(la and not la.get("finished"))
                for name, store in (("vocals", self.vox), ("phrases", self.phr)):
                    t = store.task
                    key = t and t.get("at")
                    if t and t.get("finished") and t.get("total", 0) >= 10 and key and tasks_prev[name] not in (None, key):
                        await self.notify(f"{name.capitalize()} measured", f"Finished {t.get('done', 0)} of {t['total']} songs.", "batch")
                    if key:
                        tasks_prev[name] = key
                    elif tasks_prev[name] is None:
                        tasks_prev[name] = "start"
                lines = self.status_text()
                if lines:
                    now = time.time()
                    if last_status is None:
                        last_status = now                      # first update 20 minutes after runs start
                    elif now - last_status >= self.notify_mod.STATUS_EVERY:
                        last_status = now
                        await self.notify("Status", "\n".join(lines + [self.shazam_line()]), "status")
                else:
                    last_status = None
            except Exception:
                pass

    def learn_limits(self):
        import limits
        try:
            self.limits = limits.analyze(list(core.USAGE._iter()))
        except Exception as e:
            self.limits = {"error": str(e)[:200]}
        self.apply_rest_settings()
        return self.limits

    async def limits_loop(self):
        while True:
            await asyncio.to_thread(self.learn_limits)
            await asyncio.sleep(6 * 3600)

    def apply_rest_settings(self):
        st = self.settings
        self.limiter.configure_rests(enabled=st.get("rest_enabled", True),
                                     start_s=60 * float(st.get("rest_start_min", 10)),
                                     max_s=60 * float(st.get("rest_max_min", 60)),
                                     trigger=int(st.get("rest_trigger", 6)))
        self.limiter.configure_budget(enabled=st.get("budget_enabled", True), budget=int(st.get("daily_budget", 1200)))
        self.limiter.warmup_enabled = bool(st.get("warmup_enabled", True))
        if st.get("warmup_gap") == 45:            # 4.2.1's default; the log shows 20 s (3 a minute) is already safe
            st["warmup_gap"] = 20
        self.limiter.warmup_gap = float(st.get("warmup_gap", 20))
        self.limiter.cap_enabled = bool(st.get("per_min_cap", True))
        self.limiter.per_min = int(st.get("per_min", 3))
        L = getattr(self, "limits", None)
        if st.get("limits_auto", True) and L:
            if L.get("per_min_learned"):
                self.limiter.per_min = L["per_min"]
            if L.get("suggest_budget"):
                self.limiter.configure_budget(budget=L["suggest_budget"])
        if not self.limiter.warmup_enabled:
            self.limiter._warm = None

    def save_settings_file(self):
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(SETTINGS_FILE, json.dumps(self.settings))

    def save_settings(self):
        SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(SETTINGS_FILE, json.dumps(self.settings))
        self.limiter.auto = bool(self.settings.get("auto_slowdown", True))
        self.limiter.set_base(float(self.settings["delay"]))
        self.apply_rest_settings()

    def running(self):
        return [i for i, t in self.tasks.items() if not t.done()]

    # ---- overnight ----
    def _mins(self, hhmm):
        h, m = (int(x) for x in str(hhmm).split(":"))
        return h * 60 + m

    def in_window(self, when=None):
        import datetime as dt
        now = when or dt.datetime.now()
        cur = now.hour * 60 + now.minute
        a, b = self._mins(self.settings["night_start"]), self._mins(self.settings["night_end"])
        return (a <= cur < b) if a < b else (cur >= a or cur < b)

    def next_window_start(self):
        import datetime as dt
        now = dt.datetime.now()
        a = self._mins(self.settings["night_start"])
        start = now.replace(hour=a // 60, minute=a % 60, second=0, microsecond=0)
        if start <= now:
            start += dt.timedelta(days=1)
        return start.timestamp()

    async def tick(self):
        """Every 20s: start tonight's jobs inside the window, park them when it ends."""
        while True:
            try:
                if self.in_window():
                    for j in self.jobs.values():
                        if j.status == "scheduled":
                            j.status = "queued"
                            j.save()
                else:
                    for jid, task in list(self.tasks.items()):
                        j = self.jobs.get(jid)
                        if j and j.schedule == "night" and not task.done():
                            await self._halt(jid)
                            j.status = "scheduled"
                            j.save()
                self.pump()
            except Exception:
                pass
            await asyncio.sleep(20)

    def pump(self):
        queued = sorted((j for j in self.jobs.values() if j.status == "queued" and j.id not in self.tasks),
                        key=lambda j: j.updated)
        for job in queued:
            if len(self.running()) >= int(self.settings["max_concurrent"]):
                break
            self._start(job)
        self._update_caffeinate()

    def _start(self, job):
        try:
            engine = self.engine
        except Exception as e:
            job.status, job.error = "error", f"Recognizer unavailable: {e}"
            job.save()
            return
        task = asyncio.get_running_loop().create_task(job.run(engine, self.limiter))
        self.tasks[job.id] = task

        def done(_t, jid=job.id):
            self.tasks.pop(jid, None)
            j = self.jobs.get(jid)
            if j and j.status == "done" and not j.finished_early:
                try:
                    j.export()
                except Exception:
                    pass
            self.pump()
        task.add_done_callback(done)

    def _update_caffeinate(self):
        # stay awake while scanning, and while tonight's mixes are waiting for their window
        busy = bool(self.running()) or any(j.status == "scheduled" for j in self.jobs.values())
        if busy and self._caff is None and shutil.which("caffeinate"):
            self._caff = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        elif not busy and self._caff is not None:
            self._caff.terminate()
            self._caff = None

    # actions
    def add(self, source, interval, mode="smart", schedule="now"):
        job = Job(source, interval=interval, mode=mode)
        job.schedule = "night" if schedule == "night" else "now"
        if job.schedule == "night" and not self.in_window():
            job.status = "scheduled"
        if core.is_url(source):
            asyncio.get_running_loop().create_task(self._prefetch(job))
        job.save()
        self.jobs[job.id] = job
        self.pump()
        return job

    async def _halt(self, jid):
        task = self.tasks.get(jid)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ---- song memory ----
    def memory_state(self):
        mem = core.get_memory()
        if not mem:
            return {"available": False, "enabled": core.MEMORY_ON}
        st = mem.stats()
        pending = sum(1 for j in self.jobs.values() if j.status == "done" and core.is_url(j.source) and not mem.learned(j.id))
        try:
            lib_todo = len(self.library_unlearned())
            lib_total = len(self.catalog.load().songs)
        except Exception:
            lib_todo = lib_total = 0
        pv = {"enabled": self.settings.get("learn_previews", True), "task": self.previews.task,
              "learned": sum(1 for v in self.previews.data.values() if v.get("learned"))}
        return {"available": True, "enabled": core.MEMORY_ON, **st, "past_unlearned": pending, "task": self.mem_task,
                "previews": pv,
                "library_unlearned": lib_todo, "library_total": lib_total,
                "auto_library": self.settings.get("memory_auto_library", True)}

    async def learn_past(self):
        mem = core.get_memory()
        todo = [j for j in self.jobs.values() if j.status == "done" and core.is_url(j.source) and not mem.learned(j.id)]
        self.mem_task = {"kind": "past", "done": 0, "total": len(todo), "current": "", "learned": 0}
        try:
            for j in todo:
                self.mem_task["current"] = j.display_title()
                try:
                    self.mem_task["learned"] += await j.relearn()
                except Exception:
                    pass
                self.mem_task["done"] += 1
        finally:
            self.mem_task = {**self.mem_task, "finished": True}

    def library_unlearned(self):
        """Songs in your Serato library (files on this Mac) that song memory doesn't know yet."""
        mem = core.get_memory()
        if not mem:
            return []
        songs = self.catalog.load().songs.values()
        return [x for x in songs if not mem.knows(x["k"]) and Path(x["path"]).exists()]

    async def learn_owned(self, quiet=False):
        """Fingerprint every song in your Serato library straight from your files (no Shazam lookups)."""
        mem = core.get_memory()
        import memory as _m
        todo = await asyncio.to_thread(self.library_unlearned)
        self.mem_task = {"kind": "library", "done": 0, "total": len(todo), "current": "", "learned": 0, "quiet": quiet}
        try:
            for x in todo:
                if not core.MEMORY_ON:
                    break
                self.mem_task["current"] = f"{x['artist']} - {x['title']}"
                try:
                    y = await asyncio.to_thread(_m.decode, x["path"], 30, _m.LEARN_MAX_S)
                    if len(y) < _m.SR * 20:
                        y = await asyncio.to_thread(_m.decode, x["path"], 0, _m.LEARN_MAX_S)
                    if await asyncio.to_thread(mem.add, x["k"], x["artist"], x["title"], "", y, "serato"):
                        self.mem_task["learned"] += 1
                except Exception:
                    pass
                self.mem_task["done"] += 1
        finally:
            self.mem_task = {**self.mem_task, "finished": True}

    async def auto_learn_library(self):
        """Keep song memory in step with your Serato library: learn new songs as you add them."""
        await asyncio.sleep(60)
        while True:
            try:
                busy = self.mem_task and not self.mem_task.get("finished")
                if (self.settings.get("memory_auto_library", True) and core.MEMORY_ON and core.get_memory()
                        and not busy and await asyncio.to_thread(self.library_unlearned)):
                    await self.learn_owned(quiet=True)
            except Exception:
                pass
            await asyncio.sleep(1800)

    # ---------- transition analysis ----------
    def analysis_of(self, job):
        f = job.dir / "analysis.json"
        try:
            m = f.stat().st_mtime
        except OSError:
            return None
        c = self._analysis_cache.get(job.id)
        if c and c[0] == m:
            return c[1]
        try:
            data = json.loads(f.read_text())
        except ValueError:
            return None
        self._analysis_cache[job.id] = (m, data)
        return data

    def _song_files(self, tracks):
        from library import song_key
        lib = self.library.load()
        files = {}
        for t in tracks:
            k = song_key(t["artist"], t["title"])
            if k in files:
                continue
            files[k] = next((v["path"] for v in lib.match({"artist": t["artist"], "title": t["title"]})
                             if Path(v["path"]).exists()), None)
        return files

    def _analyze_sync(self, job):
        import analysis
        from library import song_key
        tracks = job.tracks()
        files = self._song_files(tracks)

        def prog(i, n, title):
            job.analyzing = {"done": i, "total": n, "current": title}
        results = analysis.analyze_mix(job.audio, tracks, files, progress=prog)
        # add what your Serato library knows: key clash, and a tempo jump the DJ didn't smooth over
        for a, b in zip(tracks, tracks[1:]):
            k = f"{song_key(a['artist'], a['title'])}>{song_key(b['artist'], b['title'])}:{int(float(b['start']))}"
            r = results.get(k)
            if not r or not r.get("ok"):
                continue
            ia, ib = self.songinfo.get(a["artist"], a["title"]), self.songinfo.get(b["artist"], b["title"])
            step = self.insights.key_step(ia and ia["key"], ib and ib["key"])
            if step == "clash":
                r["flags"].append("clash")
            cue = r.get("cue") or {}
            ba, bb = ia and ia["bpm"], ib and ib["bpm"]
            if ba and bb:
                pa = ba * (1 + cue.get("a_tempo", 0) / 100) if "a_tempo" in cue else ba
                pb = bb * (1 + cue.get("b_tempo", 0) / 100) if "b_tempo" in cue else bb
                tc = self.insights.tempo_change(pa, pb)
                r["played_bpm"] = [round(pa, 1), round(pb, 1)]
                if tc is not None and abs(tc) > 6:
                    r["flags"].append("tempo")
            r["score"] = analysis.score(r)
        data = {"version": 1, "at": time.time(), "results": results, "summary": analysis.summarize(results),
                "owned_files": sum(1 for v in files.values() if v), "songs": len(files)}
        tmp = job.dir / "analysis.json.tmp"
        tmp.write_text(json.dumps(data, default=float))
        os.replace(tmp, job.dir / "analysis.json")
        return data

    async def _analyze_after_scan(self, job):
        if not self.settings.get("analyze_after_scan", True) or not job.audio:
            return
        await self._run_analysis(job)

    async def _run_analysis(self, job):
        job.analyzing = {"done": 0, "total": max(0, len(job.tracks()) - 1), "current": ""}
        try:
            return await asyncio.to_thread(self._analyze_sync, job)
        finally:
            job.analyzing = None

    async def _analyze_job(self, job):
        """Measure one finished mix; fetches the audio again if it was deleted. Returns an error or ''."""
        fetched = False
        job.analysis_error = ""
        try:
            if not job.audio or not Path(job.audio).exists():
                if not core.is_url(job.source):
                    if Path(job.source).expanduser().exists():
                        job.audio = str(Path(job.source).expanduser())
                    else:
                        raise RuntimeError("The mix file isn't on your Mac anymore.")
                else:
                    job.analyzing = {"done": 0, "total": 0, "current": "downloading the mix again"}
                    job.dir.mkdir(parents=True, exist_ok=True)
                    await job._download_once()
                    fetched = True
            await self._run_analysis(job)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            job.analysis_error = str(e)[:200]
        finally:
            if fetched and job.audio:
                Path(job.audio).unlink(missing_ok=True)
                job.audio, job.downloaded = "", False
            job.analyzing = None
            job.save()
        return job.analysis_error

    def analyze(self, job):
        if job.id in self.analysis_tasks or job.status in core.ACTIVE or self.learn_all:
            return False

        async def go():
            try:
                await self._analyze_job(job)
            finally:
                self.analysis_tasks.pop(job.id, None)
        self.analysis_tasks[job.id] = asyncio.ensure_future(go())
        return True

    def learn_all_targets(self):
        return [j for j in self.jobs.values()
                if j.status == "done" and len(j.tracks()) >= 2 and not (j.dir / "analysis.json").exists()
                and (core.is_url(j.source) or Path(j.source).expanduser().exists())]

    def start_learn_all(self):
        """Measure every scanned mix that hasn't been, one at a time (no Shazam use)."""
        if self.learn_all and not self.learn_all.get("finished"):
            return False
        targets = self.learn_all_targets()
        st = self.learn_all = {"total": len(targets), "done": 0, "failed": 0, "current": "", "finished": False,
                               "started": time.time()}

        async def go():
            try:
                for j in targets:
                    if j.status in core.ACTIVE or j.id in self.analysis_tasks:
                        continue
                    st["current"] = j.display_title()
                    err = await self._analyze_job(j)
                    st["done"] += 1
                    st["failed"] += bool(err)
            except asyncio.CancelledError:
                st["stopped"] = True
            finally:
                st["finished"], st["current"] = True, ""
        self._learn_all_task = asyncio.ensure_future(go())
        return True

    def stop_learn_all(self):
        t = getattr(self, "_learn_all_task", None)
        if t and not t.done():
            t.cancel()

    def cue_index(self):
        """song_key -> where DJs brought it in (seconds into the song), from every analysed mix."""
        idx = {}
        for j in self.jobs.values():
            d = self.analysis_of(j)
            if not d:
                continue
            for k, r in d["results"].items():
                cue = r.get("cue") or {}
                if "b_from" in cue:
                    kb = k.split(">", 1)[1].rsplit(":", 1)[0]
                    idx.setdefault(kb, []).append({"from": cue["b_from"], "dj": "Me" if j.mine else (j.uploader or "Unknown DJ"), "len": cue.get("b_len")})
        return idx

    # ---------- energy, hot cues ----------
    def energy_scores(self):
        songs = list(self.catalog.load().songs.values())
        sig = (len(self.energy.raw), len(songs), self.catalog._sig)
        if self._energy_cache[0] != sig:
            self._energy_cache = (sig, self.energy.scores(songs))
        return self._energy_cache[1]

    def hot_cues(self, keys=None):
        """song key -> your Serato hot cues (read from the files, cached)."""
        out = {}
        for k, s in self.catalog.load().songs.items():
            if keys is not None and k not in keys:
                continue
            c = self.cuecache.get(s["path"])
            if c:
                out[k] = c
        self.cuecache.save()
        return out

    def recent_keys(self, n_sets=3):
        from library import song_key
        sets = sorted(self.sets.sets.values(), key=lambda x: -(x["started"] or 0))[:n_sets]
        return {song_key(t["artist"], t["title"]) for st in sets for t in st["tracks"]}

    async def background_library(self):
        """Measure energy and read hot cues for your library, a little at a time (no Shazam)."""
        await asyncio.sleep(90)
        while True:
            try:
                songs = list(self.catalog.load().songs.values())
                if self.energy.missing(songs):
                    await asyncio.to_thread(self.energy.measure, songs)
                await asyncio.to_thread(self.hot_cues)
                await self.measure_phrases()
                await self.measure_vocals()
            except Exception:
                pass
            await asyncio.sleep(1800)

    # ---------- vocals ----------
    def vocal_lines(self, keys=None):
        out = {}
        for k, s in self.catalog.load().songs.items():
            if keys is not None and k not in keys:
                continue
            line = self.vox.get(s["path"])
            if line:
                out[k] = line
        return out

    def phrase_map(self, keys=None):
        out = {}
        for k, s in self.catalog.load().songs.items():
            if keys is not None and k not in keys:
                continue
            ph = self.phr.get(s["path"])
            if ph:
                out[k] = ph
        return out

    def matcher(self, log=None):
        import builder
        import match
        log = log if log is not None else self.trans_log_cached()
        return match.Matcher(self.energy_scores(), self.vocal_lines(), self.song_lengths(), self.phrase_map(),
                             builder.evidence(log))

    async def measure_phrases(self):
        songs = list(self.catalog.load().songs.values())
        if self.phr.missing(songs):
            await asyncio.to_thread(self.phr.measure, songs, lambda: False, self.vocal_priority())

    def song_lengths(self):
        return {k: s.get("length") for k, s in self.catalog.load().songs.items()}

    def ensure_onnx(self):
        """Make sure a vocal engine is installed: MLX (GPU) on Apple Silicon, onnxruntime (CPU) as the fallback."""
        import platform as _pf
        import sys as _sys
        if _sys.platform == "darwin" and _pf.machine() == "arm64" and not self.vocals_mod.mlx_available() \
                and not self.settings.get("_mlx_install_failed"):
            r = subprocess.run([_sys.executable, "-m", "pip", "install", "-q", "demucs-mlx"], capture_output=True, timeout=1800)
            import importlib
            importlib.invalidate_caches()
            if r.returncode != 0 or not self.vocals_mod.mlx_available():
                self.settings["_mlx_install_failed"] = time.time()
                self.crash_note("demucs-mlx install failed; using the CPU vocal model: " + r.stderr.decode(errors="ignore")[-300:])
            else:
                self.worker.stop()                       # next job starts a fresh worker that sees the new package
        if self.vocals_mod.mlx_available() or self.vocals_mod.available():
            return True
        import sys as _sys
        r = subprocess.run([_sys.executable, "-m", "pip", "install", "-q", "onnxruntime"], capture_output=True, timeout=900)
        import importlib
        importlib.invalidate_caches()
        return r.returncode == 0 and self.vocals_mod.available()

    def vocal_priority(self):
        """Songs to measure first: ones you play, then ones in transitions DJs played."""
        from library import song_key
        keys = []
        for st in sorted(self.sets.sets.values(), key=lambda x: -(x["started"] or 0)):
            keys += [song_key(t["artist"], t["title"]) for t in st["tracks"]]
        return keys

    async def measure_vocals(self):
        if not self.settings.get("vocal_detection", True):
            return
        songs = list(self.catalog.load().songs.values())
        if not self.vox.missing(songs):
            return
        if not await asyncio.to_thread(self.ensure_onnx):
            self.vox.task = {"error": "Couldn't install the vocal detector (onnxruntime). Check your internet connection.",
                             "finished": True}
            return
        await asyncio.to_thread(self.vox.measure, songs, lambda: not self.settings.get("vocal_detection", True),
                                self.vocal_priority())

    def annotate_vocals(self, log):
        """Add vocal-overlap warnings to transitions, from measured cue points or (for your history) song edges."""
        import checker as ck
        from library import song_key
        lines = self.vocal_lines()
        if not lines:
            return log
        lens = self.song_lengths()
        for e in log:
            ka, kb = song_key(e["a"]["artist"], e["a"]["title"]), song_key(e["b"]["artist"], e["b"]["title"])
            la, lb = lines.get(ka), lines.get(kb)
            if not la or not lb:
                continue
            an = e.get("analysis")
            if an and an.get("b_from") is not None and an.get("a_left") is not None and an.get("overlap"):
                ov = max(2.0, min(30.0, an["overlap"]))
                a_end = (lens.get(ka) or len(la) * 0.5) - an["a_left"]
                va = self.vocals_mod.vocal_at(la, a_end - ov, a_end)
                vb = self.vocals_mod.vocal_at(lb, an["b_from"], an["b_from"] + ov)
                if va is not None and vb is not None and va >= 0.5 and vb >= 0.5 and "vocals" not in an["flags"]:
                    e["analysis"] = {**an, "flags": an["flags"] + ["vocals"], "score": max(0, an["score"] - 15)}
            else:
                risk = ck.vocal_risk(ck.vocal_edges(la, lens.get(ka)), ck.vocal_edges(lb, lens.get(kb)))
                e["vocal_risk"] = bool(risk)
        return log

    def trans_log_cached(self):
        return self.trans_mod.build(list(self.jobs.values()), self.sets.sets, self.songinfo, self.tags, core.video_id,
                                    analyses={j.id: self.analysis_of(j) for j in self.jobs.values()})

    # ---------- suggested hot cues ----------
    def cue_suggestions(self):
        hc = self.hotcues_mod
        cues = self.cue_index()
        lines = self.vocal_lines()
        out = []
        for k, s in self.catalog.load().songs.items():
            p = s["path"]
            if not p.lower().endswith((".mp3", ".aif", ".aiff")) or not Path(p).exists():
                continue
            have = self.cuecache.get(p) or []
            if len(have) >= 8:
                continue
            grid = None
            sug = []
            dj = cues.get(k)
            if dj:
                pts = sorted(c["from"] for c in dj)
                usual = pts[len(pts) // 2]
                if usual >= 4:
                    grid = grid or hc.read_beatgrid(p)
                    pos = hc.snap_to_bar(usual, grid)
                    if not any(abs(c["pos"] - pos) < 4 for c in have):
                        sug.append({"pos": pos, "name": "DJ in", "why": f"{len(pts)} DJ transition{'s' if len(pts) > 1 else ''} came in here"})
            line = lines.get(k)
            if line:
                secs = self.vocals_mod.sections(line)
                if secs and secs[0][0] >= 6:
                    grid = grid or hc.read_beatgrid(p)
                    bar = 4 * 60 / ((grid and grid[1]) or s.get("bpm") or 120)
                    pos = hc.snap_to_bar(secs[0][0] - bar, grid)      # one bar before the vocal
                    if pos > secs[0][0] - 0.5:                         # snapping must not land on or after it
                        pos = hc.snap_to_bar(secs[0][0] - 2 * bar, grid)
                    if not any(abs(c["pos"] - pos) < 3 for c in have + sug):
                        sug.append({"pos": max(0.0, pos), "name": "Vocal in", "why": "first vocal starts here"})
            ph = self.phr.get(p)
            if ph:
                P = ph["phrases"]
                drop = next((x for x in P if x[2] == "Drop" and x[0] >= 8), None)
                outro = P[-1] if len(P) > 1 and P[-1][2] == "Outro" else None
                for sec, name, why in ((drop, "Drop", "first drop starts here"), (outro, "Outro", "outro starts here")):
                    if sec and not any(abs(c["pos"] - sec[0]) < 4 for c in have + sug):
                        sug.append({"pos": round(sec[0], 3), "name": name, "why": why})
            if sug:
                sug.sort(key=lambda c: c["pos"])
                free = 8 - len(have)
                out.append({"k": k, "title": s["title"], "artist": s["artist"], "path": p,
                            "existing": [{"index": c["index"], "pos": c["pos"], "name": c["name"]} for c in have],
                            "suggest": sug[:free]})
        self.cuecache.save()
        out.sort(key=lambda x: (x["title"].lower()))
        return out

    def write_cues(self, items):
        hc = self.hotcues_mod
        if self.serato.serato_running():
            raise RuntimeError("Quit Serato first, then write the cues. Serato reads cues when it loads a song.")
        if not hc.ensure_mutagen():
            raise RuntimeError("Couldn't install the tag writer (mutagen). Check your internet connection.")
        import base64 as _b64
        batch = time.strftime("%Y%m%d-%H%M%S")
        backup, done, errors = {}, 0, []
        songs = self.catalog.load().songs
        for it in items:
            s = songs.get(it.get("k"))
            if not s:
                continue
            try:
                added, old = hc.add_cues(s["path"], it.get("cues") or [])
                if added:
                    backup[s["path"]] = _b64.b64encode(old).decode() if old is not None else None
                    done += len(added)
                    self.cuecache.data.pop(s["path"], None)
            except Exception as e:
                errors.append(f"{s['title']}: {str(e)[:120]}")
        if backup:
            self.cue_batches[batch] = {"at": time.time(), "files": backup, "cues": done}
            safeio.atomic_write((core.HOME / "cue_backups.json"), json.dumps(self.cue_batches))
        return {"batch": batch if backup else None, "cues": done, "songs": len(backup), "errors": errors}

    def undo_cues(self, batch):
        hc = self.hotcues_mod
        if self.serato.serato_running():
            raise RuntimeError("Quit Serato first.")
        import base64 as _b64
        b = self.cue_batches.get(batch)
        if not b:
            raise KeyError(batch)
        n = 0
        for path, old in b["files"].items():
            try:
                hc.restore(path, _b64.b64decode(old) if old else None)
                self.cuecache.data.pop(path, None)
                n += 1
            except Exception:
                pass
        self.cue_batches.pop(batch, None)
        safeio.atomic_write((core.HOME / "cue_backups.json"), json.dumps(self.cue_batches))
        return n

    # ---------- your recordings ----------
    REC_EXT = (".wav", ".aif", ".aiff", ".mp3", ".m4a", ".ogg", ".flac")

    def recording_dirs(self):
        base = Path.home() / "Music" / "_Serato_"
        return [d for d in (base / "Recording", base / "Recordings") if d.exists()]

    async def watch_recordings(self):
        """New recordings in Serato's Recording folder become your sets: scanned with song memory only
        (no Shazam), then measured for a report card."""
        await asyncio.sleep(float(os.environ.get("MIXID_WATCH_DELAY", 30)))
        while True:
            try:
                if self.settings.get("watch_recordings", True):
                    for d in self.recording_dirs():
                        for f in sorted(d.iterdir()):
                            if f.suffix.lower() not in self.REC_EXT or str(f) in self.recordings:
                                continue
                            st = f.stat()
                            if time.time() - st.st_mtime < 120 or st.st_size < 1_000_000:
                                continue          # still recording, or too short to be a set
                            # song memory has to know your songs first, since recordings skip Shazam
                            busy = self.mem_task and not self.mem_task.get("finished")
                            if core.MEMORY_ON and core.get_memory() and not busy and await asyncio.to_thread(self.library_unlearned):
                                await self.learn_owned(quiet=True)
                            when = time.localtime(st.st_mtime)
                            job = self.add(str(f), float(self.settings.get("default_interval", 15)), "smart")
                            job.title = f"My recording {time.strftime('%b %-d, %Y', when)}"
                            job.mine, job.offline = True, True
                            job.uploaded = st.st_mtime
                            job.save()
                            self.recordings[str(f)] = job.id
                            safeio.atomic_write((core.HOME / "recordings.json"), json.dumps(self.recordings))
            except Exception:
                pass
            await asyncio.sleep(120)

    async def backfill_uploaders(self):
        """Older sessions don't know which DJ posted them; look that up quietly, one at a time.
        Also re-reads tracklists that came from chapters that weren't really songs."""
        await asyncio.sleep(5)
        from creator import parse_tracklist
        for j in list(self.jobs.values()):
            if j.creator_source == "chapters" and core.is_url(j.source):
                fake = [{"title": (f"{c['artist']} - " if c["artist"] else "") + c["title"], "start_time": c["start"] or 0}
                        for c in j.creator_tracks]
                if not parse_tracklist("", fake)[0]:
                    j.creator_tracks, j.creator_source, j.creator_checked = [], "", False
                    j.save()
                    try:
                        await j.fetch_info()
                    except Exception:
                        pass
                    await asyncio.sleep(2)
        for j in list(self.jobs.values()):
            if (not j.uploader or not j.uploaded) and core.is_url(j.source) and j.tracks():
                await j.fetch_uploader()
                await asyncio.sleep(2)

    def library_songs(self):
        songs, mixes = self.lib_mod.collect(self.jobs.values())
        serato_ok = self.ownership.check(songs)
        return songs, mixes, serato_ok

    async def _prefetch(self, job):
        """Grab the title, channel and creator tracklist right away, so queued and
        scheduled mixes show their real names."""
        try:
            if not job.creator_checked and job.status in ("queued", "scheduled"):
                await job.fetch_info()
        except Exception:
            pass

    def start_now(self, jid):
        job = self.jobs[jid]
        job.schedule = "now"
        if job.status in ("scheduled", "paused", "error", "queued"):
            job.status = "queued"
            job.error = ""
        job.save()
        self.pump()

    async def pause(self, jid):
        job = self.jobs[jid]
        if job.status in ("queued", "scheduled"):
            job.status = "paused"
            job.save()
        await self._halt(jid)
        self.pump()

    def resume(self, jid):
        job = self.jobs[jid]
        if job.status in ("paused", "error"):
            job.status = "scheduled" if (job.schedule == "night" and not self.in_window()) else "queued"
            job.error = ""
            job.save()
        self.pump()

    async def finish_early(self, jid):
        await self._halt(jid)
        job = self.jobs[jid]
        await job.learn()
        job.finish(early=True)
        job.export()
        self.pump()

    async def delete(self, jid):
        await self._halt(jid)
        job = self.jobs.pop(jid)
        shutil.rmtree(job.dir, ignore_errors=True)
        self.pump()

    async def shutdown(self):
        """Quit fast: save everything first, then stop work without waiting on anything slow.

        Nothing here waits on a running thread (ffmpeg, learning, analysis); the process exits right
        after, and every file MixID writes is swapped in atomically, so a cut-off job just resumes."""
        self.closing = True
        t0 = time.time()
        for j in list(self.jobs.values()):              # 1. save every mix's progress
            try:
                j.save()                                  # next launch shows it paused, ready to resume
            except Exception as e:
                self.crash_note(f"shutdown: couldn't save {j.id}", e)
        try:
            self.save_settings_file()
        except Exception:
            pass
        for st_ in (self.vox, self.phr, self.energy, self.previews, self.cuecache):
            try:
                st_.save()
            except Exception:
                pass
        tasks = [t for t in self.tasks.values() if not t.done()]   # 2. stop the scans (don't wait on threads)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=0.7)
        try:                                              # 3. background worker and helpers
            self.worker.stop()
        except Exception:
            pass
        if self._caff:
            try:
                self._caff.terminate()
            except Exception:
                pass
        eng = self._engine
        if eng is not None and hasattr(eng, "close"):
            try:
                await asyncio.wait_for(eng.close(), timeout=1.5)
            except Exception:
                pass
        print(f"Saved in {time.time() - t0:.1f}s", flush=True)


def web_escape(s):
    import html
    return html.escape(str(s))


def make_app(mgr: Manager, mode: str, quit_event: threading.Event):
    routes = web.RouteTableDef()

    def job_or_404(request):
        job = mgr.jobs.get(request.match_info["jid"])
        if not job:
            raise web.HTTPNotFound()
        return job

    @routes.get("/")
    async def index(_):
        return web.FileResponse(HERE / "ui.html", headers={"Cache-Control": "no-store"})

    @routes.get("/api/state")
    async def state(_):
        jobs = sorted(mgr.jobs.values(), key=lambda j: j.created, reverse=True)
        return web.json_response({"jobs": [j.summary() for j in jobs], "settings": mgr.settings,
                                  "mode": mode, "running": len(mgr.running()),
                                  "out_dir": str(core.OUT_DIR), "spotify": mgr.spotify_state(),
                                  "limiter": mgr.limiter.state(),
                                  "health": core.USAGE.health(), "version": APP_VERSION,
                                  "pid": os.getpid(), "closing": getattr(mgr, "closing", False),
                                  "ytdlp": mgr.updater.info(), "port": mgr.port,
                                  "night": {"in_window": mgr.in_window(), "next_start": mgr.next_window_start(),
                                            "start": mgr.settings["night_start"], "end": mgr.settings["night_end"]}})

    @routes.get("/api/usage")
    async def usage(_):
        summ = await asyncio.to_thread(core.USAGE.summary)
        per_job = []
        for j in sorted(mgr.jobs.values(), key=lambda j: j.created, reverse=True):
            n = len(j.hits)
            if n or j.fail_count:
                per_job.append({"title": j.display_title(), "lookups": n,
                                "matched": sum(1 for _, m in j.hits if m), "failed": j.fail_count,
                                "status": j.status})
        summ["per_job"] = per_job[:30]
        summ["limiter"] = mgr.limiter.state()
        return web.json_response(summ)

    def serato_songs(job):
        songs = [{"start": t["start"], "artist": t["artist"], "title": t["title"], "from": "mixid"}
                 for t in job.tracks()]
        comp = job.comparison()
        if comp:
            songs += [{"start": r["c_start"], "artist": r["c_artist"], "title": r["c_title"], "from": "creator"}
                      for r in comp["rows"] if r["status"] == "missed"]
        return sorted(songs, key=lambda x: (x["start"] is None, x["start"] or 0))

    @routes.get("/api/jobs/{jid}/serato")
    async def serato_view(request):
        job = job_or_404(request)
        lib = await asyncio.to_thread(mgr.library.load)
        st = lib.status()
        have, missing = [], []
        if st["available"]:
            for song in serato_songs(job):
                versions = lib.match(song)
                if versions:
                    have.append({**song, "versions": [{k: v[k] for k in ("path", "rel", "artist", "title", "bpm", "key", "missing")} for v in versions]})
                else:
                    missing.append({**song, "links": mgr.serato.shop_links(song["artist"], song["title"])})
        else:
            missing = [{**s, "links": mgr.serato.shop_links(s["artist"], s["title"])} for s in serato_songs(job)]
        return web.json_response({"status": st, "have": have, "missing": missing, "title": job.display_title()})

    @routes.post("/api/jobs/{jid}/serato-crate")
    async def serato_crate(request):
        job_or_404(request)
        body = await request.json()
        lib = await asyncio.to_thread(mgr.library.load)
        order = list(dict.fromkeys(body.get("paths") or []))       # keep the mix's play order
        by_path = {t["path"]: t for t in lib.tracks}
        tracks = [by_path[p_] for p_ in order if p_ in by_path]
        if not tracks:
            return web.json_response({"error": "Pick at least one song."}, status=400)
        try:
            res = await asyncio.to_thread(mgr.serato.write_crate, body.get("name") or "Mix", tracks,
                                          core.HOME / "serato_backups")
        except Exception as e:
            return web.json_response({"error": str(e)}, status=409)
        res["count"] = len(tracks)
        return web.json_response(res)

    @routes.post("/api/jobs")
    async def add(request):
        body = await request.json()
        interval = float(body.get("interval") or mgr.settings["default_interval"])
        sources = [s for s in str(body.get("source", "")).split() if s.strip()]
        if not sources:
            return web.json_response({"error": "Paste a link first."}, status=400)
        mode = body.get("mode") or mgr.settings.get("default_mode", "smart")
        singles, collections_ = [], []
        for src in sources:
            (collections_ if core.collection_kind(src) else singles).append(src)
        if collections_ and not body.get("confirmed"):
            # look inside playlists/channels first and let the person confirm the count
            known = {core.video_id(j.source) for j in mgr.jobs.values()}
            found = []
            for src in collections_:
                try:
                    title, vids = await core.expand_collection(src)
                except Exception as e:
                    return web.json_response({"error": f"Couldn't read that playlist: {str(e)[:160]}"}, status=502)
                fresh = [(u, t) for u, t in vids if core.video_id(u) not in known]
                found.append({"title": title, "count": len(vids), "new": [u for u, _ in fresh],
                              "titles": [t for _, t in fresh][:8], "skipped": len(vids) - len(fresh)})
            return web.json_response({"confirm": found, "singles": singles})
        sched = body.get("schedule", "now")
        added = [mgr.add(s, interval, mode, sched).id for s in singles]
        return web.json_response({"added": added})

    @routes.get("/api/jobs/{jid}")
    async def detail(request):
        job = job_or_404(request)
        d = job.summary()
        d["tracklist"] = job.tracks()
        d["removed"] = [t for t in job.tracks(include_deleted=True) if t.get("deleted")]
        d["text"] = job.tracklist_text()
        d["comparison"] = job.comparison()
        d["creator_source"] = job.creator_source
        return web.json_response(d)

    @routes.post("/api/jobs/{jid}/{action}")
    async def act(request):
        job = job_or_404(request)
        action = request.match_info["action"]
        if action == "pause":
            await mgr.pause(job.id)
        elif action == "resume":
            mgr.resume(job.id)
        elif action == "start-now":
            mgr.start_now(job.id)
        elif action == "finish":
            await mgr.finish_early(job.id)
        elif action == "delete":
            await mgr.delete(job.id)
        elif action == "edit":
            b = await request.json()
            try:
                job.edit(b.get("action", ""), key=b.get("key", ""), artist=b.get("artist", ""),
                         title=b.get("title", ""), start=b.get("start"))
            except (ValueError, TypeError) as e:
                return web.json_response({"error": str(e)}, status=400)
        elif action == "check-creator":
            await job.fetch_info()
            if not job.creator_checked:
                return web.json_response({"error": "Couldn't read the video's description."}, status=502)
        elif action == "playlist":
            return await make_playlist(job, await request.json())
        elif action == "analyze":
            if not mgr.analyze(job):
                return web.json_response({"error": "It's already being analysed, or still scanning."}, status=409)
        elif action == "mine":
            b = await request.json()
            job.mine = bool(b.get("mine"))
            job.save()
        elif action == "export":
            path = job.export()
            if sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(path)])
            return web.json_response({"path": str(path)})
        else:
            raise web.HTTPNotFound()
        return web.json_response({"ok": True})

    async def make_playlist(job, body):
        sp = mgr.spotify
        if not sp or not sp.connected:
            return web.json_response({"error": "Connect Spotify first."}, status=400)
        mode = body.get("mode", "mixid")
        mine = [{"start": t["start"], "artist": t["artist"], "title": t["title"]} for t in job.tracks()]
        if mode == "creator":
            songs = job.creator_tracks
        elif mode == "plus" and job.creator_tracks:
            comp = job.comparison()
            missed = [{"start": r["c_start"], "artist": r["c_artist"], "title": r["c_title"]}
                      for r in comp["rows"] if r["status"] == "missed"]
            songs = sorted(mine + missed, key=lambda x: (x["start"] is None, x["start"] or 0))
        else:
            songs = mine
        if not songs:
            return web.json_response({"error": "No songs to add yet."}, status=400)
        name = (body.get("name") or job.display_title()).strip()
        from spotify import SpotifyError
        try:
            res = await sp.create_playlist(name, f"Songs from {job.display_title()}. Identified by MixID.",
                                           songs, public=bool(body.get("public")))
        except SpotifyError as e:
            return web.json_response({"error": str(e)}, status=502)
        job.playlist_url = res["url"]
        job.save()
        if sys.platform == "darwin" and res["url"]:
            subprocess.Popen(["open", res["url"]])
        return web.json_response(res)

    def song_out(sng, links=False):
        o = {k: sng[k] for k in ("key", "title", "artist", "link", "count", "djs", "mixes")}
        o["owned"] = sng.get("owned")
        o["versions"] = sng.get("versions", 0)
        if links:
            o["links"] = mgr.serato.shop_links(sng["artist"], sng["title"])
        return o

    @routes.get("/api/library")
    async def library_view(request):
        q = request.query
        songs, mixes, serato_ok = await asyncio.to_thread(mgr.library_songs)
        res = mgr.lib_mod.query(songs, q.get("q", ""), q.get("dj", ""), int(q.get("min", 1) or 1), q.get("sort", "count"))
        owned = sum(1 for s_ in songs if s_.get("owned"))
        return web.json_response({"songs": [song_out(x) for x in res[:1500]], "shown": len(res), "total": len(songs),
                                  "mixes": mixes, "owned": owned, "serato": serato_ok,
                                  "djs": mgr.lib_mod.djs(mgr.jobs.values())})

    @routes.get("/api/wishlist")
    async def wishlist(request):
        q = request.query
        songs, mixes, serato_ok = await asyncio.to_thread(mgr.library_songs)
        hidden = set(mgr.settings.get("wishlist_hidden", []))
        want = [x for x in songs if x.get("owned") is not True]
        visible = [x for x in want if x["key"] not in hidden]
        res = mgr.lib_mod.query(visible, q.get("q", ""), q.get("dj", ""), int(q.get("min", 1) or 1), "count")
        out = {"songs": [song_out(x, links=True) for x in res], "hidden": [song_out(x) for x in want if x["key"] in hidden],
               "serato": serato_ok, "mixes": mixes, "djs": mgr.lib_mod.djs(mgr.jobs.values())}
        return web.json_response(out)

    @routes.post("/api/wishlist")
    async def wishlist_edit(request):
        b = await request.json()
        hidden = list(mgr.settings.get("wishlist_hidden", []))
        if b.get("action") == "hide" and b.get("key") not in hidden:
            hidden.append(b["key"])
        elif b.get("action") == "unhide":
            hidden = [k for k in hidden if k != b.get("key")]
        elif b.get("action") == "unhide_all":
            hidden = []
        mgr.settings["wishlist_hidden"] = hidden
        mgr.save_settings_file()
        return web.json_response({"ok": True, "hidden": len(hidden)})

    def wishlist_songs(dj=""):
        songs, _, _ = mgr.library_songs()
        hidden = set(mgr.settings.get("wishlist_hidden", []))
        want = [x for x in songs if x.get("owned") is not True and x["key"] not in hidden]
        return mgr.lib_mod.query(want, "", dj, 1, "count")

    @routes.post("/api/wishlist/export")
    async def wishlist_export(request):
        import csv as _csv, io as _io
        b = await request.json() if request.can_read_body else {}
        rows = await asyncio.to_thread(wishlist_songs, b.get("dj", ""))
        core.OUT_DIR.mkdir(parents=True, exist_ok=True)
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["rank", "artist", "title", "mixes", "djs", "bpm_supreme", "beatport"])
        for i, x in enumerate(rows, 1):
            ln = mgr.serato.shop_links(x["artist"], x["title"])
            w.writerow([i, x["artist"], x["title"], x["count"], "; ".join(x["djs"]), ln["bpm_supreme"], ln["beatport"]])
        base = core.OUT_DIR / "MixID Wishlist"
        (core.OUT_DIR / "MixID Wishlist.csv").write_text(buf.getvalue())
        txt = "\n".join(f"{i:>3}. {x['artist']} - {x['title']}  ({x['count']} mix{'es' if x['count'] != 1 else ''})"
                         for i, x in enumerate(rows, 1))
        (core.OUT_DIR / "MixID Wishlist.txt").write_text(txt + "\n")
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(core.OUT_DIR / "MixID Wishlist.csv")])
        return web.json_response({"count": len(rows), "text": txt})

    @routes.post("/api/wishlist/playlist")
    async def wishlist_playlist(request):
        b = await request.json()
        sp = mgr.spotify
        if not sp or not sp.connected:
            return web.json_response({"error": "Connect Spotify first."}, status=400)
        rows = await asyncio.to_thread(wishlist_songs, b.get("dj", ""))
        rows = rows[: int(b.get("limit") or 100)]
        if not rows:
            return web.json_response({"error": "Your wishlist is empty."}, status=400)
        from spotify import SpotifyError
        try:
            res = await sp.create_playlist(b.get("name") or "MixID Wishlist",
                                           "Songs from mixes I've scanned that I don't own yet. Made by MixID.",
                                           [{"artist": x["artist"], "title": x["title"]} for x in rows],
                                           public=bool(b.get("public")))
        except SpotifyError as e:
            return web.json_response({"error": str(e)}, status=502)
        if sys.platform == "darwin" and res["url"]:
            subprocess.Popen(["open", res["url"]])
        return web.json_response(res)


    # ---------- transition log ----------
    def trans_log():
        lib = mgr.library.load()
        return mgr.annotate_vocals(mgr.trans_log_cached())

    def qflag(q, k):
        return q.get(k, "") in ("1", "true", "yes")

    @routes.get("/api/transitions")
    async def transitions_view(request):
        q = request.query
        log = await asyncio.to_thread(trans_log)
        tm = mgr.trans_mod
        rows = tm.filter_log(log, source=q.get("source", ""), dj=q.get("dj", ""), tag=q.get("tag", ""),
                             q=q.get("q", ""), untagged=qflag(q, "untagged"), fav=qflag(q, "fav"),
                             harmonic=qflag(q, "harmonic"), set_id=q.get("set", ""))
        limit = int(q.get("limit", 400))
        return web.json_response({"rows": rows[:limit], "count": len(rows), "stats": tm.stats(log),
                                  "all_tags": mgr.tags.all_tags(), "djs": sorted({e["dj"] for e in log}),
                                  "sets": mgr.sets.summary(), "serato": mgr.library.status()["available"]})

    @routes.post("/api/transitions/tag")
    async def transitions_tag(request):
        b = await request.json()
        tid = b.get("id", "")
        if not tid:
            return web.json_response({"error": "Missing transition"}, status=400)
        e = mgr.tags.set(tid, tags=b.get("tags"), note=b.get("note"), fav=b.get("fav"))
        return web.json_response({"ok": True, "entry": e, "all_tags": mgr.tags.all_tags()})

    @routes.post("/api/transitions/export")
    async def transitions_export(request):
        b = await request.json() if request.can_read_body else {}
        log = await asyncio.to_thread(trans_log)
        rows = mgr.trans_mod.filter_log(log, source=b.get("source", ""), dj=b.get("dj", ""), tag=b.get("tag", ""),
                                        q=b.get("q", ""), untagged=bool(b.get("untagged")), fav=bool(b.get("fav")))
        core.OUT_DIR.mkdir(parents=True, exist_ok=True)
        path = core.OUT_DIR / f"Transition log {time.strftime('%Y-%m-%d %H%M')}.csv"
        path.write_text(mgr.trans_mod.to_csv(rows))
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        return web.json_response({"path": str(path), "rows": len(rows)})

    @routes.post("/api/sets/import")
    async def sets_import(request):
        lib = mgr.library.load()
        res = await asyncio.to_thread(mgr.sets_mod.import_all, mgr.sets, lib.tracks)
        res["sets"] = mgr.sets.summary()
        return web.json_response(res)

    @routes.post("/api/sets/upload")
    async def sets_upload(request):
        reader = await request.multipart()
        part = await reader.next()
        if not part or not part.filename:
            return web.json_response({"error": "No file"}, status=400)
        dest_dir = core.HOME / "history_uploads"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / Path(part.filename).name
        dest.write_bytes(await part.read(decode=False))
        try:
            res = mgr.sets_mod.parse_export(dest)
        except Exception:
            res = None
        if not res or not mgr.sets.add(mgr.sets_mod.stable_id("up", dest.name), *res, source="history export", origin=dest):
            return web.json_response({"error": "Couldn't find a tracklist in that file. Export it from Serato's History panel as CSV."}, status=400)
        mgr.sets.save()
        return web.json_response({"ok": True, "sets": mgr.sets.summary()})

    @routes.post("/api/sets/{sid}/delete")
    async def sets_delete(request):
        mgr.sets.remove(request.match_info["sid"])
        return web.json_response({"ok": True})

    async def _ffmpeg(*args):
        proc = await asyncio.create_subprocess_exec("ffmpeg", "-nostdin", "-y", "-loglevel", "error", *args,
                                                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(err.decode(errors="ignore")[-300:] or "ffmpeg failed")

    @routes.get("/api/preview/mix/{jid}")
    async def preview_mix(request):
        job = job_or_404(request)
        if not job.audio or not Path(job.audio).exists():
            return web.json_response({"error": "This mix's audio isn't on your Mac anymore."}, status=404)
        t = max(0, int(float(request.query.get("t", 0))))
        mgr.preview_dir.mkdir(parents=True, exist_ok=True)
        out = mgr.preview_dir / f"mix-{job.id}-{t}.m4a"
        if not out.exists():
            try:
                await _ffmpeg("-ss", str(t), "-t", "50", "-i", job.audio, "-vn", "-c:a", "aac", "-b:a", "160k", str(out))
            except RuntimeError as e:
                return web.json_response({"error": str(e)}, status=500)
        return web.FileResponse(out, headers={"Content-Type": "audio/mp4"})

    def _file_for(track):
        p = track.get("path")
        if p and Path(p).exists():
            return p
        for v in mgr.library.load().match({"artist": track["artist"], "title": track["title"]}):
            if Path(v["path"]).exists():
                return v["path"]
        return None

    @routes.get("/api/preview/set/{sid}/{i}")
    async def preview_set(request):
        s = mgr.sets.sets.get(request.match_info["sid"])
        try:
            i = int(request.match_info["i"])
            a, b = s["tracks"][i], s["tracks"][i + 1]
        except (TypeError, ValueError, IndexError):
            raise web.HTTPNotFound()
        fa, fb = await asyncio.to_thread(_file_for, a), await asyncio.to_thread(_file_for, b)
        if not fa or not fb:
            missing = " and ".join(x["title"] for x, f in ((a, fa), (b, fb)) if not f)
            return web.json_response({"error": f"Couldn't find {missing} in your Serato library on this Mac."}, status=404)
        # Serato's history only says when songs were loaded, so play the last stretch of A into B
        into_a, overlap, lead = None, 8, 12
        if into_a is None:
            try:
                into_a = max(0, await core.probe_duration(fa) - 40)
            except Exception:
                into_a = 0
        try:   # stay inside the file even if Serato's times run past it
            dur_a = await core.probe_duration(fa)
            into_a = min(into_a, max(0, dur_a - overlap - 2))
        except Exception:
            pass
        sa = max(0, into_a - lead)
        mgr.preview_dir.mkdir(parents=True, exist_ok=True)
        out = mgr.preview_dir / f"set-{s['id']}-{i}-{int(sa)}-{int(overlap)}.m4a"
        if not out.exists():
            try:
                await _ffmpeg("-ss", f"{sa:.2f}", "-t", f"{lead + overlap:.2f}", "-i", fa,
                              "-t", f"{overlap + 18:.2f}", "-i", fb,
                              "-filter_complex", f"[0:a][1:a]acrossfade=d={overlap:.2f}:c1=tri:c2=tri[o]",
                              "-map", "[o]", "-ac", "2", "-c:a", "aac", "-b:a", "160k", str(out))
            except RuntimeError as e:
                return web.json_response({"error": str(e)}, status=500)
        return web.FileResponse(out, headers={"Content-Type": "audio/mp4",
                                               "X-Blend-Seconds": str(int(overlap)), "X-Lead-Seconds": str(lead)})

    # ---------- set builder ----------
    def builder_obj():
        import builder
        import checker as ck
        log = trans_log()
        songs = mgr.catalog.load().songs
        cues = mgr.cue_index()
        bl = builder.Builder(songs, builder.evidence(log), mgr.energy_scores(), mgr.recent_keys(), cues)
        lens = mgr.song_lengths()
        bl.vedges = {k: ck.vocal_edges(line, lens.get(k)) for k, line in mgr.vocal_lines().items()}
        return builder, bl

    @routes.get("/api/builder/options")
    async def builder_options(request):
        def go():
            songs = list(mgr.catalog.load().songs.values())
            import builder as _b
            g, label = {}, {}
            for x in songs:
                if x.get("genre"):
                    k = _b.norm_genre(x["genre"])
                    g[k] = g.get(k, 0) + 1
                    label.setdefault(k, " ".join(x["genre"].split()))
            g = {label[k]: n for k, n in g.items()}
            bpms = sorted(_b for _b in (x["bpm"] for x in songs) if _b)
            en = mgr.energy_scores()
            import builder
            return {"genres": sorted(g.items(), key=lambda kv: -kv[1])[:40], "songs": len(songs),
                    "bpm_low": round(bpms[len(bpms) // 10]) if bpms else 90, "bpm_high": round(bpms[-len(bpms) // 10]) if bpms else 128,
                    "energy_known": len(en), "energy_task": mgr.energy.task, "shapes": builder.SHAPES}
        return web.json_response(await asyncio.to_thread(go))

    def _builder_params(b):
        minutes = max(10, min(360, float(b.get("minutes", 60))))
        per = max(1.0, min(8.0, float(b.get("per_song", 3))))
        return {"n": max(3, int(round(minutes / per))), "start_bpm": float(b.get("start_bpm", 95)),
                "peak_bpm": float(b.get("peak_bpm", 125)), "end_bpm": float(b["end_bpm"]) if b.get("end_bpm") else None,
                "e_lo": float(b.get("e_lo", 3)), "e_hi": float(b.get("e_hi", 9)), "shape": b.get("shape", "warmup"),
                "genres": b.get("genres") or [], "start_key": b.get("start_key") or None, "fresh": bool(b.get("fresh", True))}

    def _decorate(rows):
        hc = mgr.hot_cues({r["k"] for r in rows})
        M = mgr.matcher()
        cat = mgr.catalog.load().songs
        for i, r in enumerate(rows):
            r["hot_cues"] = hc.get(r["k"], [])
            r["phrases"] = mgr.phrases_mod.compact(M.ph.get(r["k"]))
            r["dur"] = (M.ph.get(r["k"]) or {}).get("dur") or r.get("length")
            if i and rows[i - 1]["k"] in cat and r["k"] in cat:
                r["match"] = M.score(cat[rows[i - 1]["k"]], cat[r["k"]])

    @routes.post("/api/builder/build")
    async def builder_build(request):
        b = await request.json()
        prm = _builder_params(b)

        def go():
            bmod, bl = builder_obj()
            rows = bl.build(**prm)
            _decorate(rows)
            return {"set": rows, "targets": bl.targets(prm["n"], prm["start_bpm"], prm["peak_bpm"], prm["end_bpm"],
                                                      prm["e_lo"], prm["e_hi"], prm["shape"])}
        res = await asyncio.to_thread(go)
        if not res["set"]:
            return web.json_response({"error": "No songs match. Check that Serato has analysed your songs' BPM and key, or loosen the genres."}, status=400)
        return web.json_response(res)

    @routes.post("/api/builder/alternatives")
    async def builder_alts(request):
        b = await request.json()
        prm = _builder_params(b)

        def go():
            bmod, bl = builder_obj()
            tg = bl.targets(len(b["keys"]), prm["start_bpm"], prm["peak_bpm"], prm["end_bpm"], prm["e_lo"], prm["e_hi"], prm["shape"])
            alts = bl.alternatives(b["keys"], int(b["i"]), tg, prm["fresh"])
            M, cat, i = mgr.matcher(), mgr.catalog.load().songs, int(b["i"])
            prev = cat.get(b["keys"][i - 1]) if i > 0 else None
            for r in alts:
                if prev and r["k"] in cat:
                    r["match"] = M.score(prev, cat[r["k"]])
            return alts
        return web.json_response({"alternatives": await asyncio.to_thread(go)})

    @routes.post("/api/builder/describe")
    async def builder_describe(request):
        b = await request.json()
        prm = _builder_params(b)

        def go():
            bmod, bl = builder_obj()
            path = [bl.songs[k] for k in b["keys"] if k in bl.songs]
            tg = bl.targets(len(path), prm["start_bpm"], prm["peak_bpm"], prm["end_bpm"], prm["e_lo"], prm["e_hi"], prm["shape"])
            rows = bl.describe(path, tg, prm["fresh"])
            _decorate(rows)
            return {"set": rows, "targets": tg}
        return web.json_response(await asyncio.to_thread(go))

    @routes.post("/api/builder/crate")
    async def builder_crate(request):
        b = await request.json()
        songs = mgr.catalog.load().songs
        lib = mgr.library.load()
        by_path = {t["path"]: t for t in lib.tracks}
        tracks = [by_path[songs[k]["path"]] for k in b.get("keys", []) if k in songs and songs[k]["path"] in by_path]
        if not tracks:
            return web.json_response({"error": "No songs to add."}, status=400)
        try:
            res = await asyncio.to_thread(mgr.serato.write_crate, b.get("name") or "Set", tracks, core.HOME / "serato_backups")
        except Exception as e:
            return web.json_response({"error": str(e)}, status=409)
        res["count"] = len(tracks)
        return web.json_response(res)

    @routes.post("/api/practice/bulk")
    async def practice_bulk(request):
        b = await request.json()
        n = 0
        for p_ in b.get("pairs", []):
            if p_.get("a", {}).get("title") and p_.get("b", {}).get("title"):
                mgr.practice.add(p_["a"], p_["b"], ref=p_.get("ref") or "")
                n += 1
        return web.json_response({"added": n})

    # ---------- report cards ----------
    @routes.get("/api/reports")
    async def reports_view(request):
        def go():
            rows = []
            for j in mgr.jobs.values():
                d = mgr.analysis_of(j)
                if not j.tracks() or len(j.tracks()) < 2:
                    continue
                sm = (d or {}).get("summary")
                rows.append({"id": j.id, "title": j.display_title(), "dj": "Me" if j.mine else (j.uploader or "Unknown DJ"),
                             "mine": bool(j.mine), "when": j.uploaded or j.created, "status": j.status,
                             "analyzing": j.analyzing, "measured": bool(sm), "score": sm and sm["score"],
                             "clean": sm and sm["clean"], "count": sm and sm["count"], "blend": sm and sm["blend_median"],
                             "flags": sm and sm["flags"], "cue_known": sm and sm["cue_known"], "offline": bool(j.offline)})
            rows.sort(key=lambda r: (not r["mine"], not r["measured"], -(r["when"] or 0)))
            dirs = mgr.recording_dirs()
            return {"rows": rows, "watching": mgr.settings.get("watch_recordings", True),
                    "recording_dirs": [str(x) for x in dirs], "recordings": len(mgr.recordings),
                    "unmeasured": len(mgr.learn_all_targets()), "learn": mgr.learn_all}
        return web.json_response(await asyncio.to_thread(go))

    # ---------- crate checker ----------
    @routes.get("/api/crates")
    async def crates_list(request):
        crates = await asyncio.to_thread(mgr.sets_mod.all_crates)
        return web.json_response({"crates": [{"id": c["id"], "name": c["name"], "count": len(c["paths"])} for c in crates]})

    def _crate_songs(crate_id):
        crates = mgr.sets_mod.all_crates()
        c = next((x for x in crates if x["id"] == crate_id), None)
        if not c:
            return None, [], []
        by_path = {s["path"]: s for s in mgr.catalog.load().songs.values()}
        songs, missing = [], []
        for p_ in c["paths"]:
            s_ = by_path.get(p_)
            if s_ and s_ not in songs:
                songs.append(s_)
            elif not s_:
                missing.append(Path(p_).stem)
        return c, songs, missing

    def _checker():
        import checker as ck
        bmod, bl = builder_obj()
        return ck.Checker(bl, mgr.vocal_lines(), mgr.song_lengths(), mgr.matcher())

    @routes.post("/api/crates/check")
    async def crate_check(request):
        b = await request.json()

        def go():
            c, songs, missing = _crate_songs(b.get("id", ""))
            if c is None:
                return None
            if b.get("keys"):
                cat = mgr.catalog.load().songs
                songs = [cat[k] for k in b["keys"] if k in cat]
            ch = _checker()
            res = ch.check(songs)
            if b.get("reorder"):
                new = ch.reorder(songs, b.get("mode", "flow"), bool(b.get("keep_first")))
                res2 = ch.check(new)
                old_pos = {s_["k"]: i for i, s_ in enumerate(songs)}
                for i, r in enumerate(res2["rows"]):
                    r["was"] = old_pos.get(r["k"])
                return {"crate": c["name"], "before": res["summary"], "rows": res2["rows"], "summary": res2["summary"],
                        "missing": missing, "reordered": True}
            return {"crate": c["name"], "rows": res["rows"], "summary": res["summary"], "missing": missing}
        res = await asyncio.to_thread(go)
        if res is None:
            return web.json_response({"error": "Couldn't find that crate."}, status=404)
        return web.json_response(res)

    # ---------- suggested hot cues ----------
    @routes.get("/api/cues/suggest")
    async def cues_suggest(request):
        items = await asyncio.to_thread(mgr.cue_suggestions)
        batches = sorted(({"batch": k, **{x: v[x] for x in ("at", "cues")}, "songs": len(v["files"])}
                          for k, v in mgr.cue_batches.items()), key=lambda x: -x["at"])
        return web.json_response({"items": items, "batches": batches, "serato_open": mgr.serato.serato_running()})

    @routes.post("/api/cues/write")
    async def cues_write(request):
        b = await request.json()
        try:
            res = await asyncio.to_thread(mgr.write_cues, b.get("items", []))
        except RuntimeError as e:
            return web.json_response({"error": str(e)}, status=409)
        return web.json_response(res)

    @routes.post("/api/cues/undo")
    async def cues_undo(request):
        b = await request.json()
        try:
            n = await asyncio.to_thread(mgr.undo_cues, b.get("batch", ""))
        except KeyError:
            return web.json_response({"error": "Nothing to undo for that batch."}, status=404)
        except RuntimeError as e:
            return web.json_response({"error": str(e)}, status=409)
        return web.json_response({"restored": n})

    @routes.get("/api/vocals")
    async def vocals_state(request):
        songs = list(mgr.catalog.load().songs.values())
        missing = await asyncio.to_thread(mgr.vox.missing, songs)
        have = sum(1 for s_ in songs if mgr.vox.get(s_["path"]))
        ph_have = sum(1 for s_ in songs if mgr.phr.get(s_["path"]))
        ph_missing = len(mgr.phr.missing(songs))
        return web.json_response({"enabled": mgr.settings.get("vocal_detection", True), "task": mgr.vox.task,
                                  "measured": have, "total": have + len(missing),
                                  "phrases": {"measured": ph_have, "total": ph_have + ph_missing, "task": mgr.phr.task},
                                  "available": mgr.vocals_mod.available()})

    # ---------- daily Shazam budget ----------
    @routes.get("/api/notify")
    async def notify_get(request):
        st = mgr.settings
        return web.json_response({"settings": {k: st.get(k) for k in mgr.notify_mod.DEFAULTS},
                                  "events": mgr.notify_mod.EVENTS, "log": mgr.notifier.log[-8:][::-1]})

    @routes.post("/api/notify")
    async def notify_set(request):
        b = await request.json()
        st = mgr.settings
        for k, v in b.items():
            if k in mgr.notify_mod.DEFAULTS:
                st[k] = bool(v)
        mgr.save_settings_file()
        return web.json_response({"ok": True})

    @routes.post("/api/notify/test")
    async def notify_test(request):
        b = await request.json()
        ch = "mac"
        lines = mgr.status_text()
        body = "\n".join(lines + [mgr.shazam_line()]) if lines else "Test from MixID. Nothing is scanning right now. " + mgr.shazam_line()
        res = await asyncio.to_thread(mgr.notifier.send, "Test", body, None, ch)
        return web.json_response({"results": res})

    @routes.get("/api/limits")
    async def limits_view(request):
        if request.query.get("refresh") or not getattr(mgr, "limits", None):
            await asyncio.to_thread(mgr.learn_limits)
        lim = mgr.limiter
        return web.json_response({"learned": mgr.limits, "auto": mgr.settings.get("limits_auto", True),
                                  "applied": {"per_min": lim.per_min if lim.cap_enabled else None, "budget": lim.budget,
                                              "cap": lim.cap_enabled}})

    @routes.get("/api/budget")
    async def budget_view(request):
        hist = await asyncio.to_thread(core.USAGE.budget_history, 14)
        blocks = [d["blocked_after"] for d in hist if d["blocked_after"]]
        # suggest staying about 10% under the lowest point where Shazam has blocked you
        suggest = int(min(blocks) * 0.9 // 50 * 50) if blocks else None
        return web.json_response({"state": mgr.limiter.budget_state(), "history": hist, "suggest": suggest,
                                  "lowest_block": min(blocks) if blocks else None})

    @routes.post("/api/budget/push")
    async def budget_push(request):
        b = await request.json() if request.can_read_body else {}
        mgr.limiter.configure_budget(push=bool(b.get("push", True)))
        return web.json_response({"state": mgr.limiter.budget_state()})

    # ---------- transition report ----------
    @routes.get("/api/jobs/{jid}/report")
    async def job_report(request):
        job = job_or_404(request)
        d = mgr.analysis_of(job)
        log = [e for e in await asyncio.to_thread(trans_log) if e["set_id"] == job.id]
        rows = []
        for e in log:
            r = e.get("analysis")
            rows.append({k: e[k] for k in ("id", "at", "at_label", "a", "b", "step", "tempo", "tags")} | {"analysis": r})
        # your own sets over time, to see if you're improving
        trend = []
        if job.mine:
            for j in mgr.jobs.values():
                dj = mgr.analysis_of(j)
                if j.mine and dj and dj.get("summary"):
                    trend.append({"id": j.id, "title": j.display_title(), "when": j.uploaded or j.created,
                                  "score": dj["summary"]["score"], "blend": dj["summary"]["blend_median"],
                                  "clean": dj["summary"]["clean"], "count": dj["summary"]["count"]})
            trend.sort(key=lambda x: x["when"])
        # reference: the DJs you scan, averaged
        refs = []
        for j in mgr.jobs.values():
            dj = mgr.analysis_of(j)
            if not j.mine and dj and dj.get("summary"):
                refs.append(dj["summary"])
        ref = None
        if refs:
            ref = {"score": round(sum(r["score"] for r in refs) / len(refs)),
                   "blend": round(statistics.median([r["blend_median"] for r in refs if r.get("blend_median") is not None] or [0])),
                   "mixes": len(refs)}
        return web.json_response({"analysis": d and {k: d[k] for k in ("at", "summary", "owned_files", "songs")},
                                  "rows": rows, "trend": trend, "dj_reference": ref,
                                  "analyzing": job.analyzing, "error": getattr(job, "analysis_error", ""),
                                  "can_fetch": core.is_url(job.source) or Path(job.source).expanduser().exists()})

    @routes.get("/api/jobs/{jid}/curves")
    async def job_curves(request):
        job = job_or_404(request)
        d = mgr.analysis_of(job) or {}
        k = request.query.get("key", "")
        r = (d.get("results") or {}).get(k)
        if not r or not r.get("curves"):
            raise web.HTTPNotFound()
        return web.json_response({"curves": r["curves"], "cue": r.get("cue"), "beat": r.get("beat"),
                                  "bass_swap_at": r.get("bass_swap_at")})

    # ---------- what's rising ----------
    @routes.get("/api/rising")
    async def rising_view(request):
        import rising
        days = max(7, min(365, int(request.query.get("days", 45))))
        res = await asyncio.to_thread(rising.rising, list(mgr.jobs.values()),
                                      lambda a, t: mgr.songinfo.get(a, t) is not None, days)
        for sng in res["songs"]:
            if not sng["owned"]:
                sng["links"] = mgr.serato.shop_links(sng["artist"], sng["title"])
        res["undated"] = sum(1 for j in mgr.jobs.values() if j.tracks() and not j.uploaded and core.is_url(j.source))
        return web.json_response(res)

    # ---------- coach ----------
    @routes.get("/api/coach")
    async def coach_view(request):
        import coach
        q = request.query
        log = await asyncio.to_thread(trans_log)
        cues = await asyncio.to_thread(mgr.cue_index)
        mine_jobs = [j for j in mgr.jobs.values() if j.mine]
        data = await asyncio.to_thread(coach.build, mgr.catalog, log, list(mgr.sets.sets.values()), mine_jobs, cues,
                                       {it["id"] for it in mgr.practice.items}, mgr.practice.pair_id)
        rows = data["rows"]
        en = await asyncio.to_thread(mgr.energy_scores)
        hc = await asyncio.to_thread(mgr.hot_cues)
        import checker as _ck
        _vl, _lens = await asyncio.to_thread(mgr.vocal_lines), mgr.song_lengths()
        _pm = await asyncio.to_thread(mgr.phrase_map)
        gaps = 0
        for r in rows:
            r["energy"] = en.get(r["k"])
            r["vocal_intro"], r["vocal_outro"] = _ck.vocal_edges(_vl.get(r["k"]), _lens.get(r["k"]))
            r["phrases"] = mgr.phrases_mod.compact(_pm.get(r["k"]))
            r["dur"] = (_pm.get(r["k"]) or {}).get("dur") or _lens.get(r["k"])
            r["hot_cues"] = hc.get(r["k"], [])
            r["cue_gap"] = None
            if r["cues"]:
                # where DJs usually come in, vs your nearest hot cue
                pts = sorted(c["from"] for c in r["cues"])
                usual = pts[len(pts) // 2]
                near = mgr.hotcues_mod.nearest(r["hot_cues"], usual)
                if near is None or abs(near["pos"] - usual) > 4:
                    r["cue_gap"] = {"at": round(usual, 1), "nearest": near and near["pos"]}
                    gaps += 1
        data["summary"]["cue_gaps"] = gaps
        data["summary"]["with_hot_cues"] = sum(1 for r in rows if r["hot_cues"])
        f, text, sort = q.get("filter", ""), q.get("q", "").lower().strip(), q.get("sort", "plays")
        if f == "habit":
            rows = [r for r in rows if r["status"] == "habit"]
        elif f == "dj":
            rows = [r for r in rows if r["dj_outs"]]
        elif f == "cue":
            rows = [r for r in rows if r["cues"]]
        elif f == "cuegap":
            rows = [r for r in rows if r["cue_gap"]]
        elif f == "never":
            rows = [r for r in rows if not r["plays"]]
        elif f == "none":
            rows = [r for r in rows if r["status"] == "none"]
        if text:
            rows = [r for r in rows if text in (r["title"] + " " + r["artist"]).lower()]
        keyf = {"plays": lambda r: (-r["plays"], -r["n_outs"], r["title"].lower()),
                "ideas": lambda r: (-r["dj_outs"], -r["n_outs"], -r["plays"], r["title"].lower()),
                "title": lambda r: r["title"].lower()}.get(sort)
        rows.sort(key=keyf)
        targets = mgr.learn_all_targets()
        return web.json_response({"rows": rows[:int(q.get("limit", 150))], "count": len(rows), "habits": data["habits"],
                                  "summary": data["summary"], "learn": mgr.learn_all,
                                  "unmeasured": len(targets), "measured": sum(1 for j in mgr.jobs.values() if mgr.analysis_of(j)),
                                  "serato": mgr.library.status()["available"]})

    @routes.post("/api/coach/learn")
    async def coach_learn(request):
        b = await request.json() if request.can_read_body else {}
        if b.get("stop"):
            mgr.stop_learn_all()
            return web.json_response({"ok": True})
        if not mgr.start_learn_all():
            return web.json_response({"error": "Already measuring."}, status=409)
        return web.json_response({"ok": True, "learn": mgr.learn_all})

    # ---------- next-song finder ----------
    @routes.get("/api/finder/search")
    async def finder_search(request):
        res = await asyncio.to_thread(mgr.catalog.search, request.query.get("q", ""))
        return web.json_response({"songs": res, "serato": mgr.library.status()["available"]})

    @routes.get("/api/finder")
    async def finder_find(request):
        q = request.query
        tmax = q.get("tempo", "")
        log = await asyncio.to_thread(trans_log)
        res = await asyncio.to_thread(mgr.finder_mod.find, mgr.catalog, log, q.get("artist", ""), q.get("title", ""),
                                      q.get("dir", "next"), qflag(q, "harmonic"), float(tmax) if tmax else None)
        for m in res["missing"]:
            m["links"] = mgr.serato.shop_links(m["artist"], m["title"])
        cues = await asyncio.to_thread(mgr.cue_index)
        from library import song_key as _sk
        res["song"]["cues"] = cues.get(res["song"]["k"], [])
        res["song"]["hot_cues"] = (await asyncio.to_thread(mgr.hot_cues, {res["song"]["k"]})).get(res["song"]["k"], [])
        en = await asyncio.to_thread(mgr.energy_scores)
        res["song"]["energy"] = en.get(res["song"]["k"])
        import checker as _ck
        _vl, _lens = await asyncio.to_thread(mgr.vocal_lines), mgr.song_lengths()
        _e = _ck.vocal_edges(_vl.get(res["song"]["k"]), _lens.get(res["song"]["k"]))
        res["song"]["vocal_intro"], res["song"]["vocal_outro"] = _e
        _M = await asyncio.to_thread(mgr.matcher, log)
        _cat = mgr.catalog.load().songs
        _ph = _M.ph.get(res["song"]["k"])
        res["song"]["phrases"] = mgr.phrases_mod.compact(_ph)
        res["song"]["dur"] = (_ph or {}).get("dur") or res["song"].get("length")
        pids = {it["id"] for it in mgr.practice.items}
        for r in res["proven"] + res["fits"]:
            _a, _b = (res["song"], r) if res["direction"] == "next" else (r, res["song"])
            if _a["k"] in _cat and _b["k"] in _cat:
                r["match"] = _M.score(_cat[_a["k"]], _cat[_b["k"]])
            r["phrases"] = mgr.phrases_mod.compact(_M.ph.get(r["k"]))
            r["dur"] = (_M.ph.get(r["k"]) or {}).get("dur") or r.get("length")
            r["cues"] = cues.get(r["k"], [])
            r["energy"] = en.get(r["k"])
            r["vocal_intro"], r["vocal_outro"] = _ck.vocal_edges(_vl.get(r["k"]), _lens.get(r["k"]))
            a, b = (res["song"], r) if res["direction"] == "next" else (r, res["song"])
            r["in_practice"] = mgr.practice.pair_id(a, b) in pids
        res["fits"].sort(key=lambda r: -(r.get("match") or {}).get("score", 0))
        return web.json_response(res)

    # ---------- practice ----------
    @routes.get("/api/practice")
    async def practice_view(request):
        log = await asyncio.to_thread(trans_log)
        by_id = {e["id"]: e for e in log}
        by_pair = {}
        for e in log:
            by_pair.setdefault(mgr.practice.pair_id(e["a"], e["b"]), []).append(e)
        lib = mgr.library.load()
        out = []
        for it in mgr.practice.items:
            refs = ([by_id[it["ref"]]] if it.get("ref") in by_id else []) + by_pair.get(it["id"], [])
            ref = next((e for e in refs if e.get("preview") and e["preview"].get("playable", True)), None)
            si_a, si_b = mgr.songinfo.get(it["a"]["artist"], it["a"]["title"]), mgr.songinfo.get(it["b"]["artist"], it["b"]["title"])
            ka, kb = si_a and si_a["key"], si_b and si_b["key"]
            ba, bb = si_a and si_a["bpm"], si_b and si_b["bpm"]
            out.append({**it, "own_a": si_a is not None, "own_b": si_b is not None,
                        "key_a": ka, "key_b": kb, "bpm_a": ba, "bpm_b": bb,
                        "step": mgr.insights.key_step(ka, kb), "tempo": mgr.insights.tempo_change(ba, bb),
                        "ref": ref, "tags": sorted({t for e in refs for t in e["tags"]}),
                        "seen": len({e["id"] for e in refs})})
        starred = sum(1 for e in log if e["fav"] and mgr.practice.pair_id(e["a"], e["b"]) not in {i["id"] for i in mgr.practice.items})
        return web.json_response({"items": out, "starred_new": starred, "serato": mgr.library.status()})

    @routes.post("/api/practice")
    async def practice_add(request):
        b = await request.json()
        if b.get("starred"):
            log = await asyncio.to_thread(trans_log)
            n = 0
            have = {i["id"] for i in mgr.practice.items}
            for e in log:
                if e["fav"] and mgr.practice.pair_id(e["a"], e["b"]) not in have:
                    mgr.practice.add(e["a"], e["b"], ref=e["id"])
                    have.add(mgr.practice.pair_id(e["a"], e["b"]))
                    n += 1
            return web.json_response({"added": n})
        a, bb = b.get("a") or {}, b.get("b") or {}
        if not a.get("title") or not bb.get("title"):
            return web.json_response({"error": "Need both songs."}, status=400)
        it = mgr.practice.add(a, bb, ref=b.get("ref", ""))
        return web.json_response({"ok": True, "item": it, "count": len(mgr.practice.items)})

    @routes.post("/api/practice/update")
    async def practice_update(request):
        b = await request.json()
        try:
            mgr.practice.update(b.get("id", ""), b.get("action", ""), note=b.get("note"))
        except KeyError:
            return web.json_response({"error": "That pair isn't in your practice list."}, status=404)
        return web.json_response({"ok": True})

    @routes.post("/api/practice/crate")
    async def practice_crate(request):
        b = await request.json() if request.can_read_body else {}
        tracks, missing = await asyncio.to_thread(mgr.practice.crate_tracks, mgr.library, bool(b.get("include_nailed")))
        if not tracks:
            return web.json_response({"error": "None of these songs are in your Serato library yet."}, status=400)
        try:
            res = await asyncio.to_thread(mgr.serato.write_crate, b.get("name") or "Practice", tracks,
                                          core.HOME / "serato_backups")
        except Exception as e:
            return web.json_response({"error": str(e)}, status=409)
        res["count"] = len(list(dict.fromkeys(t["path"] for t in tracks)))
        res["missing"] = missing
        return web.json_response(res)

    @routes.get("/api/jobs/{jid}/flow")
    async def flow(request):
        job = job_or_404(request)
        en = await asyncio.to_thread(mgr.energy_scores)
        return web.json_response(await asyncio.to_thread(mgr.insights.mix_flow, job, mgr.songinfo, en))

    @routes.get("/api/insights")
    async def insights_view(request):
        q = request.query
        ideas = await asyncio.to_thread(mgr.insights.transition_ideas, list(mgr.jobs.values()), mgr.songinfo, q.get("dj", ""))
        if q.get("ready") == "1":
            ideas = [i for i in ideas if i["ready"]]
        if q.get("harmonic") == "1":
            ideas = [i for i in ideas if i["step"] in mgr.insights.HARMONIC]
        if q.get("min"):
            ideas = [i for i in ideas if i["count"] >= int(q["min"])]
        return web.json_response({"ideas": ideas[:300], "total": len(ideas), "serato": mgr.songinfo.available,
                                  "djs": mgr.lib_mod.djs(mgr.jobs.values())})

    @routes.get("/api/djs")
    async def djs_view(_):
        return web.json_response({"djs": await asyncio.to_thread(mgr.insights.dj_profiles, list(mgr.jobs.values()), mgr.songinfo),
                                  "serato": mgr.songinfo.available})

    @routes.get("/api/memory")
    async def memory_get(_):
        return web.json_response(await asyncio.to_thread(mgr.memory_state))

    @routes.post("/api/memory")
    async def memory_post(request):
        b = await request.json()
        a = b.get("action")
        mem = core.get_memory()
        if a in ("enable", "disable"):
            core.MEMORY_ON = a == "enable"
            mgr.settings["memory_enabled"] = core.MEMORY_ON
            mgr.save_settings_file()
        elif not mem:
            return web.json_response({"error": "Song memory needs the numpy package. Reopen MixID to finish setup."}, status=400)
        elif a in ("learn_past", "learn_owned"):
            if mgr.mem_task and not mgr.mem_task.get("finished"):
                return web.json_response({"error": "Memory is already learning. Give it a minute."}, status=409)
            asyncio.get_running_loop().create_task(mgr.learn_past() if a == "learn_past" else mgr.learn_owned())
        elif a == "clear":
            await asyncio.to_thread(mem.clear)
        return web.json_response(await asyncio.to_thread(mgr.memory_state))

    @routes.get("/api/diagnostics")
    async def diagnostics(_):
        return web.Response(text=await build_diagnostics(), content_type="text/plain")

    async def build_diagnostics():
        import platform, re as _re
        def run(*cmd):
            try:
                return subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout.strip()
            except Exception as e:
                return f"({e.__class__.__name__})"
        lines = [f"MixID {APP_VERSION} diagnostics, {__import__('time').strftime('%Y-%m-%d %H:%M %Z')}", ""]
        lines.append(f"macOS: {run('sw_vers', '-productVersion') or platform.platform()}  ({platform.machine()})")
        lines.append(f"Python: {platform.python_version()}")
        try:
            import shazamio, importlib.metadata as md
            lines.append(f"shazamio: {md.version('shazamio')}  hidden retries off: {not getattr(mgr._engine, 'hidden_retries', False) if mgr._engine else 'engine not started'}")
        except Exception as e:
            lines.append(f"shazamio: not importable ({e})")
        lines.append(f"yt-dlp: {await mgr.updater.version()}  update state: {mgr.updater.info()}")
        lines.append(f"ffmpeg: {(run('ffmpeg', '-version').splitlines() or ['missing'])[0][:80]}")
        safe = {k: v for k, v in mgr.settings.items() if k not in ("spotify_client_id", "bookmark_token")}
        lines.append(f"Settings: {json.dumps(safe)}")
        lines.append(f"Spotify: {mgr.spotify_state()['connected'] and 'connected' or 'not connected'}   port: {mgr.port}")
        lim = mgr.limiter
        try:
            lines.append(f"Song memory: {mgr.memory_state()}")
        except Exception as e:
            lines.append(f"Song memory: error {e}")
        lines.append(f"Pacing: gap {lim.gap}s (start {lim.base}s, auto {lim.auto})  note: {lim.note or '-'}")
        u = core.USAGE.summary()
        lines.append(f"Song memory answered: today {u.get('memory', {}).get('today', {})}, week {u.get('memory', {}).get('week', {})}")
        lines.append(f"Hide songs heard once: {bool(mgr.settings.get('hide_single'))}")
        lines.append(f"Shazam today: {u['shazam']['today']}  week: {u['shazam']['week']}  health: {u['health']}  "
                     f"avg answer: {u['avg_ms']}ms  pace: {u['pace_per_min']}/min")
        lines += ["", "Sessions:"]
        for j in sorted(mgr.jobs.values(), key=lambda j: j.created, reverse=True)[:15]:
            sm = j.summary()
            lines.append(f"  [{j.status}] {j.display_title()[:60]} | {sm['duration_str']} long | {sm['done']}/{sm['total']} checks, "
                         f"{sm['tracks']} tracks ({sm['single_hits']} heard once, {sm['to_check']} flagged), "
                         f"{sm['memory_checks']} from memory, {len(j.deferred)} set aside | fails {j.fail_count}, mode {j.mode}, "
                         f"creator {sm['creator']}{' | ERROR: ' + j.error if j.error else ''}")
        lines += ["", "Recent lookup errors:"]
        errs = [e for e in core.USAGE._iter() if e.get("result") in ("fail", "throttled")][-15:]
        lines += [f"  {__import__('time').strftime('%m-%d %H:%M:%S', __import__('time').localtime(e['t']))} {e.get('result')} {e.get('status')} {e.get('err', '')[:110]}" for e in errs] or ["  none"]
        lines.append(f"Health check: {json.dumps({k: v for k, v in mgr.health.items() if k != 'at'})}")
        lines.append(f"Background worker: engine {mgr.worker.engine or 'not used yet'}, restarts {mgr.worker.restarts}")
        cl = core.HOME / "crash.log"
        if cl.exists():
            ctail = cl.read_text(errors="ignore").splitlines()[-40:]
            lines += ["", "crash.log (last 40 lines):"] + ["  " + l[:200] for l in ctail]
        log = core.HOME / "app.log"
        if log.exists():
            tail = log.read_text(errors="ignore").splitlines()[-60:]
            lines += ["", "app.log (last 60 lines):"] + ["  " + l[:200] for l in tail]
        text = "\n".join(lines)
        return _re.sub(r"/Users/[^/\s]+", "/Users/~", text)

    @routes.post("/api/rest/skip")
    async def rest_skip(_):
        mgr.limiter.end_rest(probe=True)
        return web.json_response(mgr.limiter.state())

    @routes.post("/api/ytdlp/update")
    async def ytdlp_update(_):
        res = await mgr.updater.update("manual")
        return web.json_response(res)

    @routes.get("/api/bookmarklet")
    async def bookmarklet(_):
        tok = mgr.settings["bookmark_token"]
        code = ("javascript:(()=>{window.open('http://127.0.0.1:%d/add?token=%s&url='+encodeURIComponent(location.href),"
                "'mixid','width=440,height=300')})()" % (mgr.port, tok))
        return web.json_response({"code": code, "port_ok": mgr.port == PREFERRED_PORT})

    @routes.get("/add")
    async def add_page(request):
        q = request.query
        page = """<!doctype html><html><head><meta charset=utf-8><title>MixID</title></head><body style="margin:0;font:15px -apple-system,sans-serif;background:#12131b;color:#e9eaf2;
          display:flex;align-items:center;justify-content:center;height:100vh;text-align:center"><div style="padding:20px;max-width:380px">{}</div>{}</body></html>"""
        if q.get("token") != mgr.settings.get("bookmark_token"):
            return web.Response(text=page.format("<h3>Link not recognized</h3><p style='color:#9096ad'>Set up the Send to MixID button again from the MixID app.</p>", ""), content_type="text/html", status=403)
        url = q.get("url", "").strip()
        if not core.is_url(url) or not ("youtube.com" in url or "youtu.be" in url or "soundcloud.com" in url or "mixcloud.com" in url):
            return web.Response(text=page.format("<h3>Open a mix first</h3><p style='color:#9096ad'>Use the button on a YouTube, SoundCloud or Mixcloud page.</p>", ""), content_type="text/html")
        if core.collection_kind(url):
            try:
                title, vids = await core.expand_collection(url)
            except Exception:
                return web.Response(text=page.format("<h3>Couldn't read that playlist</h3>", ""), content_type="text/html")
            known = {core.video_id(j.source) for j in mgr.jobs.values()}
            fresh = [u for u, _ in vids if core.video_id(u) not in known]
            if not fresh:
                return web.Response(text=page.format(f"<h3>Already queued</h3><p style='color:#9096ad'>All {len(vids)} videos are already in MixID.</p>", ""), content_type="text/html")
            body = (f"<h3>{len(fresh)} mixes in this {('channel' if core.collection_kind(url) == 'channel' else 'playlist')}</h3>"
                    f"<p style='color:#9096ad'>{web_escape(title)}</p><button id=go style='font:inherit;padding:8px 16px;border:0;border-radius:8px;"
                    f"background:linear-gradient(135deg,#7aa7ff,#c58cff);font-weight:600;cursor:pointer'>Queue all {len(fresh)}</button>")
            script = ("<script>document.getElementById('go').onclick=async()=>{await fetch('/api/jobs',{method:'POST',headers:{'Content-Type':'application/json'},"
                      "body:JSON.stringify({source:%s,confirmed:true})});document.body.firstElementChild.innerHTML='<h3>Queued \u2713</h3>';setTimeout(()=>window.close(),1500)}</script>"
                      % json.dumps("\n".join(fresh)))
            return web.Response(text=page.format(body, script), content_type="text/html")
        dup = next((j for j in mgr.jobs.values() if core.video_id(j.source) and core.video_id(j.source) == core.video_id(url)), None)
        if dup:
            return web.Response(text=page.format(f"<h3>Already in MixID</h3><p style='color:#9096ad'>{web_escape(dup.display_title())} ({dup.status})</p>",
                                                 "<script>setTimeout(()=>window.close(),2500)</script>"), content_type="text/html")
        job = mgr.add(url, float(mgr.settings["default_interval"]), mgr.settings.get("default_mode", "smart"))
        return web.Response(text=page.format("<h3>Added to MixID \u2713</h3><p style='color:#9096ad'>It's queued. You can close this window.</p>",
                                             "<script>setTimeout(()=>window.close(),2000)</script>"), content_type="text/html")

    @routes.post("/api/spotify/config")
    async def spotify_config(request):
        body = await request.json()
        mgr.settings["spotify_client_id"] = str(body.get("client_id", "")).strip()
        mgr.save_settings()
        return web.json_response(mgr.spotify_state())

    @routes.post("/api/spotify/connect")
    async def spotify_connect(_):
        sp = mgr.spotify
        if not sp:
            return web.json_response({"error": "Add your Spotify Client ID first."}, status=400)
        url = sp.login_url()
        opened = False
        if sys.platform == "darwin":
            subprocess.Popen(["open", url])
            opened = True
        return web.json_response({"url": url, "opened": opened})

    @routes.post("/api/spotify/disconnect")
    async def spotify_disconnect(_):
        if mgr.spotify:
            mgr.spotify.disconnect()
        return web.json_response(mgr.spotify_state())

    @routes.get("/spotify/callback")
    async def spotify_callback(request):
        q = request.query
        page = """<html><body style="font:16px -apple-system,sans-serif;background:#12131b;color:#e9eaf2;
                  display:flex;align-items:center;justify-content:center;height:90vh;text-align:center">
                  <div><h2>{}</h2><p style="color:#9096ad">{}</p></div></body></html>"""
        if q.get("error") or not mgr.spotify:
            return web.Response(text=page.format("Spotify wasn't connected", q.get("error", "")), content_type="text/html")
        from spotify import SpotifyError
        try:
            await mgr.spotify.finish_login(q.get("code", ""), q.get("state", ""))
        except SpotifyError as e:
            return web.Response(text=page.format("Spotify wasn't connected", str(e)), content_type="text/html")
        return web.Response(text=page.format("Spotify connected", "You can close this tab and go back to MixID."),
                            content_type="text/html")

    @routes.post("/api/settings")
    async def settings(request):
        body = await request.json()
        if "max_concurrent" in body:
            mgr.settings["max_concurrent"] = max(1, min(5, int(body["max_concurrent"])))
        if "delay" in body:
            mgr.settings["delay"] = max(0.5, min(10, float(body["delay"])))
        for k in ("night_start", "night_end"):
            if k in body and __import__("re").match(r"^\d{1,2}:\d{2}$", str(body[k])):
                mgr.settings[k] = body[k]
        if "hide_single" in body:
            mgr.settings["hide_single"] = bool(body["hide_single"])
            core.MIN_HITS = 2 if mgr.settings["hide_single"] else 1
        if "rest_enabled" in body:
            mgr.settings["rest_enabled"] = bool(body["rest_enabled"])
        for k, lo, hi in (("rest_start_min", 1, 120), ("rest_max_min", 5, 480), ("rest_trigger", 2, 30)):
            if k in body:
                mgr.settings[k] = max(lo, min(hi, int(float(body[k]))))
        if mgr.settings["rest_max_min"] < mgr.settings["rest_start_min"]:
            mgr.settings["rest_max_min"] = mgr.settings["rest_start_min"]
        if "auto_slowdown" in body:
            mgr.settings["auto_slowdown"] = bool(body["auto_slowdown"])
        if "vocal_detection" in body:
            mgr.settings["vocal_detection"] = bool(body["vocal_detection"])
        if "watch_recordings" in body:
            mgr.settings["watch_recordings"] = bool(body["watch_recordings"])
        if "memory_auto_library" in body:
            mgr.settings["memory_auto_library"] = bool(body["memory_auto_library"])
        if "budget_enabled" in body:
            mgr.settings["budget_enabled"] = bool(body["budget_enabled"])
        if "daily_budget" in body:
            mgr.settings["daily_budget"] = max(50, min(20000, int(float(body["daily_budget"]))))
        if "daily_budget" in body:
            mgr.settings["limits_auto"] = False          # typing your own budget means you're choosing the numbers
        if "limits_auto" in body:
            mgr.settings["limits_auto"] = bool(body["limits_auto"])
        if "per_min" in body:
            mgr.settings["per_min"] = max(1, min(30, int(float(body["per_min"]))))
            mgr.settings["limits_auto"] = False
        if "per_min_cap" in body:
            mgr.settings["per_min_cap"] = bool(body["per_min_cap"])
        if "learn_previews" in body:
            mgr.settings["learn_previews"] = bool(body["learn_previews"])
        if "warmup_enabled" in body:
            mgr.settings["warmup_enabled"] = bool(body["warmup_enabled"])
        if "warmup_gap" in body:
            mgr.settings["warmup_gap"] = max(5, min(300, int(float(body["warmup_gap"]))))
        if "budget_enabled" in body or "daily_budget" in body or "warmup_enabled" in body or "warmup_gap" in body or "limits_auto" in body or "per_min" in body or "per_min_cap" in body:
            mgr.apply_rest_settings()
        if "analyze_after_scan" in body:
            mgr.settings["analyze_after_scan"] = bool(body["analyze_after_scan"])
        if body.get("default_mode") in ("smart", "fast", "thorough"):
            mgr.settings["default_mode"] = body["default_mode"]
        if "default_interval" in body:
            mgr.settings["default_interval"] = float(body["default_interval"])
        mgr.save_settings()
        mgr.pump()
        return web.json_response(mgr.settings)

    @routes.post("/api/open-folder")
    async def open_folder(_):
        core.OUT_DIR.mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(core.OUT_DIR)])
        return web.json_response({"ok": True})

    @routes.post("/api/quit")
    async def quit_(_):
        quit_event.set()
        return web.json_response({"ok": True})

    # ---------- install an update from a zip ----------
    @routes.post("/api/update/install")
    async def update_install(request):
        import sys as _sys
        import zipfile
        if _sys.platform != "darwin":
            return web.json_response({"error": "Updating from a zip only works on a Mac."}, status=400)
        app_dir = Path(__file__).resolve().parents[2]
        if app_dir.suffix != ".app":
            return web.json_response({"error": "MixID isn't running from an app bundle, so it can't replace itself."}, status=400)
        reader = await request.multipart()
        part = await reader.next()
        fname = (part.filename or "").lower() if part else ""
        if not part or not fname.endswith((".zip", ".dmg")):
            return web.json_response({"error": "Pick the MixID .dmg (or .zip) file."}, status=400)
        up = core.HOME / "update"
        if up.exists():
            shutil.rmtree(up, ignore_errors=True)
        up.mkdir(parents=True)
        zp = up / ("new.dmg" if fname.endswith(".dmg") else "new.zip")
        with open(zp, "wb") as f:
            while chunk := await part.read_chunk(1 << 20):
                f.write(chunk)

        def stage():
            st = up / "stage"
            st.mkdir()
            if zp.suffix == ".dmg":
                mnt = up / "mnt"
                mnt.mkdir()
                r = subprocess.run(["hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", str(mnt),
                                    str(zp)], capture_output=True, timeout=120)
                if r.returncode != 0:
                    raise ValueError("Couldn't open that DMG.")
                try:
                    src = mnt / "MixID.app"
                    if not src.exists():
                        raise ValueError("That DMG doesn't contain MixID.app.")
                    subprocess.run(["ditto", str(src), str(st / "MixID.app")], check=True, timeout=300)
                finally:
                    subprocess.run(["hdiutil", "detach", "-force", str(mnt)], capture_output=True, timeout=60)
            else:
                if not zipfile.is_zipfile(zp):
                    raise ValueError("That file isn't a zip.")
                r = subprocess.run(["ditto", "-x", "-k", str(zp), str(st)], capture_output=True)   # keeps permissions
                if r.returncode != 0:
                    raise ValueError("Couldn't unpack the zip.")
            apps = [a for a in st.rglob("MixID.app") if (a / "Contents" / "Resources" / "server.py").exists()]
            if not apps:
                raise ValueError("That zip doesn't contain MixID.app.")
            new = apps[0]
            m = __import__("re").search(r'APP_VERSION = "([^"]+)"', (new / "Contents/Resources/server.py").read_text(errors="ignore"))
            return new, (m.group(1) if m else "?")
        try:
            new_app, ver = await asyncio.to_thread(stage)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        prev = core.HOME / "previous"
        script = up / "apply.sh"
        script.write_text(f"""#!/bin/bash
# waits for MixID to quit, swaps in the new app (keeping the old one in {prev}), and reopens it
while kill -0 {os.getpid()} 2>/dev/null; do sleep 0.5; done
rm -rf "{prev}/MixID.app"; mkdir -p "{prev}"
if mv "{app_dir}" "{prev}/MixID.app"; then
  if ! mv "{new_app}" "{app_dir}"; then mv "{prev}/MixID.app" "{app_dir}"; fi
fi
xattr -dr com.apple.quarantine "{app_dir}" 2>/dev/null
open "{app_dir}"
""")
        script.chmod(0o755)
        subprocess.Popen(["/bin/bash", str(script)], start_new_session=True, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        asyncio.get_running_loop().call_later(1.5, quit_event.set)
        return web.json_response({"ok": True, "version": ver, "current": APP_VERSION})

    @routes.get("/api/health")
    async def health_get(request):
        if request.query.get("refresh"):
            await asyncio.to_thread(mgr.self_check)
        return web.json_response({**mgr.health, "worker_engine": mgr.worker.engine, "worker_restarts": mgr.worker.restarts})

    @web.middleware
    async def errors_mw(request, handler):
        try:
            return await handler(request)
        except web.HTTPException:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as e:
            mgr.crash_note(f"request {request.method} {request.path}", e)
            return web.json_response({"error": f"Something went wrong ({type(e).__name__}). It's in the crash log."}, status=500)

    app = web.Application(middlewares=[errors_mw], client_max_size=200 * 1024 * 1024)
    app.add_routes(routes)
    return app


def free_port(start=8765):
    for p in range(start, start + 30):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    raise RuntimeError("No free port")


def _mixid_state(port):
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2) as r:
            d = json.loads(r.read())
            return d if "version" in d else None
    except Exception:
        return None


def _port_pid(port):
    try:
        out = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], capture_output=True, text=True,
                             timeout=5).stdout.split()
        return int(out[0]) if out else None
    except Exception:
        return None


def _end_children():
    """Stop anything MixID started (ffmpeg, yt-dlp, the background worker, caffeinate)."""
    me = str(os.getpid())
    for sig in ("-TERM", "-KILL"):
        try:
            subprocess.run(["pkill", sig, "-P", me], capture_output=True, timeout=3)
        except Exception:
            pass
        time.sleep(0.3)


def _mixid_running(port):
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1.5) as r:
            return "version" in json.loads(r.read())
    except Exception:
        return False


def _wait_for_port(port, seconds=15):
    """A MixID that's still saving and shutting down can hold the port for a few seconds."""
    import time as _t
    end = _t.time() + seconds
    while _t.time() < end:
        with socket.socket() as s_:
            try:
                s_.bind(("127.0.0.1", port))
                return True
            except OSError:
                pass
        st = _mixid_state(port)
        if st and not st.get("closing"):
            return False
        _t.sleep(0.5)
    return False


def main(engine_factory=core.make_engine):
    ap = argparse.ArgumentParser()
    ap.add_argument("--browser", action="store_true", help="open in the browser instead of a window")
    ap.add_argument("--headless", action="store_true", help="don't open anything (testing)")
    ap.add_argument("--port", type=int, default=0)
    args = ap.parse_args()

    if not args.port and not args.headless:
        st = _mixid_state(PREFERRED_PORT)
        if st and not st.get("closing"):
            print("MixID is already running; showing it instead of starting a second copy.", flush=True)
            webbrowser.open(f"http://127.0.0.1:{PREFERRED_PORT}/")
            return
        if not _wait_for_port(PREFERRED_PORT, 8):
            # an old copy is stuck quitting (or hung): end it so this one can start cleanly
            pid = (st or {}).get("pid") or _port_pid(PREFERRED_PORT)
            if pid and pid != os.getpid():
                print(f"Ending a stuck MixID (pid {pid}).", flush=True)
                try:
                    os.kill(int(pid), 9)
                except OSError:
                    pass
                _wait_for_port(PREFERRED_PORT, 5)
    loop = asyncio.new_event_loop()
    quit_event = threading.Event()
    holder = {}

    async def boot():
        mgr = Manager(engine_factory)
        try:
            import webview  # noqa
            has_window = not (args.browser or args.headless)
        except ImportError:
            has_window = False
        mode = "window" if has_window else "browser"
        runner = web.AppRunner(make_app(mgr, mode, quit_event), access_log=None)
        await runner.setup()
        port = args.port or free_port(PREFERRED_PORT)
        mgr.port = port
        await web.TCPSite(runner, "127.0.0.1", port).start()
        holder.update(mgr=mgr, runner=runner, port=port, mode=mode)
        asyncio.get_running_loop().create_task(mgr.updater.maybe_update())
        asyncio.get_running_loop().create_task(mgr.tick())
        asyncio.get_running_loop().create_task(mgr.backfill_uploaders())
        asyncio.get_running_loop().create_task(mgr.auto_learn_library())
        asyncio.get_running_loop().create_task(mgr.background_library())
        asyncio.get_running_loop().create_task(mgr.limits_loop())
        asyncio.get_running_loop().create_task(mgr.notify_loop())
        asyncio.get_running_loop().create_task(mgr.preview_loop())
        asyncio.get_running_loop().create_task(mgr.stability_loop())
        loop_ = asyncio.get_running_loop()
        loop_.set_exception_handler(lambda l, ctx: mgr.crash_note("background task error: " + str(ctx.get("message")),
                                                                 ctx.get("exception")))
        asyncio.get_running_loop().create_task(mgr.watch_recordings())

    import signal
    for sig in (signal.SIGTERM, signal.SIGHUP):          # logout, restart, or `kill`: quit the same clean way
        try:
            signal.signal(sig, lambda *_: quit_event.set())
        except (ValueError, OSError):
            pass
    threading.Thread(target=loop.run_forever, daemon=True).start()
    asyncio.run_coroutine_threadsafe(boot(), loop).result(15)
    url = f"http://127.0.0.1:{holder['port']}/"
    print(f"MixID running at {url}", flush=True)

    try:
        if holder["mode"] == "window":
            import webview
            win = webview.create_window("MixID", url, width=1040, height=800, min_size=(760, 560))
            threading.Thread(target=lambda: (quit_event.wait(), win.destroy()), daemon=True).start()

            def on_closing():
                # start saving the moment the window starts closing, while the app still responds
                holder["saving"] = asyncio.run_coroutine_threadsafe(holder["mgr"].shutdown(), loop)
            try:
                win.events.closing += on_closing
            except Exception:
                pass
            webview.start()
        else:
            if not args.headless:
                webbrowser.open(url)
            quit_event.wait()
    except KeyboardInterrupt:
        pass
    finally:
        print("Saving and shutting down...", flush=True)
        try:
            fut = holder.get("saving") or asyncio.run_coroutine_threadsafe(holder["mgr"].shutdown(), loop)
            fut.result(6)
        except Exception as e:
            print(f"Shutdown didn't finish cleanly: {e!r}", flush=True)
        try:
            asyncio.run_coroutine_threadsafe(holder["runner"].cleanup(), loop).result(2)
        except Exception:
            pass
        _end_children()
        print("Closed.", flush=True)
        sys.stdout.flush()
        os._exit(0)     # don't wait on background threads (a long ffmpeg or learning step); everything is saved


if __name__ == "__main__":
    main()
