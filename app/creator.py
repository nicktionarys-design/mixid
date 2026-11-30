"""
Creator tracklist check: pull the tracklist the uploader wrote (YouTube chapters
or the description), then score how closely MixID's results match it.
"""

import re
from difflib import SequenceMatcher

TS_RE = re.compile(r"(?<![\d:])(?:\d{1,2}:)?\d{1,2}:\d{2}(?![\d:])")
SKIP_RE = re.compile(
    r"https?://|www\.|\.com\b|instagram|tiktok|twitter|facebook|subscribe|follow me|soundcloud\.|"
    r"patreon|booking|merch|copyright|all rights|@\w|#\w|spotify\.|apple music|donate|support the",
    re.I)
FILLER = {"intro", "outro", "start", "end", "tracklist", "track list", "setlist", "id", "id - id", "unknown"}


def ts_to_sec(s: str) -> int:
    parts = [int(p) for p in s.split(":")]
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def _unbalanced_trim(s: str) -> str:
    s = s.strip(" \"'")
    for _ in range(3):
        if s and s[0] in "[(" and s.count(s[0]) > s.count({"(": ")", "[": "]"}[s[0]]):
            s = s[1:].strip()
        if s and s[-1] in ")]" and s.count(s[-1]) > s.count({")": "(", "]": "["}[s[-1]]):
            s = s[:-1].strip()
    return s


def parse_line(line: str, start=None):
    raw = line.strip()
    if not raw or len(raw) > 200 or SKIP_RE.search(raw):
        return None
    text = raw
    if start is None:
        m = TS_RE.search(raw)
        # only treat it as the track's timestamp if it sits at the start or end of the line
        if m and (m.start() <= 8 or m.end() >= len(raw) - 2):
            start = ts_to_sec(m.group(0))
            text = raw[:m.start()] + " " + raw[m.end():]
    text = re.sub(r"\[\s*\]|\(\s*\)", " ", text)                 # brackets left by a removed timestamp
    text = re.sub(r"^\s*\d{1,3}[.)]\s+", "", text.strip())      # "12. " / "3) "
    text = text.strip(" \t-–—|:•*>").strip()
    while text and text[0] in "[(" and text.count(text[0]) > text.count("])"["[(".index(text[0])]):
        text = text[1:].strip()
    while text and text[-1] in ")]" and text.count(text[-1]) > text.count("(["[")]".index(text[-1])]):
        text = text[:-1].strip()
    text = re.sub(r"\s{2,}", " ", text)
    if len(text) < 2 or text.lower() in FILLER:
        return None
    m = re.match(r"^(?P<t>.+?)\s+by\s+(?P<a>.+)$", text, re.I)
    if m:
        artist, title = m.group("a"), m.group("t")
    else:
        parts = re.split(r"\s+[-–—~|]\s+|\s[–—]|[–—]\s|\s+-(?=\S)|(?<=\S)-\s+", text, maxsplit=1)
        if len(parts) == 2:
            artist, title = parts
        else:
            artist, title = "", text
    artist, title = _unbalanced_trim(artist), _unbalanced_trim(title)
    if not title:
        return None
    return {"start": start, "artist": artist, "title": title, "raw": raw}


def parse_tracklist(description: str = "", chapters=None):
    """Returns (tracks, source) where source is 'chapters', 'description' or ''."""
    if chapters and len(chapters) >= 5:
        out = []
        for c in chapters:
            item = parse_line(c.get("title", ""), start=int(c.get("start_time") or 0))
            if item:
                out.append(item)
        # chapters like "Intro / Part 1 / Part 2" aren't a tracklist: most entries must read "Artist - Title"
        songlike = sum(1 for i in out if i["artist"])
        if len(out) >= 5 and songlike >= 0.6 * len(out):
            return out, "chapters"
    items = [parse_line(l) for l in (description or "").splitlines()]
    items = [i for i in items if i]
    timed = [i for i in items if i["start"] is not None]
    if len(timed) >= 3:
        return timed, "description"
    listed = [i for i in items if i["artist"]]
    if len(listed) >= 4:
        return listed, "description"
    return [], ""


# ---------- comparison ----------

def _w(s: str) -> str:
    s = (s or "").lower().replace("&", " and ")
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"\b(feat|ft|featuring|prod)\b\.?.*", " ", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _sim(a, b):
    return SequenceMatcher(None, a, b).ratio() if a and b else 0.0


