"""
MixID's own test suite. Run before every build:  python3 tests/run_tests.py
Uses synthetic audio and a throwaway data folder; never touches real data.
"""
import json, os, random, shutil, subprocess, sys, tempfile, threading, time, traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "app" if (Path(__file__).resolve().parents[1] / "app").exists() else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["MIXID_TEST"] = "1"
import numpy as np

RESULTS = []


def test(fn):
    t0 = time.time()
    try:
        fn()
        RESULTS.append((fn.__name__, True, "", time.time() - t0))
    except Exception as e:
        RESULTS.append((fn.__name__, False, f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}", time.time() - t0))
    return fn


def synth_song(path, bpm=124, plan=(("intro", 8), ("drop", 16), ("outro", 8)), seed=1):
    sr = 22050
    beat = 60 / bpm
    rng = np.random.default_rng(seed)
    out = []
    for name, bars in plan:
        n = int(bars * 4 * beat * sr)
        seg = np.zeros(n, np.float32)
        t = np.arange(int(0.25 * sr)) / sr
        kick = np.sin(2 * np.pi * (50 + 80 * np.exp(-t * 30)) * t) * np.exp(-t * 8)
        for b in range(bars * 4):
            i = int(b * beat * sr)
            if name == "drop" or b % 4 == 0:
                seg[i:i + len(kick)] += kick[: max(0, min(len(kick), n - i))]
            j = int((b + 0.5) * beat * sr)
            seg[j:j + 2000] += rng.normal(0, 0.3 if name == "drop" else 0.1, min(2000, max(0, n - j)))
        tt = np.arange(n) / sr
        seg += 0.1 * np.sin(2 * np.pi * (220 + 30 * seed) * tt)
        out.append(seg)
    y = np.concatenate(out)
    y = (y / np.abs(y).max() * 0.8).astype(np.float32)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", "-", str(path)],
                   input=y.tobytes(), check=True)


TMP = Path(tempfile.mkdtemp(prefix="mixid_tests_"))
SONG = TMP / "song.mp3"
synth_song(SONG)


