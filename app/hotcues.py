"""
Read the hot cues you've set in Serato, straight from your music files (no extra packages).

Serato stores them in a tag called "Serato Markers2": an ID3 GEOB frame in MP3 and AIFF files,
base64-encoded, holding entries like CUE (index, position in ms, color, name).
Read-only: MixID never writes to your files.
"""

import base64
import json
import struct
from pathlib import Path
import safeio


def _synchsafe(b):
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _id3_frames(tag: bytes):
    """Yield (frame_id, data) from an ID3v2.3/2.4 tag (starting at 'ID3')."""
    if len(tag) < 10 or tag[:3] != b"ID3":
        return
    ver = tag[3]
    size = _synchsafe(tag[6:10])
    flags = tag[5]
    i = 10
    if flags & 0x40:                                   # extended header
        ext = _synchsafe(tag[10:14]) if ver == 4 else struct.unpack(">I", tag[10:14])[0] + 4
        i += ext
    end = min(len(tag), 10 + size)
    while i + 10 <= end:
        fid = tag[i:i + 4]
        if not fid.strip(b"\x00"):
            break
        fs = _synchsafe(tag[i + 4:i + 8]) if ver == 4 else struct.unpack(">I", tag[i + 4:i + 8])[0]
        yield fid.decode("latin-1", "replace"), tag[i + 10:i + 10 + fs]
        i += 10 + fs


def _geob(data: bytes):
    """(description, payload) of a GEOB frame."""
    enc = data[0]
    rest = data[1:]
    mime, _, rest = rest.partition(b"\x00")
    term = b"\x00\x00" if enc in (1, 2) else b"\x00"

    def take(buf):
        if term == b"\x00":
            v, _, r = buf.partition(b"\x00")
            return v, r
        j = 0
        while j + 1 < len(buf) and buf[j:j + 2] != b"\x00\x00":
            j += 2
        return buf[:j], buf[j + 2:]
    _fname, rest = take(rest)
    desc, rest = take(rest)
    try:
        d = desc.decode("utf-16") if enc in (1, 2) else desc.decode("latin-1")
    except UnicodeDecodeError:
        d = ""
    return d, rest


def _id3_tag(path: Path):
    with open(path, "rb") as f:
        head = f.read(12)
        if head[:3] == b"ID3":
            size = _synchsafe(head[6:10]) + 10
            f.seek(0)
            return f.read(size)
        if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
            f.seek(12)
            while True:
                ch = f.read(8)
                if len(ch) < 8:
                    return None
                cid, size = ch[:4], struct.unpack(">I", ch[4:])[0]
                if cid in (b"ID3 ", b"id3 "):
                    return f.read(size)
                f.seek(size + (size & 1), 1)
    return None


def _decode_payload(payload: bytes):
    b64 = payload[2:].split(b"\x00")[0].replace(b"\n", b"").replace(b"\r", b"")
    pad = b"A==" if len(b64) % 4 == 1 else b"=" * (-len(b64) % 4)   # Serato drops the padding (and sometimes a char)
    try:
        return base64.b64decode(b64 + pad)
    except Exception:
        return None


def raw_entries(payload: bytes):
    """All entries of a Markers2 payload as (name, data) bytes, kept exactly as found."""
    raw = _decode_payload(payload) if payload else None
    out = []
    if not raw:
        return out
    i = 2
    while i < len(raw):
        nul = raw.find(b"\x00", i)
        if nul < 0 or nul == i or nul + 5 > len(raw):
            break
        name = raw[i:nul]
        ln = struct.unpack(">I", raw[nul + 1:nul + 5])[0]
        out.append((name, raw[nul + 5:nul + 5 + ln]))
        i = nul + 5 + ln
    return out


def parse_markers2(payload: bytes):
    """Hot cues from a Serato Markers2 payload: [{"index", "pos" (s), "name", "color"}]."""
    if len(payload) < 2:
        return []
    raw = _decode_payload(payload)
    if raw is None:
        return []
    i = 2                                   # 0x01 0x01 version
    cues = []
    while i < len(raw):
        nul = raw.find(b"\x00", i)
        if nul < 0 or nul == i:
            break
        name = raw[i:nul].decode("latin-1", "replace")
        if nul + 5 > len(raw):
            break
        ln = struct.unpack(">I", raw[nul + 1:nul + 5])[0]
        data = raw[nul + 5:nul + 5 + ln]
        i = nul + 5 + ln
        if name == "CUE" and len(data) >= 13:
            idx = data[1]
            pos = struct.unpack(">I", data[2:6])[0] / 1000
            color = data[7:10].hex()
            label = data[12:].split(b"\x00")[0].decode("utf-8", "replace")
            cues.append({"index": idx, "pos": round(pos, 2), "name": label, "color": color})
    cues.sort(key=lambda c: c["index"])
    return cues


def read_cues(path):
    """Hot cues in a file, or [] if it has none (or isn't a format we read)."""
    p = Path(path)
    try:
        tag = _id3_tag(p)
    except OSError:
        return []
    if not tag:
        return []
    for fid, data in _id3_frames(tag):
        if fid == "GEOB":
            try:
                desc, payload = _geob(data)
            except Exception:
                continue
            if desc == "Serato Markers2":
                return parse_markers2(payload)
    return []


class CueCache:
    """Hot cues per file, re-read only when the file changes."""

    def __init__(self, path: Path):
        self.path = path
        self.data = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text())
            except ValueError:
                self.data = {}
        self._dirty = False

    def get(self, file):
        try:
            m = Path(file).stat().st_mtime
        except OSError:
            return None
        c = self.data.get(file)
        if c and c[0] == m:
            return c[1]
        cues = read_cues(file)
        self.data[file] = [m, cues]
        self._dirty = True
        return cues

    def save(self):
        if self._dirty:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            safeio.atomic_write(self.path, json.dumps(self.data))
            self._dirty = False


