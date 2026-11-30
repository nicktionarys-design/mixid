"""
Your own DJ sets, from Serato's play history.

Primary source: Serato's History export (History panel > Export as CSV or text),
saved in Music/_Serato_/History Export. Secondary, best effort: the older
binary session files in Music/_Serato_/History/Sessions, where each played track
is identified by its file path against your Serato library (no guessing at fields).
"""

import csv
import hashlib
import io
import json
import re
import struct
import time
from datetime import datetime
from pathlib import Path
import safeio

SERATO = Path.home() / "Music" / "_Serato_"
# Serato DJ 4 and later keep the library and play history in SQLite here
SERATO_DB = Path.home() / "Library" / "Application Support" / "Serato" / "Library" / "master.sqlite"
EXPORT_DIR = SERATO / "History Export"
SESSIONS_DIR = SERATO / "History" / "Sessions"


def _records(data: bytes):
    i, n = 0, len(data)
    while i + 8 <= n:
        tag = data[i:i + 4]
        ln = struct.unpack(">I", data[i + 4:i + 8])[0]
        yield tag, data[i + 8:i + 8 + ln]
        i += 8 + ln


# ---------- storage ----------

class SetStore:
    def __init__(self, path: Path):
        self.path = path
        self.sets = {}
        if path.exists():
            try:
                self.sets = json.loads(path.read_text())
            except ValueError:
                self.sets = {}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        safeio.atomic_write(self.path, json.dumps(self.sets))

    def add(self, set_id, name, started, tracks, source, origin):
        if len(tracks) < 2:
            return False
        self.sets[set_id] = {"id": set_id, "name": name, "started": started, "tracks": tracks,
                             "source": source, "origin": str(origin), "imported": time.time()}
        return True

    def remove(self, set_id):
        self.sets.pop(set_id, None)
        self.save()

    def summary(self):
        return sorted(({"id": s["id"], "name": s["name"], "started": s["started"], "tracks": len(s["tracks"]),
                        "source": s["source"]} for s in self.sets.values()), key=lambda s: -(s["started"] or 0))


# ---------- CSV / text exports ----------

_TIME_FORMATS = ["%I:%M:%S %p", "%H:%M:%S", "%I:%M %p", "%H:%M", "%Y-%m-%d %H:%M:%S", "%m/%d/%Y %H:%M:%S",
                 "%m/%d/%Y %I:%M:%S %p", "%d/%m/%Y %H:%M:%S"]


def _parse_time(s, base_date=None):
    s = (s or "").strip()
    if not s:
        return None
    for f in _TIME_FORMATS:
        try:
            t = datetime.strptime(s, f)
        except ValueError:
            continue
        if t.year == 1900 and base_date:
            t = t.replace(year=base_date.year, month=base_date.month, day=base_date.day)
        return t.timestamp() if t.year > 1900 else None
    return None


def _norm_header(h):
    return re.sub(r"[^a-z]", "", h.lower())


