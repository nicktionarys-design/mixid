"""
Where to check next.

The planner is stateless: it looks only at the samples already taken (job.hits)
and decides the next offsets. That keeps pause/resume exact: after a restart
it simply continues from what's on disk.

Modes
  thorough : a sample every `detail` seconds (the original behavior)
  smart    : jump ahead while the same song keeps playing; when the song
             changes (or nothing matches), bisect back until the change is
             pinned down to within `detail` seconds
  fast     : check right after each timestamp the creator listed, then only
             fill gaps that look suspicious; falls back to smart if the
             creator's list has no timestamps
"""

import re

FAST_SPAN = 300          # in fast mode, a gap this long between two matched songs still gets a check
EDGE = 5                 # don't sample in the last few seconds


def _key(m):
    if not m:
        return None
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", re.sub(r"\(.*?\)|\[.*?\]", "", (s or "").lower()))
    return norm(m.get("title")), norm(m.get("artist"))


PREDICT = False          # simulated on 120 mixes: saves ~4% on long blends, costs ~3% elsewhere; kept for later
PRED_BACK = 20.0         # DJs usually start mixing out this long before a song ends
PRED_FRONT = True
PRED_GAP = False         # simulated: probing gaps at the predicted end costs more than plain bisecting
PRED_START = False
MAX_STEP_MULT = 1.5
LONG_PLAY = 150.0        # only predict once this mix's songs are playing this long on average (long blends)


def _end(t, m):
    """Mix time where this song would run out, or None."""
    if not PREDICT or not m or m == "pending" or m.get("pos") is None or not m.get("len"):
        return None
    left = m["len"] - m["pos"]
    return t + left if left > 0 else None


def _start(t, m):
    """Earliest mix time this song could have started (it can't start before its own beginning)."""
    if not PREDICT or not m or m == "pending" or m.get("pos") is None:
        return None
    return t - m["pos"]


