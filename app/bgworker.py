"""
Background worker: heavy measuring (vocals, phrases, energy) runs in a separate, low-priority process.

Why a separate process:
  * Low priority: macOS runs it at background QoS (taskpolicy -b), so scans and the app stay quick.
  * Isolation: if a model crashes or hangs on a weird file, the app keeps running. A request that
    takes too long is killed and the worker restarts for the next song.

Protocol: one JSON request per line on stdin, one JSON reply per line on the original stdout.
"""

import json
import os
import platform
import selectors
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


# ---------------- parent side ----------------

class Worker:
    def __init__(self, home, log=None):
        self.home = str(home)
        self.proc = None
        self.lock = threading.Lock()
        self.log = log or (lambda m: None)
        self.restarts = 0
        self.engine = None              # which vocal engine the worker reported ("mlx" or "onnx")
        self.no_mlx = False             # set after GPU jobs hang: restart the worker on the CPU model

    def _cmd(self):
        cmd = [sys.executable, str(HERE / "bgworker.py"), "--serve", self.home]
        if sys.platform == "darwin" and shutil.which("taskpolicy"):
            return ["taskpolicy", "-b"] + cmd              # background QoS: CPU, disk and GPU yield to everything else
        if shutil.which("nice"):
            return ["nice", "-n", "15"] + cmd
        return cmd

    def _start(self):
        env = {**os.environ, **({"MIXID_NO_MLX": "1"} if self.no_mlx else {})}
        self.proc = subprocess.Popen(self._cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1, cwd=str(HERE), env=env)

    def stop(self):
        p, self.proc = self.proc, None
        if p and p.poll() is None:
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:
                pass

    def call(self, kind, args, timeout=300):
        """Run one job in the worker; returns its result or raises RuntimeError/TimeoutError."""
        with self.lock:
            for attempt in (1, 2):
                if self.proc is None or self.proc.poll() is not None:
                    if self.proc is not None:
                        self.restarts += 1
                        self.log(f"background worker exited (code {self.proc.returncode}); restarting")
                    self._start()
                try:
                    self.proc.stdin.write(json.dumps({"kind": kind, "args": args}) + "\n")
                    self.proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    self.stop()
                    continue
                line = self._readline(timeout)
                if line is None:                                    # hung: kill it, next call starts a fresh one
                    self.log(f"background {kind} job timed out after {timeout}s: {args.get('path', '')}")
                    self.stop()
                    self.restarts += 1
                    raise TimeoutError(f"{kind} took longer than {timeout}s")
                if line == "":
                    self.stop()                                     # died mid-job (crash); retry once
                    if attempt == 1:
                        continue
                    raise RuntimeError(f"background worker crashed on {kind}")
                rep = json.loads(line)
                if rep.get("engine"):
                    self.engine = rep["engine"]
                if not rep.get("ok"):
                    raise RuntimeError(rep.get("error", "failed"))
                return rep.get("result")
            raise RuntimeError("background worker unavailable")

    def _readline(self, timeout):
        sel = selectors.DefaultSelector()
        sel.register(self.proc.stdout, selectors.EVENT_READ)
        try:
            if not sel.select(timeout):
                return None
            return self.proc.stdout.readline()
        finally:
            sel.close()


# ---------------- worker side ----------------

def _mlx_ok():
    return sys.platform == "darwin" and platform.machine() == "arm64"


class _Engines:
    def __init__(self, home):
        self.home = Path(home)
        self.vocal = None
        self.vocal_name = None
        self.mlx_failures = 0

    def vocals(self, args):
        import vocals
        if self.vocal is None:
            if _mlx_ok() and os.environ.get("MIXID_NO_MLX") != "1" and vocals.mlx_available() and self.mlx_failures < 3:
                self.vocal, self.vocal_name = vocals.MLXVocalModel(), "mlx"
            else:
                self.vocal, self.vocal_name = vocals.VocalModel(vocals.ensure_model(self.home)), "onnx"
        try:
            return self.vocal.measure(args["path"])
        except Exception:
            if self.vocal_name == "mlx":                 # GPU path failed: count it, use the CPU model for this song
                self.mlx_failures += 1
                if self.mlx_failures >= 3:
                    self.vocal = None                    # give up on MLX for this run
                import vocals
                return vocals.VocalModel(vocals.ensure_model(self.home)).measure(args["path"])
            raise

    def phrases(self, args):
        import phrases
        return phrases.analyze(args["path"], args.get("bpm"))

    def test_sleep(self, args):          # only for MixID's own test suite
        if os.environ.get("MIXID_TEST") != "1":
            raise ValueError("unknown job")
        time.sleep(args.get("s", 1))
        return "slept"

    def test_crash(self, args):
        if os.environ.get("MIXID_TEST") != "1":
            raise ValueError("unknown job")
        os._exit(3)

    def energy(self, args):
        import energy
        return energy.features(args["path"], args.get("length"))


def serve(home):
    out = os.fdopen(os.dup(1), "w", buffering=1)          # protocol channel
    os.dup2(2, 1)                                         # anything a library prints goes to stderr, not the protocol
    sys.stdout = sys.stderr
    sys.path.insert(0, str(HERE))
    eng = _Engines(home)
    parent = os.getppid()

    def orphan_guard():                       # if MixID goes away without telling us, quit too
        while True:
            time.sleep(5)
            if os.getppid() != parent:
                os._exit(0)
    threading.Thread(target=orphan_guard, daemon=True).start()
    for line in sys.stdin:
        try:
            req = json.loads(line)
            fn = getattr(eng, req["kind"], None)
            if req["kind"] == "ping":
                rep = {"ok": True, "result": "pong"}
            elif not fn or req["kind"].startswith("_"):
                rep = {"ok": False, "error": "unknown job"}
            else:
                rep = {"ok": True, "result": fn(req.get("args") or {})}
            if eng.vocal_name:
                rep["engine"] = eng.vocal_name
        except Exception as e:
            rep = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"}
        out.write(json.dumps(rep) + "\n")
        out.flush()


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--serve":
        serve(sys.argv[2])