def song_score(owner: dict, found: dict) -> float:
    ot, oa = _w(owner["title"]), _w(owner["artist"])
    ft, fa = _w(found["title"]), _w(found["artist"])
    if not ft:
        return 0.0
    if not oa:   # creator wrote one blob of text
        line = ot
        s = max(_sim(line, ft), _sim(line, f"{fa} {ft}"), _sim(line, f"{ft} {fa}"))
        if len(ft) > 3 and ft in line:
            s = max(s, 0.9)
        return s
    straight = 0.65 * _sim(ot, ft) + 0.35 * _sim(oa, fa)
    swapped = 0.65 * _sim(oa, ft) + 0.35 * _sim(ot, fa)
    s = max(straight, swapped)
    title_hit = len(ft) > 3 and (ft in ot or ot in ft or ft in oa or oa in ft)
    artist_hit = bool(fa) and (fa in f"{oa} {ot}" or _sim(oa, fa) > 0.6 or _sim(ot, fa) > 0.6
                               or fa.split(" ")[0] in f"{oa} {ot}".split())
    if title_hit and artist_hit:
        s = max(s, 0.9)
    return s


THRESHOLD = 0.72


def compare(creator_tracks, found_tracks, scanned_to=None):
    """Match the creator's list against MixID's tracklist.
    scanned_to: while a scan is still running, creator tracks that start after this
    point are marked 'pending' instead of 'missed'."""
    pairs = []
    for i, o in enumerate(creator_tracks):
        for j, f in enumerate(found_tracks):
            sc = song_score(o, f)
            if sc >= THRESHOLD:
                dt = abs(o["start"] - f["start"]) if o["start"] is not None else 0
                pairs.append((sc, -dt, i, j))
    pairs.sort(reverse=True)
    o_to_f, used = {}, set()
    for sc, _, i, j in pairs:
        if i not in o_to_f and j not in used:
            o_to_f[i] = (j, sc)
            used.add(j)

    rows, deltas = [], []
    for i, o in enumerate(creator_tracks):
        row = {"n": i + 1, "c_start": o["start"], "c_artist": o["artist"], "c_title": o["title"]}
        if i in o_to_f:
            j, sc = o_to_f[i]
            f = found_tracks[j]
            row.update(status="found", f_start=f["start"], f_artist=f["artist"], f_title=f["title"],
                       score=round(sc, 2))
            if o["start"] is not None:
                row["delta"] = f["start"] - o["start"]
                deltas.append(abs(row["delta"]))
        elif scanned_to is not None and o["start"] is not None and o["start"] > scanned_to:
            row["status"] = "pending"
        else:
            row["status"] = "missed"
        rows.append(row)

    extras = [{"start": f["start"], "artist": f["artist"], "title": f["title"]}
              for j, f in enumerate(found_tracks) if j not in used]
    counted = [r for r in rows if r["status"] != "pending"]
    found_n = sum(1 for r in counted if r["status"] == "found")
    deltas.sort()
    return {
        "listed": len(creator_tracks),
        "checked": len(counted),
        "found": found_n,
        "pct": round(100 * found_n / len(counted)) if counted else None,
        "median_offset": deltas[len(deltas) // 2] if deltas else None,
        "within_60s": sum(1 for d in deltas if d <= 60),
        "has_times": any(o["start"] is not None for o in creator_tracks),
        "rows": rows,
        "extras": extras,
    }


def tracklist_from_comments(comments):
    """Pick a tracklist out of YouTube comments: pinned first, then the uploader's,
    then whichever top comment parses into the longest tracklist."""
    def rank(c):
        return (0 if c.get("is_pinned") else 1 if c.get("author_is_uploader") else 2, -(c.get("like_count") or 0))
    best, best_src = [], ""
    for c in sorted(comments or [], key=rank):
        tracks, _ = parse_tracklist(c.get("text") or "")
        if len(tracks) < 4:
            continue
        src = "pinned comment" if c.get("is_pinned") else "uploader's comment" if c.get("author_is_uploader") else "top comment"
        if c.get("is_pinned") or c.get("author_is_uploader"):
            return tracks, src
        if len(tracks) > len(best):
            best, best_src = tracks, src
    return best, best_src