def _long_blends(pts):
    """True when the songs settled so far in this mix played long (median run of a song >= LONG_PLAY s)."""
    runs, cur, first, last = [], None, None, None
    for t, m in pts:
        k = _key(m) if m and m != "pending" else None
        if not k:
            continue
        if k != cur:
            if cur is not None:
                runs.append(last - first)
            cur, first = k, t
        last = t
    if len(runs) < 4:
        return False
    runs.sort()
    return runs[len(runs) // 2] >= LONG_PLAY - 60      # a song's first-to-last sample undercounts its run by ~1 jump


def jump_for(detail):
    return max(60.0, 2 * detail)


def _sorted(hits):
    return sorted(((round(h[0], 2), h[1]) for h in hits), key=lambda x: x[0])


def _drop_blips(pts, jump):
    """Ignore a lone miss sitting inside one song (same song heard on both sides, close together):
    Shazam misses ~10% of clips even mid-song, and chasing those wastes checks."""
    out = []
    for i, (t, m) in enumerate(pts):
        if not m or m == "pending":
            if m != "pending":
                prev = next((p for p in reversed(pts[:i]) if p[1] and p[1] != "pending"), None)
                nxt = next((p for p in pts[i + 1:] if p[1] and p[1] != "pending"), None)
                if prev and nxt and _key(prev[1]) == _key(nxt[1]) and nxt[0] - prev[0] <= 1.5 * jump:
                    continue
        out.append((t, m))
    return out


def _gap_resolved(a, b, detail, jump, mode):
    (ta, ma), (tb, mb) = a, b
    gap = tb - ta
    if gap <= detail + 0.01:
        return True
    ka, kb = _key(ma), _key(mb)
    if ka and kb and ka == kb and gap <= 1.5 * jump + 0.01:
        return True
    if not ka and not kb and gap <= 2 * detail + 0.01:     # nothing identifiable here: 2x coarser is enough
        return True
    if mode == "fast":
        if ka and kb and gap <= FAST_SPAN:          # trust the creator's list between two confirmed songs
            return True
        if (not ka or not kb) and gap <= 2 * detail:  # coarser around misses
            return True
    return False


def fast_seeds(job):
    starts = sorted({c["start"] for c in (job.creator_tracks or []) if c.get("start") is not None})
    seeds = []
    for i, s in enumerate(starts):
        nxt = starts[i + 1] if i + 1 < len(starts) else job.duration
        t = s + min(25.0, max(5.0, (nxt - s) / 3))      # a little past the listed time, clear of the transition
        if t < job.duration - EDGE:
            seeds.append(round(t, 2))
    return seeds


def effective_mode(job):
    if job.mode == "fast" and not fast_seeds(job):
        return "smart"
    return job.mode or "smart"


def candidates(job, pending=(), k=2):
    """Up to k offsets worth checking next, earliest first. `pending` = offsets already in flight."""
    mode = effective_mode(job)
    detail = float(job.interval)
    dur = job.duration
    taken = {round(h[0], 2) for h in job.hits} | {round(p, 2) for p in pending}
    out = []

    def add(t):
        t = round(max(0.0, t), 2)
        if t < dur - EDGE and t not in taken and t not in out:
            out.append(t)

    if mode == "thorough":
        for t in job.offsets():
            if len(out) >= k:
                break
            add(t)
        return out

    if mode == "fast":
        for t in fast_seeds(job):
            if len(out) >= k:
                return out
            add(t)

    jump = jump_for(detail)
    # pending samples count as "unknown" points, so gaps aren't split twice
    pts = _sorted(job.hits) + [(round(p, 2), "pending") for p in pending]
    pts.sort(key=lambda x: x[0])
    pts = _drop_blips(pts, jump)
    if not pts or pts[0][0] > 0.01:
        add(0.0)
    for a, b in zip(pts, pts[1:]):
        if len(out) >= k:
            return out
        if a[1] == "pending" or b[1] == "pending":
            continue
        if not _gap_resolved(a, b, detail, jump, mode):
            lo, hi = a[0], b[0]
            mid = (lo + hi) / 2
            if PRED_GAP and _key(a[1]) and _key(a[1]) != _key(b[1]):
                e = _end(*a)
                st = _start(*b) if PRED_START else None
                guess = None
                if e is not None and lo + detail < e - PRED_BACK < hi - detail / 2:
                    guess = e - PRED_BACK                 # song A should be ending about here
                elif st is not None and lo + detail < st < hi - detail / 2:
                    guess = st + detail / 2               # song B can't have started before here
                if guess is not None:
                    mid = guess
            add(mid)
    # frontier: step forward from the last point
    if pts:
        last_t, last_m = pts[-1]
        matched = last_m == "pending" or bool(last_m)      # optimistic about checks still in flight
        step = jump if matched else max(detail, jump / 2)
        e = _end(last_t, last_m) if PRED_FRONT and matched and _long_blends(pts) else None
        if e is not None:
            # jump to just before the song should end, but not further than 2 jumps
            step = min(max(detail, e - last_t - PRED_BACK), MAX_STEP_MULT * jump)
        if mode == "fast" and matched:
            step = FAST_SPAN
        t = last_t + step
        while len(out) < k and t < dur - EDGE:
            add(t)
            t += step
        # make sure the very end gets looked at
        if len(out) < k and dur - EDGE - last_t > detail and not out:
            add(dur - EDGE - 1)
    return out[:k]


def coverage(job):
    """Fraction of the mix that's settled (0..1), for the progress bar."""
    if not job.duration:
        return 0.0
    if effective_mode(job) == "thorough":
        total = len(job.offsets()) or 1
        return min(1.0, len(job.hits) / total)
    detail = float(job.interval)
    jump = jump_for(detail)
    mode = effective_mode(job)
    pts = _drop_blips(_sorted(job.hits), jump)
    if not pts:
        return 0.0
    covered = min(pts[0][0], detail) if pts[0][0] <= detail else 0.0
    for a, b in zip(pts, pts[1:]):
        if _gap_resolved(a, b, detail, jump, mode):
            covered += b[0] - a[0]
    end = job.duration - EDGE
    if end - pts[-1][0] <= detail:
        covered += max(0.0, job.duration - pts[-1][0])
    return max(0.0, min(1.0, covered / job.duration))


def estimate_total(job):
    """Rough number of checks the whole mix will take."""
    if effective_mode(job) == "thorough":
        return len(job.offsets())
    n = len(job.hits)
    cov = coverage(job)
    if n < 5 or cov <= 0.02:
        # before there's data: assume ~3 min songs
        per_song = 4 if effective_mode(job) == "smart" else 2
        return max(n, int(job.duration / 180 * per_song) + 1)
    return max(n, int(round(n / cov)))


def still_needed(job, off):
    """A spot set aside during a Shazam rest is skipped later if what memory found
    around it already settles it (same song on both sides, close together)."""
    detail = float(job.interval)
    jump = jump_for(detail)
    pts = _drop_blips(_sorted(job.hits), jump)
    if any(abs(t - off) < detail / 2 for t, _ in pts):
        return False
    prev = next((p for p in reversed(pts) if p[0] < off), None)
    nxt = next((p for p in pts if p[0] > off), None)
    if prev and nxt and _key(prev[1]) and _key(prev[1]) == _key(nxt[1]) and nxt[0] - prev[0] <= 1.5 * jump:
        return False
    return True