def _parse_fixed(lines, path):
    """Serato's plain-text history export: fixed-width columns under a 'Song  Start Time  End Time ...'
    header, dashed rules, the first row being the session itself."""
    hi = next((i for i, l in enumerate(lines) if re.match(r"\s*Song\s+Start Time", l)), None)
    if hi is None:
        return None
    head = lines[hi]
    cols = [(m.group(0).strip(), m.start()) for m in re.finditer(r"\S+(?: \S+)*", head)]
    bounds = [(name, start, cols[i + 1][1] if i + 1 < len(cols) else None) for i, (name, start) in enumerate(cols)]

    names = [n for n, _, _ in bounds]

    def cell(line, name):
        parts = re.split(r"\s{2,}", line.strip())
        if len(parts) >= 3 and name in names and names.index(name) < len(parts):
            return parts[names.index(name)].strip()          # columns are separated by runs of spaces
        for n, a, b in bounds:
            if n == name:
                return line[a:b].strip() if b else line[a:].strip()
        return ""

    def t(sv):
        sv = re.sub(r"\s+[A-Z]{2,5}$", "", sv.replace("\u202f", " ").strip())     # drop the time zone
        for f in ("%m/%d/%y, %I:%M:%S %p", "%m/%d/%Y, %I:%M:%S %p", "%m/%d/%y, %H:%M:%S", "%I:%M:%S %p", "%H:%M:%S"):
            try:
                return datetime.strptime(sv, f)
            except ValueError:
                continue
        return None

    rows = [l for l in lines[hi + 1:] if l.strip() and not set(l.strip()) <= {"-"}]
    if not rows:
        return None
    session_start = t(cell(rows[0], "Start Time"))
    tracks = []
    for l in rows[1:]:
        song = cell(l, "Song")
        if not song:
            continue
        artist, title = ([x.strip() for x in song.split(" - ", 1)] if " - " in song else ("", song))
        st, en = t(cell(l, "Start Time")), t(cell(l, "End Time"))
        base = session_start or datetime.fromtimestamp(path.stat().st_mtime)
        fix = lambda d: (d.replace(year=base.year, month=base.month, day=base.day) if d and d.year == 1900 else d)
        st, en = fix(st), fix(en)
        tracks.append({"title": title, "artist": artist, "start": st.timestamp() if st else None,
                       "end": en.timestamp() if en else None, "bpm": "", "key": "", "deck": cell(l, "Deck")})
    started = (session_start or datetime.fromtimestamp(path.stat().st_mtime)).timestamp()
    return f"My set {datetime.fromtimestamp(started).strftime('%b %-d, %Y')}", started, tracks


def parse_export(path: Path):
    """Serato History export (CSV, or the plain-text table). Returns (name, started, tracks)."""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    lines = [l for l in text.replace("\ufeff", "").splitlines() if l.strip()]
    fixed = _parse_fixed(lines, path)
    if fixed is not None:
        return fixed
    hdr_i = next((i for i, l in enumerate(lines)
                  if re.search(r"\b(name|title)\b", l, re.I) and re.search(r"artist", l, re.I)), None)
    if hdr_i is None:
        return None
    dialect = "\t" if lines[hdr_i].count("\t") > lines[hdr_i].count(",") else ","
    rows = list(csv.reader(io.StringIO("\n".join(lines[hdr_i:])), delimiter=dialect))
    head = [_norm_header(h) for h in rows[0]]

    def col(*names):
        return next((head.index(n) for n in names if n in head), None)

    c_title, c_artist = col("name", "title", "track", "song"), col("artist")
    c_start, c_end = col("starttime", "start", "time"), col("endtime", "end")
    c_bpm, c_key, c_deck = col("bpm"), col("key"), col("deck")
    if c_title is None:
        return None
    # a session date may sit in a line above the header, or in the file name
    base = None
    for l in lines[:hdr_i] + [path.stem]:
        m = re.search(r"(\d{4})[-_/](\d{1,2})[-_/](\d{1,2})", l) or re.search(r"(\d{1,2})[-_/](\d{1,2})[-_/](\d{4})", l)
        if m:
            g = m.groups()
            try:
                base = datetime(int(g[0]), int(g[1]), int(g[2])) if len(g[0]) == 4 else datetime(int(g[2]), int(g[0]), int(g[1]))
                break
            except ValueError:
                pass
    base = base or datetime.fromtimestamp(path.stat().st_mtime)
    tracks, last = [], None
    for r in rows[1:]:
        if len(r) <= c_title or not r[c_title].strip():
            continue
        title = r[c_title].strip()
        artist = r[c_artist].strip() if c_artist is not None and c_artist < len(r) else ""
        if not artist and " - " in title:
            artist, title = [x.strip() for x in title.split(" - ", 1)]
        # Serato's first row is the session itself (its date and total time), not a track
        if not artist and re.search(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}|\b(19|20)\d{2}\b", title):
            continue
        if title.lower() in ("name", "title") or (title, artist) == last:
            continue
        get = lambda c: r[c].strip() if c is not None and c < len(r) else ""
        start, end = _parse_time(get(c_start), base), _parse_time(get(c_end), base)
        if tracks and start and tracks[-1]["start"] and start < tracks[-1]["start"] - 6 * 3600:
            start += 86400                      # set ran past midnight
            end = end + 86400 if end else end
        if start and end and end < start:
            end += 86400
        tracks.append({"title": title, "artist": artist, "start": start, "end": end,
                       "bpm": get(c_bpm), "key": get(c_key), "deck": get(c_deck)})
        last = (title, artist)
    started = next((t["start"] for t in tracks if t["start"]), base.timestamp())
    name = f"My set {datetime.fromtimestamp(started).strftime('%b %-d, %Y')}"
    return name, started, tracks


