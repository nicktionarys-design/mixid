"""
Serato integration for MixID.

Reads your library from the `database V2` file and writes crates as `.crate`
files in `_Serato_/Subcrates`. Serato DJ Pro 4 and 5 keep their main library in
master.sqlite, but on every quit they write these files back out and read them
in at launch, so MixID never touches master.sqlite.

Rules: only write while Serato is closed; never modify an existing crate
(a same-named MixID crate is backed up first, then replaced).
"""

import glob
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

from creator import song_score, _w

INTERNAL_SERATO = Path.home() / "Music" / "_Serato_"
CRATE_VERSION = "1.0/Serato ScratchLive Crate"
PARENT_CRATE = "MixID"
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".wav", ".aif", ".aiff", ".flac", ".ogg", ".alac", ".mp4"}


# ---------- binary format ----------

def _records(data: bytes):
    i, n = 0, len(data)
    while i + 8 <= n:
        tag = data[i:i + 4].decode("latin-1")
        length = struct.unpack(">I", data[i + 4:i + 8])[0]
        yield tag, data[i + 8:i + 8 + length]
        i += 8 + length


def _rec(tag: str, payload: bytes) -> bytes:
    return tag.encode("ascii") + struct.pack(">I", len(payload)) + payload


def _txt(s: str) -> bytes:
    return s.encode("utf-16-be")


# ---------- library ----------

def find_libraries():
    """Every _Serato_ folder with a database: the internal one plus one per mounted drive.
    Returns [(serato_dir, drive_root)]."""
    out = []
    if (INTERNAL_SERATO / "database V2").exists():
        out.append((INTERNAL_SERATO, Path("/")))
    for d in glob.glob("/Volumes/*/_Serato_"):
        p = Path(d)
        if (p / "database V2").exists():
            out.append((p, p.parent))
    return out


def _guess_from_filename(path: str):
    stem = Path(path).stem
    stem = re.sub(r"^\d{1,3}[\s.\-_]+", "", stem)
    parts = re.split(r"\s+[-–—]\s+", stem, maxsplit=1)
    return (parts[0], parts[1]) if len(parts) == 2 else ("", stem)


def _len_s(v):
    m = re.match(r"^(\d+):(\d+(?:\.\d+)?)$", (v or "").strip())
    return round(int(m.group(1)) * 60 + float(m.group(2))) if m else None


def read_database(serato_dir: Path, drive_root: Path):
    data = (serato_dir / "database V2").read_bytes()
    tracks = []
    for tag, payload in _records(data):
        if tag != "otrk":
            continue
        t = {}
        for ftag, fval in _records(payload):
            if ftag[0] in "tp":
                try:
                    t[ftag] = fval.decode("utf-16-be").rstrip("\x00")
                except UnicodeDecodeError:
                    pass
            elif ftag == "bmis":
                t["missing"] = fval[:1] == b"\x01"
        rel = t.get("pfil")
        if not rel or Path(rel).suffix.lower() not in AUDIO_EXT:
            continue          # skips streaming and video entries
        artist, title = t.get("tart", "").strip(), t.get("tsng", "").strip()
        if not title:
            artist2, title = _guess_from_filename(rel)
            artist = artist or artist2
        tracks.append({
            "rel": rel.lstrip("/"), "path": str(drive_root / rel.lstrip("/")),
            "artist": artist, "title": title, "bpm": t.get("tbpm", ""), "key": t.get("tkey", ""),
            "genre": t.get("tgen", ""), "length": _len_s(t.get("tlen", "")),
            "missing": t.get("missing", False), "serato_dir": str(serato_dir), "drive_root": str(drive_root),
        })
    return tracks