@test
def memory_concurrent_reads_and_writes():
    import memory as M
    mem = M.Memory(TMP / "mem" / "memory.sqlite")
    rng = np.random.default_rng(0)
    songs = [(rng.standard_normal(M.SR * 20) * 0.1).astype(np.float32) for _ in range(9)]
    errs = []

    def w(i):
        try:
            for j in range(3):
                mem.add(f"k{i}{j}", "a", f"t{i}{j}", "", songs[i * 3 + j], f"s{i}{j}")
                mem.mark_learned(f"s{i}{j}")
        except Exception as e:
            errs.append(repr(e))

    def r(i):
        try:
            for _ in range(10):
                s = songs[random.randrange(9)]
                mem.identify(s[: M.SR * 10], speeds=False)
                mem.stats(); mem.knows("k00"); mem.learned("s00"); mem.has_songs()
        except Exception as e:
            errs.append(repr(e))
    ts = [threading.Thread(target=w, args=(i,)) for i in range(3)] + [threading.Thread(target=r, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs, errs[:3]
    m, _ = mem.identify(songs[0][M.SR * 2: M.SR * 12], speeds=False)
    assert m, "a learned song should be recognized"
    mem.maintain()


@test
def worker_jobs_timeouts_and_crashes():
    import bgworker
    w = bgworker.Worker(TMP / "home")
    (TMP / "home").mkdir(exist_ok=True)
    try:
        assert w.call("ping", {}, timeout=30) == "pong"
        ph = w.call("phrases", {"path": str(SONG), "bpm": 124}, timeout=120)
        assert ph and len(ph["phrases"]) >= 2, ph
        en = w.call("energy", {"path": str(SONG)}, timeout=120)
        assert en and "loud" in en, en
        try:
            w.call("test_sleep", {"s": 5}, timeout=1)
            raise AssertionError("should have timed out")
        except TimeoutError:
            pass
        assert w.call("ping", {}, timeout=30) == "pong", "worker should come back after a timeout"
        try:
            w.call("test_crash", {}, timeout=30)
            raise AssertionError("should have reported the crash")
        except RuntimeError:
            pass
        assert w.call("ping", {}, timeout=30) == "pong", "worker should come back after a crash"
        try:
            w.call("phrases", {"path": str(TMP / "missing.mp3")}, timeout=30)
            raise AssertionError("missing file should be an error")
        except RuntimeError:
            pass
    finally:
        w.stop()


@test
def worker_vocals_cpu_model():          # slow (~2 min on CPU); skip with MIXID_QUICK=1
    if os.environ.get("MIXID_QUICK") == "1":
        return
    model = Path("/tmp/vox/voc.onnx")
    if not model.exists():
        return                                     # model not cached on this machine; covered on the Mac
    import bgworker
    home = TMP / "vhome"
    (home / "models").mkdir(parents=True, exist_ok=True)
    shutil.copy(model, home / "models" / "UVR-MDX-NET-Voc_FT.onnx")
    w = bgworker.Worker(home)
    try:
        r = w.call("vocals", {"path": "/tmp/vox/voxsong.mp3"}, timeout=600)
        assert r["line"] and max(r["line"]) > 0.45, "voice should be detected"
        assert w.engine in ("onnx", "mlx")
    finally:
        w.stop()


@test
def phrases_find_sections():
    import phrases
    r = phrases.analyze(str(SONG), 124)
    labels = [p[2] for p in r["phrases"]]
    assert "Drop" in labels or "Main" in labels, labels
    assert abs(r["grid"][1] - 124) < 1, r["grid"]


@test
def planner_lookups_per_song_in_range():
    import planner

    class Job:
        def __init__(s, d): s.duration, s.interval, s.mode, s.hits, s.creator_tracks = d, 15, "smart", [], []
        def offsets(s): return []
    rng = random.Random(4)
    songs, t = [], 0
    while t < 1800:
        L = rng.uniform(60, 200)
        songs.append((t, t + L))
        t += L
    job = Job(songs[-1][1])
    n = 0
    while n < 2000:
        c = planner.candidates(job, k=2)
        if not c:
            break
        for off in c:
            i = next(k for k, (a, b) in enumerate(songs) if a <= off < b or k == len(songs) - 1)
            job.hits.append([off, {"title": f"s{i}", "artist": "x"}])
            n += 1
    per = n / len(songs)
    assert 2 <= per <= 7, f"{per:.1f} lookups per song"


@test
def limits_learn_from_log():
    import limits
    ev, t = [], 1_000_000.0
    for minute in range(300):                 # 3 a minute go through, the 4th is refused
        for k in range(4):
            ev.append({"svc": "shazam", "t": t + minute * 60 + k * 2, "result": "throttled" if k == 3 else "match"})
    r = limits.analyze(ev, now=t + 400 * 60)
    assert r["per_min"] == 3, r


@test
def api_smoke_and_error_handling():
    home = TMP / "apihome"
    port = 18000 + random.randrange(1000)
    env = {**os.environ, "HOME": str(home), "MIXID_HOME": str(home / "mh"), "MIXID_WATCH_DELAY": "99999"}
    p = subprocess.Popen([sys.executable, str(ROOT / "server.py"), "--headless", "--port", str(port)], env=env,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    import urllib.request, urllib.error
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/api/state", timeout=2)
                break
            except Exception:
                time.sleep(0.5)
        for path in ("/api/state", "/api/health", "/api/notify", "/api/limits", "/api/budget", "/api/crates",
                     "/api/vocals", "/api/transitions", "/api/coach", "/api/memory", "/", "/api/diagnostics"):
            r = urllib.request.urlopen(base + path, timeout=60)
            assert r.status == 200, path
        h = json.loads(urllib.request.urlopen(base + "/api/health?refresh=1", timeout=120).read())
        assert h.get("worker") is True, h
        try:
            urllib.request.urlopen(urllib.request.Request(base + "/api/crates/check", data=b"not json", method="POST"), timeout=30)
        except urllib.error.HTTPError as e:
            assert e.code in (400, 404, 500) and json.loads(e.read()).get("error"), "errors come back as JSON"
        assert urllib.request.urlopen(base + "/api/state", timeout=10).status == 200, "server survives a bad request"
    finally:
        p.terminate()
        p.wait(timeout=20)


@test
def quits_fast_even_with_slow_work_running():
    script = TMP / "slowquit.py"
    port = 19000 + random.randrange(500)
    script.write_text(f"""
import sys, asyncio, time
sys.path.insert(0, {str(ROOT)!r})
import server
orig = server.Manager.tick
async def tick(self):
    self.tasks["fake"] = asyncio.ensure_future(asyncio.to_thread(time.sleep, 120))   # a step that can't be interrupted
    await orig(self)
server.Manager.tick = tick
sys.argv = ["server.py", "--headless", "--port", "{port}"]
server.main()
""")
    home = TMP / "quithome"
    env = {**os.environ, "HOME": str(home), "MIXID_HOME": str(home / "mh"), "MIXID_WATCH_DELAY": "99999"}
    p = subprocess.Popen([sys.executable, str(script)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    import urllib.request
    for _ in range(60):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=2)
            break
        except Exception:
            time.sleep(0.5)
    time.sleep(2)
    t0 = time.time()
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/quit", data=b"{}", method="POST"), timeout=5)
    try:
        p.wait(timeout=8)
    except subprocess.TimeoutExpired:
        p.kill()
        raise AssertionError("MixID took more than 8 s to quit")
    assert time.time() - t0 < 5, f"quit took {time.time() - t0:.1f}s"


@test
def atomic_writes_survive_concurrency():
    import safeio
    target = TMP / "atomic.json"
    errs = []

    def w(i):
        try:
            for j in range(50):
                safeio.atomic_write(target, json.dumps({"i": i, "j": j, "pad": "x" * 5000}))
        except Exception as e:
            errs.append(repr(e))
    ts = [threading.Thread(target=w, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs, errs[:2]
    json.loads(target.read_text())          # always a complete file


if __name__ == "__main__":
    w = max(len(n) for n, *_ in RESULTS)
    for name, ok, err, secs in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{w}}  {secs:5.1f}s")
        if not ok:
            print("      " + err.replace("\n", "\n      "))
    shutil.rmtree(TMP, ignore_errors=True)
    bad = sum(1 for r in RESULTS if not r[1])
    print(f"\n{len(RESULTS) - bad} passed, {bad} failed")
    sys.exit(1 if bad else 0)
