"""
Status updates as Mac notifications.

Events (each can be switched off): a scan finished, a report card is ready, Shazam paused (budget or
block) and picked back up, a batch finished. While anything is running, one status update every
20 minutes; that's the only repeating update.
"""

import subprocess
import time

EVENTS = {"scan_done": "A mix finishes scanning", "report": "A report card is ready",
          "shazam": "Shazam pauses or picks back up", "batch": "A batch finishes (learning, vocals, phrases)",
          "status": "Status of running scans every 20 minutes"}
STATUS_EVERY = 20 * 60
DEFAULTS = {"notify_mac": True, **{f"ev_{k}": True for k in EVENTS}}


def _osa(script, *args):
    r = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "osascript failed").strip()[:200])


def send_mac(title, body):
    _osa('on run argv\n display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"\nend run',
         title, body)


class Notifier:
    def __init__(self, settings):
        self.s = settings
        self.log = []          # recent sends: {t, title, body, results}

    def enabled(self, event):
        return self.s.get(f"ev_{event}", True) and self.any_channel()

    def any_channel(self):
        return bool(self.s.get("notify_mac"))

    def send(self, title, body, event=None, only=None, tags=None):
        """Send on every channel that's on (or just `only`). Returns {channel: "ok" | error}."""
        if event and not self.enabled(event):
            return {}
        out = {}
        chans = [only] if only else (["mac"] if self.s.get("notify_mac") else [])
        for c in chans:
            try:
                send_mac(title, body)
                out[c] = "ok"
            except Exception as e:
                out[c] = str(e)[:200]
        self.log.append({"t": time.time(), "title": title, "body": body, "results": out, "event": event})
        self.log = self.log[-30:]
        return out


def plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"
