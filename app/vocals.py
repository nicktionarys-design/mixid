"""
Where the vocals are in each song, so MixID can warn when two vocals would overlap in a blend.

On Apple Silicon it uses Demucs (htdemucs) through Apple's MLX framework on the Mac's GPU, about 70x
faster than realtime, which also gives bass and drum levels. Elsewhere, or if MLX fails, it uses an
open vocal-separation model (UVR MDX-Net "Voc_FT") on the CPU with onnxruntime. MixID keeps only
activity lines (one value per half second), not the audio. Models download once, the first time.
"""

import json
import subprocess
import time
from pathlib import Path

import numpy as np
import safeio

MODEL_URL = "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/UVR-MDX-NET-Voc_FT.onnx"
SR = 44100
N_FFT, HOP, DIM_F, DIM_T = 7680, 1024, 3072, 256
CHUNK = HOP * (DIM_T - 1)
STEP_S = 0.5                       # resolution of the stored vocal line


def available():
    try:
        import onnxruntime  # noqa: F401
        return True
    except Exception:
        return False


def mlx_available():
    try:
        import demucs_mlx  # noqa: F401
        return True
    except Exception:
        return False


def _to_line(v, m, fps, dur):
    """Per-frame vocal and mix energies -> 0..1 activity per STEP_S seconds."""
    k = max(1, int(round(STEP_S * fps)))
    nb = len(v) // k
    if nb == 0:
        return []
    v = np.asarray(v[: nb * k]).reshape(nb, k).mean(axis=1)
    m = np.asarray(m[: nb * k]).reshape(nb, k).mean(axis=1)
    ratio = v / (m + 1e-9)                        # share of the sound that's vocal
    level = np.sqrt(v)
    ref = np.percentile(level, 95) + 1e-9
    act = np.clip(0.5 * np.clip(ratio * 3, 0, 1) + 0.5 * np.clip(level / ref, 0, 1), 0, 1)
    return [round(float(a), 2) for a in act[: int(dur / STEP_S) + 1]]


def _frame_energy(x, hop=HOP):
    """x: mono samples -> mean square per hop."""
    n = len(x) // hop
    return (x[: n * hop].reshape(n, hop) ** 2).mean(axis=1)


def _level_line(e, fps, dur):
    """Energy per frame -> 0..1 level per STEP_S (relative to the song's loud parts)."""
    k = max(1, int(round(STEP_S * fps)))
    nb = len(e) // k
    if nb == 0:
        return []
    lv = np.sqrt(np.asarray(e[: nb * k]).reshape(nb, k).mean(axis=1))
    ref = np.percentile(lv, 95) + 1e-9
    return [round(float(a), 2) for a in np.clip(lv / ref, 0, 1)[: int(dur / STEP_S) + 1]]


class MLXVocalModel:
    """Demucs on the Mac's GPU (Apple MLX). Gives vocals plus bass and drum levels."""

    def __init__(self):
        from demucs_mlx import Separator
        self.sep = Separator(model="htdemucs")

    @staticmethod
    def _mono(a):
        a = np.asarray(a, dtype=np.float32)
        if a.ndim == 1:
            return a
        if a.ndim == 3:                       # (batch, channels, samples)
            a = a[0]
        return a.mean(axis=0) if a.shape[0] <= 8 else a.mean(axis=1)

    def measure(self, path, max_s=480):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            wav = Path(d) / "in.wav"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-t", str(max_s), "-i", str(path),
                            "-ac", "2", "-ar", str(SR), str(wav)], check=True, timeout=120)
            _, stems = self.sep.separate_audio_file(str(wav))
        mono = {k: self._mono(v) for k, v in stems.items()}
        n = min(len(v) for v in mono.values())
        if n < SR * 5:
            return {"line": []}
        mix = sum(v[:n] for v in mono.values())
        fps, dur = SR / HOP, n / SR
        voc = _frame_energy(mono["vocals"][:n])
        line = _to_line(voc, _frame_energy(mix), fps, dur)
        if not line or len(line) < int(dur / STEP_S) - 2:
            raise RuntimeError("MLX output looked wrong")
        return {"line": line, "stems": {k: _level_line(_frame_energy(mono[k][:n]), fps, dur)
                                        for k in ("bass", "drums") if k in mono}}


def ensure_model(home: Path):
    path = home / "models" / "UVR-MDX-NET-Voc_FT.onnx"
    if path.exists() and path.stat().st_size > 50_000_000:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    subprocess.run(["curl", "-sSfL", "-o", str(tmp), MODEL_URL], check=True, timeout=600)
    tmp.replace(path)
    return path


def _decode_stereo(path, max_s=480):
    out = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-t", str(max_s), "-i", str(path),
                          "-f", "f32le", "-ac", "2", "-ar", str(SR), "-"], capture_output=True, check=True).stdout
    return np.frombuffer(out, np.float32).reshape(-1, 2).T.copy()


_WIN = np.hanning(N_FFT + 1)[:-1].astype(np.float32)       # periodic Hann, as the model was trained with