# ---------- legacy session files (best effort) ----------

def parse_session(path: Path, library_by_path):
    """Older Serato binary session: each played track is found by its file path in your library.
    Times are read only when they look like real timestamps."""
    data = path.read_bytes()
    now = time.time()
    tracks = []
    for tag, payload in _records(data):
        if tag != b"oent":
            continue
        for t2, adat in _records(payload):
            if t2 != b"adat":
                continue
            fields, texts, stamps = {}, [], []
            i = 0
            while i + 8 <= len(adat):
                fid = struct.unpack(">I", adat[i:i + 4])[0]
                ln = struct.unpack(">I", adat[i + 4:i + 8])[0]
                val = adat[i + 8:i + 8 + ln]
                i += 8 + ln
                if ln == 4:
                    v = struct.unpack(">I", val)[0]
                    if 1_100_000_000 < v < now + 86400:
                        stamps.append((fid, v))
                elif ln >= 2 and ln % 2 == 0:
                    try:
                        s = val.decode("utf-16-be").rstrip("\x00")
                        if s and s.isprintable():
                            texts.append(s)
                            fields[fid] = s
                    except UnicodeDecodeError:
                        pass
            fullpath = next((s for s in texts if "/" in s and re.search(r"\.(mp3|m4a|aac|wav|aiff?|flac|alac|ogg|mp4)$", s, re.I)), None)
            lib = library_by_path.get(fullpath.lstrip("/").lower()) if fullpath else None
            if not lib:
                continue
            stamps.sort(key=lambda x: x[0])
            start = stamps[0][1] if stamps else None
            end = stamps[1][1] if len(stamps) > 1 and stamps[1][1] >= stamps[0][1] else None
            tracks.append({"title": lib["title"], "artist": lib["artist"], "start": start, "end": end,
                           "bpm": lib.get("bpm", ""), "key": lib.get("key", ""), "deck": "", "path": lib["path"]})
    # collapse repeated entries (Serato logs loads and ejects)
    out = []
    for t in tracks:
        if out and (out[-1]["title"], out[-1]["artist"]) == (t["title"], t["artist"]):
            continue
        out.append(t)
    started = next((t["start"] for t in out if t["start"]), path.stat().st_mtime)
    return f"My set {datetime.fromtimestamp(started).strftime('%b %-d, %Y')}", started, out


def stable_id(prefix, text):
    return f"{prefix}-{hashlib.sha1(str(text).encode()).hexdigest()[:10]}"


# ---------- Serato 4/5 library database ----------

import sqlite3 as _sqlite3


class _Con(_sqlite3.Connection):
    _mixid_tmp = None


def open_serato_db(db_path=None):
    """Read-only connection to a private copy of Serato's database (Serato may be running and
    writing to it; we never touch the original)."""
    import shutil
    import sqlite3
    import tempfile
    src = Path(db_path or SERATO_DB)
    if not src.exists():
        return None
    tmp = Path(tempfile.mkdtemp(prefix="mixid-serato-"))
    for suffix in ("", "-wal", "-shm"):
        f = Path(str(src) + suffix)
        if f.exists():
            shutil.copy2(f, tmp / (src.name + suffix))
    con = _sqlite3.connect(str(tmp / src.name), factory=_Con)
    con.create_collation("serato_asset_string_comparator", lambda a, b: (a > b) - (a < b))
    con._mixid_tmp = tmp
    return con


def close_serato_db(con):
    import shutil
    tmp = getattr(con, "_mixid_tmp", None)
    con.close()
    if tmp:
        shutil.rmtree(tmp, ignore_errors=True)


