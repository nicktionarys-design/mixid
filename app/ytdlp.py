"""
Keeping yt-dlp working. YouTube changes often and yt-dlp ships fixes within days,
so an old copy is the most common reason downloads suddenly fail.

- once a week (and at most once per app launch) MixID updates yt-dlp in the background
- if a download fails with a known "yt-dlp is out of date" error, it updates right
  away and retries once
"""

import asyncio
import json
import re
import shutil
import time
from pathlib import Path
import safeio

WEEK = 7 * 86400
BREAKAGE = re.compile(
    r"Unable to extract|Sign in to confirm|HTTP Error 403|nsig|player response|Requested format is not available|"
    r"This video is unavailable|Precondition check failed|n challenge|signature extraction failed|"
    r"Unsupported URL|please report this issue",
    re.I)


class Updater:
    def __init__(self, state_file: Path):
        self.state_file = state_file
        self.state = {}
        if state_file.exists():
            try:
                self.state = json.loads(state_file.read_text())
            except ValueError:
                self.state = {}
        self._lock = asyncio.Lock()
        self.running = False

    def _save(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.state_file, json.dumps(self.state))

    async def version(self):
        if not shutil.which("yt-dlp"):
            return None
        try:
            p = await asyncio.create_subprocess_exec("yt-dlp", "--version", stdout=asyncio.subprocess.PIPE,
                                                     stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), 20)
            return out.decode().strip() or None
        except Exception:
            return None

    async def _run(self, *cmd, timeout=600):
        p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(p.communicate(), timeout)
        except asyncio.TimeoutError:
            p.kill()
            return 1, "timed out"
        return p.returncode, out.decode(errors="ignore")[-600:]

    async def update(self, reason="weekly"):
        """Update yt-dlp the way it was installed. Returns a short status dict."""
        async with self._lock:
            self.running = True
            before = await self.version()
            try:
                exe = shutil.which("yt-dlp") or ""
                brew = shutil.which("brew")
                if brew and ("/Cellar/" in str(Path(exe).resolve()) or "homebrew" in exe):
                    code, out = await self._run(brew, "upgrade", "yt-dlp")
                    # "already installed" / "latest version" counts as success
                    ok = code == 0 or "already installed" in out or "latest" in out
                elif exe:
                    code, out = await self._run(exe, "-U")
                    ok = code == 0
                else:
                    ok, out = False, "yt-dlp is not installed"
            finally:
                self.running = False
            after = await self.version()
            self.state.update(last_check=time.time(), last_result="ok" if ok else "failed",
                              last_output=out[-300:], reason=reason, version=after)
            if before and after and before != after:
                self.state["last_update"] = time.time()
                self.state["updated_from"] = before
            self._save()
            return {"ok": ok, "before": before, "after": after}

    def due(self):
        return time.time() - self.state.get("last_check", 0) > WEEK

    async def maybe_update(self):
        if self.due():
            try:
                await self.update("weekly")
            except Exception:
                pass

    def info(self):
        s = dict(self.state)
        s.pop("last_output", None)
        s["updating"] = self.running
        return s


UPDATER = None


def updater(home: Path):
    global UPDATER
    if UPDATER is None:
        UPDATER = Updater(home / "ytdlp.json")
    return UPDATER


def looks_outdated(err: str) -> bool:
    return bool(BREAKAGE.search(err or ""))