def _stft(x):
    """x: (2, CHUNK) -> (4, DIM_F, DIM_T) real/imag per channel (center=True, reflect pad)."""
    pad = N_FFT // 2
    xp = np.pad(x, ((0, 0), (pad, pad)), mode="reflect")
    idx = np.arange(DIM_T)[:, None] * HOP + np.arange(N_FFT)[None, :]
    frames = xp[:, idx] * _WIN                               # (2, T, N)
    spec = np.fft.rfft(frames, axis=2)[:, :, :DIM_F]          # (2, T, F)
    spec = spec.transpose(0, 2, 1)                           # (2, F, T)
    return np.stack([spec[0].real, spec[0].imag, spec[1].real, spec[1].imag]).astype(np.float32)


class VocalModel:
    def __init__(self, model_path):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2                     # leave the Mac usable while it works
        self.sess = ort.InferenceSession(str(model_path), opts, providers=["CPUExecutionProvider"])

    def activity(self, path, max_s=480):
        """Vocal level relative to the whole song, per STEP_S seconds: list of 0..1 values."""
        y = _decode_stereo(path, max_s)
        n = y.shape[1]
        if n < SR * 5:
            return []
        trim = N_FFT // 2
        gen = CHUNK - 2 * trim
        pad_end = gen - (n % gen) if n % gen else 0
        yp = np.pad(y, ((0, 0), (trim, trim + pad_end)))
        per_frame_v, per_frame_m = [], []
        for start in range(0, yp.shape[1] - CHUNK + 1, gen):
            spec = _stft(yp[:, start:start + CHUNK])
            out = self.sess.run(None, {"input": spec[None]})[0][0]
            # energy per STFT frame of the vocal estimate and of the full mix (frames inside the kept middle)
            ve = (out ** 2).sum(axis=(0, 1))
            me = (spec ** 2).sum(axis=(0, 1))
            keep = slice(trim // HOP, DIM_T - trim // HOP)
            per_frame_v.append(ve[keep])
            per_frame_m.append(me[keep])
        v = np.concatenate(per_frame_v)
        m = np.concatenate(per_frame_m)
        return _to_line(v, m, SR / HOP, n / SR)

    def measure(self, path, max_s=480):
        return {"line": self.activity(path, max_s)}


class VocalStore:
    """Vocal lines per file (cached by modification time), measured in the background."""

    def __init__(self, path: Path, home: Path):
        self.path, self.home = path, home
        self.data = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text())
            except ValueError:
                self.data = {}
        self.task = None
        self._model = None
        self.compute = None          # set by the app: song dict -> {"line", "stems"} (runs in the background worker)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.path, json.dumps(self.data))

    def get(self, file):
        c = self.data.get(file)
        if not c:
            return None
        try:
            if Path(file).stat().st_mtime != c[0]:
                return None
        except OSError:
            return None
        return c[1]

    def missing(self, songs):
        return [s for s in songs if self.get(s["path"]) is None and Path(s["path"]).exists()]

    def stems(self, file):
        c = self.data.get(file)
        return c[2] if c and len(c) > 2 and self.get(file) is not None else None

    def measure(self, songs, should_stop=lambda: False, priority=()):
        if self.compute is None and not available():
            self.task = {"error": "onnxruntime isn't installed", "finished": True}
            return
        todo = self.missing(songs)
        pri = set(priority)
        todo.sort(key=lambda s: s["k"] not in pri)
        self.task = {"done": 0, "total": len(todo), "current": "", "started": time.time()}
        try:
            if todo and self._model is None and self.compute is None:
                self.task["current"] = "downloading the vocal model (one time, about 65 MB)"
                self._model = VocalModel(ensure_model(self.home))
            fails = 0
            for i, s in enumerate(todo):
                if should_stop():
                    break
                self.task["current"] = f"{s['artist']} - {s['title']}"
                try:
                    r = self.compute(s) if self.compute else self._model.measure(s["path"])
                    self.data[s["path"]] = [Path(s["path"]).stat().st_mtime, r.get("line") or [], r.get("stems")]
                    fails = 0
                except Exception as e:
                    fails += 1
                    self.task["last_error"] = str(e)[:200]
                    if fails >= 5:                       # something's wrong with the setup, not one file
                        self.task["error"] = f"Vocal measuring keeps failing: {str(e)[:150]}"
                        break
                self.task["done"] = i + 1
                if i % 10 == 9:
                    self.save()
            self.save()
        except Exception as e:
            self.task["error"] = str(e)[:200]
        finally:
            self.task = {**self.task, "finished": True, "current": ""}


def vocal_at(line, t0, t1, thr=0.45):
    """Share of the window [t0, t1] (song seconds) where the vocal line is above thr."""
    if not line:
        return None
    a, b = max(0, int(t0 / STEP_S)), min(len(line), int(t1 / STEP_S) + 1)
    if b <= a:
        return 0.0
    seg = line[a:b]
    return sum(1 for v in seg if v >= thr) / len(seg)


def sections(line, thr=0.45, min_s=2.0):
    """[(start, end)] seconds where vocals are present (gaps under 1.5 s are bridged)."""
    out, cur = [], None
    for i, v in enumerate(line or []):
        t = i * STEP_S
        if v >= thr:
            if cur and t - cur[1] <= 1.5:
                cur[1] = t + STEP_S
            else:
                if cur and cur[1] - cur[0] >= min_s:
                    out.append(tuple(cur))
                cur = [t, t + STEP_S]
    if cur and cur[1] - cur[0] >= min_s:
        out.append(tuple(cur))
    return [(round(a, 1), round(b, 1)) for a, b in out]
