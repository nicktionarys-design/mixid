#!/usr/bin/env python3
"""
mixid (Terminal version): identify the songs in a long mix with a live progress bar.
Shares sessions with the MixID app, so a run started here also shows up there.

  ./mixid "https://www.youtube.com/watch?v=..."
  ./mixid URL --interval 10
  Ctrl+C pauses (progress saved). Run the same command again to resume.
"""

import argparse
import asyncio
import shutil
import sys
import time

import mixid_core as core
from mixid_core import Job, RateLimiter, fmt_ts, fmt_dur

CLEAR = "\r\033[K"


def bar_line(job: Job, started: float) -> str:
    s = job.summary()
    width = max(10, min(40, shutil.get_terminal_size((100, 20)).columns - 60))
    filled = int(s["progress"] * width)
    bar = "█" * filled + "░" * (width - filled)
    pct = f"{s['progress'] * 100:5.1f}%"
    if job.status == "downloading":
        info = "downloading audio"
    elif job.status == "scanning":
        info = f"{s['done']}/{'~' if s['total_is_estimate'] else ''}{s['total']} checks · {s['tracks']} tracks"
        if s["eta_str"]:
            info += f" · ~{s['eta_str']} left"
    else:
        info = job.status
    return f"{CLEAR}  [{bar}] {pct}  {info}"


async def main():
    p = argparse.ArgumentParser(description="Identify songs in a long mix.")
    p.add_argument("source", help="YouTube URL or path to a local audio/video file")
    p.add_argument("--mode", choices=["smart", "fast", "thorough"], default="smart",
                   help="smart (default): skip ahead while a song plays; fast: use the creator's timestamps; "
                        "thorough: check every interval")
    p.add_argument("--interval", type=float, default=15,
                   help="detail in seconds: how precisely changes are pinned down (thorough: spacing). Default 15")
    p.add_argument("--sample", type=float, default=12, help="sample length in seconds (default 12)")
    p.add_argument("--engine", choices=["shazam", "audd"], default="shazam")
    p.add_argument("--audd-token", default="")
    p.add_argument("--delay", type=float, default=1.5, help="seconds between lookups (default 1.5)")
    p.add_argument("--no-rest", action="store_true", help="never pause for Shazam's limit; just keep slowing down")
    p.add_argument("--rest", type=float, default=10, help="first rest in minutes when Shazam blocks (default 10)")
    p.add_argument("--min-hits", type=int, default=1, help="only list songs matched in N+ samples")
    p.add_argument("--out", default=str(core.OUT_DIR), help="where to save the tracklist")
    p.add_argument("--fresh", action="store_true", help="ignore saved progress and start over")
    p.add_argument("--quiet", action="store_true", help="only show the progress bar, not each sample")
    args = p.parse_args()

    # resume a matching unfinished session, if there is one
    job = None
    if not args.fresh:
        for j in Job.load_all():
            if j.source == args.source and j.interval == args.interval and j.status != "done" \
                    and (j.mode or "smart") == args.mode:
                job = j
                break
    if job:
        print(f"Resuming saved session: {len(job.hits)} samples already done.")
    else:
        job = Job(args.source, interval=args.interval, sample=args.sample, engine=args.engine, mode=args.mode)
    job.status = "queued"
    job.save()

    try:
        engine = core.make_engine(args.engine, args.audd_token)
    except Exception as e:
        sys.exit(f"Could not start the recognizer: {e}")
    limiter = RateLimiter(args.delay)
    limiter.configure_rests(enabled=not args.no_rest, start_s=args.rest * 60)
    started = time.time()
    interactive = sys.stdout.isatty()

    def on_hit(j, off, match, ok):
        if args.quiet:
            return
        label = f"{match['artist']} - {match['title']}" if match else ("(lookup failed)" if not ok else "(no match)")
        print(f"{CLEAR}  {fmt_ts(off):>8}  {label}")
        if interactive:
            sys.stdout.write(bar_line(j, started))
            sys.stdout.flush()

    task = asyncio.create_task(job.run(engine, limiter, on_hit))
    announced = False
    try:
        while not task.done():
            if job.status == "scanning" and not announced:
                import planner
                print(f"{CLEAR}\n'{job.display_title()}' is {fmt_ts(job.duration)} long. "
                      f"{planner.effective_mode(job).capitalize()} mode, {job.interval:g}s detail.\n")
                announced = True
            if interactive:
                sys.stdout.write(bar_line(job, started))
                sys.stdout.flush()
            await asyncio.sleep(0.5)
        await task
    except asyncio.CancelledError:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        print(f"{CLEAR}\nPaused. Progress saved ({len(job.hits)}/{job.total} samples). "
              f"Run the same command to resume.")
        return 130

    if job.status == "error":
        print(f"{CLEAR}\nStopped with an error: {job.error}\n"
              f"Progress is saved; fix the issue and run the same command to resume.")
        return 1

    from pathlib import Path
    path = job.export(Path(args.out))
    tracks = job.tracks(args.min_hits)
    print(f"{CLEAR}\n" + "=" * 60)
    print(job.tracklist_text().rstrip())
    print("=" * 60)
    matched = sum(1 for _, m in job.hits if m)
    print(f"\n{len(tracks)} tracks found. {matched}/{len(job.hits)} samples matched. "
          f"Took {fmt_dur(time.time() - started)}.")
    if job.fail_count:
        print(f"{job.fail_count} lookups failed. If that's a lot, try --delay 3.")
    if limiter.gap > args.delay:
        print(f"Auto-slowdown kicked in: ended at {limiter.gap:g}s between lookups (you set {args.delay:g}s).")
    u = core.USAGE.summary()["shazam"]
    print(f"Shazam lookups today: {u['today'].get('total', 0)} · last 7 days: {u['week'].get('total', 0)}")
    print(f"Saved: {path} (and .csv)")

    comp = job.comparison()
    if comp:
        print(f"\nCreator's tracklist ({job.creator_source}): MixID found {comp['found']} of {comp['checked']} "
              f"songs ({comp['pct']}%).")
        missed = [r for r in comp["rows"] if r["status"] == "missed"]
        if missed:
            print("  Missed:")
            for r in missed:
                ts = fmt_ts(r["c_start"]) if r["c_start"] is not None else "     "
                print(f"    {ts:>8}  {r['c_artist']} - {r['c_title']}".replace(" -  ", " "))
        if comp["extras"]:
            print("  Found but not in the creator's list:")
            for e in comp["extras"]:
                print(f"    {fmt_ts(e['start']):>8}  {e['artist']} - {e['title']}")
    elif job.creator_checked and core.is_url(job.source):
        print("\nNo tracklist in the video's description to compare against.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