def _clean_song(artist, name, file_name):
    artist, name = (artist or "").strip(), (name or "").strip()
    if not artist and " - " in name:
        artist, name = [x.strip() for x in name.split(" - ", 1)]
    if not name and file_name:
        stem = Path(file_name).stem
        artist2, name = ([x.strip() for x in stem.split(" - ", 1)] if " - " in stem else ("", stem))
        artist = artist or artist2
    return artist, name


def _file_path(loc_path, portable_id):
    if not portable_id or portable_id.startswith(("streaming:", "http")):
        return None
    base = loc_path or "/"
    return str(Path(base) / portable_id.lstrip("/"))


SET_GAP_S = 40 * 60        # a pause this long (Serato left open) starts a new set
MIN_SET_SONGS = 4


def read_db_history(con):
    """Your sets from Serato's play history: played tracks in order, split where Serato sat idle."""
    locs = {r[0]: r[1] for r in con.execute("SELECT id, path FROM location")}
    sessions = con.execute("SELECT id, start_time, end_time, name FROM history_session ORDER BY id").fetchall()
    out = []
    for sid, s_start, s_end, s_name in sessions:
        rows = con.execute("""SELECT artist, name, file_name, portable_id, location_id, start_time, end_time, played,
                                     deck, bpm, key, device FROM history_entry
                              WHERE session_id=? ORDER BY start_time, id""", (sid,)).fetchall()
        part, parts, last_t = [], [], None
        for artist, name, fname, pid, loc, st, en, played, deck, bpm, key, device in rows:
            if not played:
                continue
            if last_t is not None and st and st - last_t > SET_GAP_S:
                parts.append(part)
                part = []
            last_t = st or last_t
            a, t = _clean_song(artist, name, fname)
            if not t:
                continue
            if part and (part[-1]["title"].lower(), part[-1]["artist"].lower()) == (t.lower(), a.lower()):
                continue                      # loaded twice in a row
            part.append({"title": t, "artist": a, "start": st, "end": en, "bpm": str(bpm or ""), "key": key or "",
                         "deck": deck or "", "path": _file_path(locs.get(loc), pid), "device": device or ""})
        parts.append(part)
        for i, p in enumerate(x for x in parts if len(x) >= MIN_SET_SONGS):
            started = p[0]["start"] or s_start
            when = datetime.fromtimestamp(started)
            out.append({"id": stable_id("db", f"{sid}-{i}"), "session": sid,
                        "name": f"My set {when.strftime('%b %-d, %Y')} {when.strftime('%-I:%M %p').lower()}",
                        "started": started, "tracks": p})
    return out


def import_db(store, db_path=None):
    """Bring in (or refresh) every set from Serato's database. Returns counts, or None if there's no database."""
    con = open_serato_db(db_path)
    if con is None:
        return None
    try:
        sets = read_db_history(con)
    finally:
        close_serato_db(con)
    added = updated = 0
    for st in sets:
        cur = store.sets.get(st["id"])
        if cur and len(cur["tracks"]) == len(st["tracks"]):
            continue
        store.add(st["id"], st["name"], st["started"], st["tracks"], source="Serato history", origin=f"db:{st['session']}")
        added += cur is None
        updated += cur is not None
    store.save()
    return {"db_sets": len(sets), "db_added": added, "db_updated": updated}


def read_db_library(con):
    """Every audio file in your Serato library (Serato 4/5), shaped like serato.read_database's tracks."""
    locs = {r[0]: r[1] for r in con.execute("SELECT id, path FROM location")}
    out = []
    for artist, name, fname, pid, loc, bpm, key, missing, plays, genre, length_ms in con.execute(
            "SELECT artist, name, file_name, portable_id, location_id, bpm, key, is_missing, dj_play_count, genre, length_ms "
            "FROM asset WHERE type='audio'"):
        path = _file_path(locs.get(loc), pid)
        if not path:
            continue
        a, t = _clean_song(artist, name, fname)
        out.append({"path": path, "artist": a, "title": t, "bpm": str(bpm or ""), "key": key or "",
                    "missing": bool(missing), "plays": plays or 0, "genre": genre or "",
                    "length": round(length_ms / 1000) if length_ms else None})
    return out


