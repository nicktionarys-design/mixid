"""
Learns Shazam's two limits from MixID's own lookup log (usage.jsonl).

1. Per minute: each time Shazam starts refusing after a quiet stretch, count the lookups in the
   minute before. The number that keeps showing up is how many it lets through per rolling minute.
2. Per 24 hours: a "long block" is a refusal after which the next hour lets fewer than 20 lookups
   through. The fewest successful lookups in the 24 hours before any long block is the daily ceiling.
"""

import bisect
import collections
import time

DEFAULT_PER_MIN = 3
QUIET_S = 600            # a refusal this long after the previous one starts a new episode
MIN_EPISODES = 3


def analyze(events, now=None):
    now = now or time.time()
    S = sorted((e for e in events if e.get("svc") == "shazam" and "result" in e), key=lambda e: e["t"])
    T = [e["t"] for e in S]
    ok = [e["t"] for e in S if e["result"] != "throttled"]
    refused = [e["t"] for e in S if e["result"] == "throttled"]

    def n_all(t, w):
        return bisect.bisect_left(T, t) - bisect.bisect_left(T, t - w)

    def n_ok(t0, t1):
        return bisect.bisect_left(ok, t1) - bisect.bisect_left(ok, t0)

    episodes, last = [], -1e18
    for t in refused:
        if t - last > QUIET_S:
            episodes.append(t)
        last = t

    counts = collections.Counter(n_all(t, 60) for t in episodes)
    per_min, agree = None, 0
    if len(episodes) >= MIN_EPISODES:
        # the lowest count that explains most refusals: the limit is what got through before the refusal
        common, agree = counts.most_common(1)[0]
        per_min = max(1, min(common, min(counts)))
        agree = sum(v for k, v in counts.items() if k <= common)

    blocks = []
    for t in episodes:
        if t + 3600 > now:
            continue                               # can't judge the hour after yet
        after = n_ok(t, t + 3600)
        before = n_ok(t - 86400, t)
        if after < 20 and before >= 300:
            blocks.append({"at": t, "before": before, "after_hour": after})
    daily = min((b["before"] for b in blocks), default=None)
    suggest = int(daily * 0.9 // 50 * 50) if daily else None
    span_h = (T[-1] - T[0]) / 3600 if len(T) > 1 else 0
    return {"per_min": per_min or DEFAULT_PER_MIN, "per_min_learned": per_min is not None,
            "per_min_counts": {str(k): v for k, v in sorted(counts.items())}, "episodes": len(episodes),
            "per_min_agree": agree, "daily": daily, "daily_blocks": len(blocks), "suggest_budget": suggest,
            "lookups": len(S), "refused": len(refused), "span_hours": round(span_h, 1), "at": now}