class Library:
    """Cached view of every Serato library on this Mac; reloads when a database file changes."""

    def __init__(self):
        self._sig = None
        self.tracks = []
        self._index = {}
        self.error = ""

    def _signature(self):
        from sets import SERATO_DB
        libs = find_libraries()
        db_sig = ()
        if SERATO_DB.exists():
            m = max(Path(str(SERATO_DB) + s_).stat().st_mtime for s_ in ("", "-wal") if Path(str(SERATO_DB) + s_).exists())
            # Serato rewrites its database constantly while open; re-read at most once a minute
            db_sig = ("db", int(m // 60))
        return libs, (bool(libs) or bool(db_sig),) + tuple((str(d), (d / "database V2").stat().st_mtime) for d, _ in libs) + db_sig

    def load(self):
        try:
            libs, sig = self._signature()
        except OSError as e:
            self.error = str(e)
            return self
        if sig == self._sig:
            return self
        tracks, err = [], ""
        for d, root in libs:
            try:
                tracks += read_database(d, root)
            except Exception as e:  # one unreadable drive shouldn't hide the rest
                err = f"Couldn't read {d}: {e}"
        # Serato DJ 4 and later: the library lives in a SQLite database; add anything the old files lack
        try:
            import sets
            con = sets.open_serato_db()
            if con is not None:
                try:
                    have = {t["path"]: t for t in tracks}
                    for t in sets.read_db_library(con):
                        if t["path"] in have:
                            old = have[t["path"]]
                            old["genre"] = old.get("genre") or t["genre"]
                            old["length"] = old.get("length") or t["length"]
                            continue
                        p = t["path"]
                        m = re.match(r"^(/Volumes/[^/]+)/(.*)$", p)
                        root, rel = (Path(m.group(1)), m.group(2)) if m else (Path("/"), p.lstrip("/"))
                        sdir = (root / "_Serato_") if m else INTERNAL_SERATO
                        tracks.append({**t, "rel": rel, "serato_dir": str(sdir), "drive_root": str(root)})
                finally:
                    sets.close_serato_db(con)
        except Exception as e:
            err = err or f"Couldn't read Serato's library database: {e}"
        self.tracks, self.error, self._sig = tracks, err, sig
        self._index = {}
        for i, t in enumerate(tracks):
            for tok in set(_w(t["title"]).split()):
                if len(tok) >= 3:
                    self._index.setdefault(tok, []).append(i)
        return self

    def status(self):
        self.load()
        return {"available": bool(self._sig and self._sig[0]), "tracks": len(self.tracks), "error": self.error,
                "running": serato_running()}

    def match(self, song, limit_versions=4):
        """Library tracks that are this song: the best match plus its other versions (clean, intro, etc.)."""
        toks = [t for t in _w(song["title"]).split() if len(t) >= 3] or _w(song["title"]).split()
        cand = set()
        for tok in toks:
            cand.update(self._index.get(tok, []))
        scored = []
        for i in cand:
            lt = self.tracks[i]
            sc = song_score({"artist": lt["artist"], "title": lt["title"], "start": None}, song)
            if sc >= 0.8:
                scored.append((sc, i))
        if not scored:
            return []
        scored.sort(reverse=True)
        best = scored[0][0]
        picked, seen = [], set()
        for sc, i in scored:
            lt = self.tracks[i]
            if sc < best - 0.08 or lt["path"] in seen:
                continue
            seen.add(lt["path"])
            picked.append({**lt, "score": round(sc, 2)})
            if len(picked) >= limit_versions:
                break
        return picked


# ---------- crates ----------

def serato_running() -> bool:
    if sys.platform != "darwin":
        return False
    r = subprocess.run(["pgrep", "-if", "Serato DJ"], capture_output=True)
    return r.returncode == 0


def safe_crate_name(name: str) -> str:
    name = name.replace("%%", " ").replace("/", "-").replace(":", "-")
    name = re.sub(r"[\x00-\x1f\\?*<>|\"]", "", name).strip(" .")
    return (name or "Mix")[:60]


def build_crate(relpaths) -> bytes:
    """Same layout Serato gives a new crate: version, sort column, view columns, then tracks."""
    out = _rec("vrsn", _txt(CRATE_VERSION))
    out += _rec("osrt", _rec("tvcn", _txt("key")) + _rec("brev", b"\x00"))
    for col in ("song", "playCount", "artist", "bpm", "key", "album", "length", "comment", "added"):
        out += _rec("ovct", _rec("tvcn", _txt(col)) + _rec("tvcw", _txt("0")))
    seen = set()
    for p in relpaths:
        if p.upper() in seen:
            continue
        seen.add(p.upper())
        out += _rec("otrk", _rec("ptrk", _txt(p)))
    return out


def read_crate(path: Path):
    paths = []
    for tag, payload in _records(path.read_bytes()):
        if tag == "otrk":
            for ftag, fval in _records(payload):
                if ftag == "ptrk":
                    paths.append(fval.decode("utf-16-be"))
    return paths


def write_crate(crate_name: str, tracks, backup_dir: Path):
    """Write 'MixID > crate_name' with these library tracks. Tracks on an external drive go in
    that drive's own _Serato_ folder, as Serato expects. Returns the crate files written."""
    if serato_running():
        raise RuntimeError("Quit Serato first. Serato rewrites its crates when it quits, so changes made "
                           "while it's open would be lost.")
    name = safe_crate_name(crate_name)
    by_dir = {}
    for t in tracks:
        by_dir.setdefault(t["serato_dir"], []).append(t["rel"])
    written = []
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for sdir, rels in by_dir.items():
        sub = Path(sdir) / "Subcrates"
        sub.mkdir(parents=True, exist_ok=True)
        parent = sub / f"{PARENT_CRATE}.crate"
        if not parent.exists():
            parent.write_bytes(build_crate([]))
        target = sub / f"{PARENT_CRATE}%%{name}.crate"
        if target.exists():
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup_dir / f"{target.stem}.{stamp}.crate")
        tmp = target.with_suffix(".crate.mixid-tmp")
        tmp.write_bytes(build_crate(rels))
        os.replace(tmp, target)
        if read_crate(target) != list(dict.fromkeys(rels)):     # verify what landed on disk
            raise RuntimeError(f"Crate check failed for {target}")
        written.append(str(target))
    return {"crate": f"{PARENT_CRATE} > {name}", "files": written}


# ---------- buy links for songs you don't have ----------

def shop_links(artist: str, title: str):
    from urllib.parse import quote_plus
    clean_title = re.sub(r"\s*[\(\[].*?[\)\]]", "", title).strip() or title
    q = f"{artist.split(',')[0].split(' & ')[0]} {clean_title}".strip()
    return {
        "bpm_supreme": f"https://app.bpmsupreme.com/d/search?searchTerm={quote_plus(q)}",
        "beatport": f"https://www.beatport.com/search?q={quote_plus(q)}",
    }