def nearest(cues, pos):
    """The hot cue closest to a position (seconds), or None."""
    if not cues:
        return None
    return min(cues, key=lambda c: abs(c["pos"] - pos))


# ---------- Serato beatgrid (to put new cues on a downbeat) ----------

def read_beatgrid(path):
    """(first_beat_seconds, bpm) from the file's Serato BeatGrid tag, or None."""
    try:
        tag = _id3_tag(Path(path))
    except OSError:
        return None
    if not tag:
        return None
    for fid, data in _id3_frames(tag):
        if fid != "GEOB":
            continue
        try:
            desc, payload = _geob(data)
        except Exception:
            continue
        if desc != "Serato BeatGrid" or len(payload) < 14:
            continue
        n = struct.unpack(">I", payload[2:6])[0]
        if n < 1:
            return None
        first = struct.unpack(">f", payload[6:10])[0]
        last = 6 + (n - 1) * 8
        bpm = struct.unpack(">f", payload[last + 4:last + 8])[0]
        if 40 < bpm < 250:
            return float(first), float(bpm)
    return None


def snap_to_bar(pos, grid):
    """Nearest downbeat (assuming the grid starts on beat 1), or the position unchanged."""
    if not grid:
        return round(pos, 3)
    first, bpm = grid
    bar = 4 * 60.0 / bpm
    k = round((pos - first) / bar)
    return round(max(0.0, first + k * bar), 3)


# ---------- writing hot cues (needs mutagen; only empty slots are used) ----------

COLORS = {"DJ in": 0x00CC88, "Vocal in": 0x8800CC, "Drop": 0xCC0000, "Outro": 0x0088CC}
_MIN_SIZE, _GROWTH = 470, 512


def _serialize(entries):
    payload = b"\x01\x01" + b"".join(name + b"\x00" + struct.pack(">I", len(data)) + data for name, data in entries) + b"\x00"
    b64 = base64.b64encode(payload).rstrip(b"=")
    if len(payload) % 3:
        b64 = b64[:-1]                  # what Serato does: the dropped bits only belong to the final null byte
    lines = [b64[i:i + 72] for i in range(0, len(b64), 72)]
    content = b"\x01\x01" + b"\n".join(lines)
    if lines and len(lines[-1]) == 72:
        content += b"\n"
    return content


def _cue_entry(index, pos_s, name, color):
    data = (b"\x00" + bytes([index]) + struct.pack(">I", int(round(pos_s * 1000))) + b"\x00"
            + struct.pack(">I", color)[1:] + b"\x00\x00" + name.encode("utf-8") + b"\x00")
    return (b"CUE", data)


def ensure_mutagen():
    try:
        import mutagen  # noqa: F401
        return True
    except ImportError:
        import subprocess
        import sys
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "mutagen"], capture_output=True, timeout=300)
        if r.returncode != 0:
            return False
        import importlib
        importlib.invalidate_caches()
        try:
            import mutagen  # noqa: F401
            return True
        except ImportError:
            return False


def _open(path):
    from mutagen.aiff import AIFF
    from mutagen.mp3 import MP3
    low = str(path).lower()
    f = MP3(path) if low.endswith(".mp3") else AIFF(path) if low.endswith((".aif", ".aiff")) else None
    if f is None:
        raise ValueError("only MP3 and AIFF files can hold Serato cues this way")
    if f.tags is None:
        f.add_tags()
    return f


def add_cues(path, cues):
    """Add cues [{"pos", "name"}] into free hot-cue slots (1-8). Returns (added, original_frame_data or None)."""
    from mutagen.id3 import GEOB
    f = _open(path)
    key = "GEOB:Serato Markers2"
    old = f.tags[key].data if key in f.tags else None
    entries = raw_entries(old) if old else [(b"COLOR", b"\x00\xff\xff\xff"), (b"BPMLOCK", b"\x00")]
    used = set()
    for name, data in entries:
        if name == b"CUE" and len(data) > 1:
            used.add(data[1])
    free = [i for i in range(8) if i not in used]
    added = []
    for c in cues:
        if not free:
            break
        idx = free.pop(0)
        entries.append(_cue_entry(idx, c["pos"], c["name"], COLORS.get(c["name"], 0xCC0000)))
        added.append({**c, "index": idx})
    if not added:
        return [], old
    content = _serialize(entries)
    size = max(_MIN_SIZE, len(old or b""))
    if len(content) >= size:
        size = _MIN_SIZE + -(-(len(content) + 1 - _MIN_SIZE) // _GROWTH) * _GROWTH
    f.tags[key] = GEOB(encoding=0, mime="application/octet-stream", desc="Serato Markers2", data=content.ljust(size, b"\x00"))
    ver = getattr(f.tags, "version", (2, 4, 0))
    f.save(v2_version=3 if ver[1] == 3 else 4)
    return added, old


def restore(path, old_data):
    """Put a file's Markers2 frame back to what it was (None = remove the frame MixID added)."""
    from mutagen.id3 import GEOB
    f = _open(path)
    key = "GEOB:Serato Markers2"
    if old_data is None:
        if key in f.tags:
            del f.tags[key]
    else:
        f.tags[key] = GEOB(encoding=0, mime="application/octet-stream", desc="Serato Markers2", data=old_data)
    ver = getattr(f.tags, "version", (2, 4, 0))
    f.save(v2_version=3 if ver[1] == 3 else 4)