def find_sources():
    exports = sorted([p for p in EXPORT_DIR.glob("*") if p.suffix.lower() in (".csv", ".txt")],
                     key=lambda p: -p.stat().st_mtime) if EXPORT_DIR.exists() else []
    sessions = sorted(SESSIONS_DIR.glob("*.session"), key=lambda p: -p.stat().st_mtime) if SESSIONS_DIR.exists() else []
    return exports, sessions


def import_all(store: SetStore, library_tracks, db_path=None):
    """Import your sets: Serato 4/5's database first, then export files and old session files."""
    db = None
    try:
        db = import_db(store, db_path)
    except Exception as e:
        db = {"db_error": str(e)[:200]}
    exports, sessions = find_sources()
    known = {s["origin"] for s in store.sets.values()}
    by_path = {}
    for t in library_tracks:
        by_path[t["rel"].lower()] = t
        by_path[t["path"].lstrip("/").lower()] = t
    added = skipped = failed = 0
    for p in exports:
        if str(p) in known:
            skipped += 1
            continue
        try:
            res = parse_export(p)
        except Exception:
            res = None
        if res and store.add(stable_id("exp", p), *res, source="history export", origin=p):
            added += 1
        else:
            failed += 1
    for p in sessions:
        if str(p) in known:
            skipped += 1
            continue
        try:
            res = parse_session(p, by_path)
        except Exception:
            res = None
        if res and store.add(stable_id("ses", p), *res, source="session file", origin=p):
            added += 1
        else:
            failed += 1
    store.save()
    res = {"added": added + ((db or {}).get("db_added") or 0), "already": skipped, "unreadable": failed,
           "exports_found": len(exports), "sessions_found": len(sessions)}
    res.update(db or {"db_sets": None})
    return res


# ---------- crates ----------

def read_db_crates(con):
    """Your Serato crates (Serato 4/5 database): [{"id", "name", "paths": [file paths in crate order]}]."""
    locs = {r[0]: r[1] for r in con.execute("SELECT id, path FROM location")}
    rows = con.execute("SELECT id, parent_id, name, type, list_order FROM container").fetchall()
    by_id = {r[0]: r for r in rows}
    root = next((r[0] for r in rows if r[2] == "Serato Library root"), None)
    if root is None:
        return []

    def path_of(cid):
        names = []
        while cid is not None and cid != root:
            r = by_id.get(cid)
            if not r:
                return None
            names.append(r[2])
            cid = r[1]
        return " > ".join(reversed(names)) if cid == root else None

    out = []
    for cid, parent, name, typ, order in rows:
        if typ != 1:
            continue
        full = path_of(cid)
        if not full:
            continue
        items = con.execute("""SELECT a.portable_id, a.location_id FROM container_asset ca
                               JOIN location_container lc ON lc.id = ca.location_container_id
                               JOIN asset a ON a.id = ca.asset_id
                               WHERE lc.container_id = ? ORDER BY ca.list_order, ca.id""", (cid,)).fetchall()
        paths = [p for p in (_file_path(locs.get(loc), pid) for pid, loc in items) if p]
        if paths:
            out.append({"id": f"db-{cid}", "name": full, "paths": paths})
    out.sort(key=lambda c: c["name"].lower())
    return out


def read_file_crates(serato_dir=None):
    """Older Serato: crates as files in _Serato_/Subcrates (names use %% for nesting)."""
    import serato
    d = Path(serato_dir or SERATO) / "Subcrates"
    out = []
    for f in sorted(d.glob("*.crate")) if d.exists() else []:
        try:
            rels = serato.read_crate(f)
        except Exception:
            continue
        paths = ["/" + r.lstrip("/") for r in rels]
        if paths:
            out.append({"id": "file-" + f.stem, "name": f.stem.replace("%%", " > "), "paths": paths})
    return out


def all_crates():
    con = open_serato_db()
    if con is not None:
        try:
            crates = read_db_crates(con)
        finally:
            close_serato_db(con)
        if crates:
            return crates
    return read_file_crates()
