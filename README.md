# MixID

A personal Mac app that finds the songs in long DJ mixes (on YouTube), then helps you prep and review your own sets with Serato.

It runs as a local web app (aiohttp on 127.0.0.1) inside a native window (pywebview). All data stays on your Mac in `~/Library/Application Support/MixID`.

## What it does
- **Identify mixes:** samples a mix, recognizes songs with Shazam (via shazamio) and a local song memory (audio fingerprints), and uses creator tracklists and Apple preview clips to need fewer Shazam lookups. It stays under Shazam's learned limits: about 3 a minute and a rolling 24-hour budget.
- **Serato:** reads Serato 5 history and library (`master.sqlite`), crates, beatgrids and hot cues. It writes suggested hot cues into empty slots, with undo, and saves crates.
- **Prep:** set builder, crate check and reorder, next-song finder, a 0-100 match score, phrase markers, vocal-overlap warnings, practice queue.
- **Review:** report cards for your own recordings (blends, beat sync, dips, dead air), Coach, transition log, what's rising.
- **Stability:** heavy measuring runs in a low-priority background process (`bgworker.py`), on the GPU through MLX on Apple Silicon. Also: crash log, a watchdog for stuck scans, a startup health check, atomic file writes, fast clean quit, and an in-app updater.

## Layout
- `app/`: the Python app and `ui.html` (single-file UI).
- `packaging/MixID.app`: the app bundle shell. `Contents/MacOS/MixID` sets up Homebrew, ffmpeg, yt-dlp and a Python venv on first launch.
- `tests/run_tests.py`: the test suite (synthetic audio, throwaway data folder).
- `build.sh`: runs the tests and builds `dist/MixID-<version>.zip`.

## Install
Download the latest **MixID-x.x.x.dmg** from [Releases](../../releases), open it, and drag MixID into Applications. The DMG includes a picture with every step, including the one-time **Open Anyway** step in System Settings (MixID isn't signed by Apple yet). The first launch installs Homebrew, Python, ffmpeg and yt-dlp in a Terminal window (10 to 20 minutes).

## Release a new version
1. Bump `APP_VERSION` in `app/server.py`.
2. Commit, then tag and push: `git tag v4.3.2 && git push origin main v4.3.2`.
3. GitHub Actions (`.github/workflows/release.yml`) runs the tests on a Mac, builds the DMG with `scripts/make_dmg.sh` and publishes it as a Release.

## Build
```
./build.sh                 # tests + zip
SKIP_TESTS=1 ./build.sh    # zip only
./scripts/make_dmg.sh      # tests + DMG (macOS only)
```
Install by unzipping into /Applications, or from inside the app: **Settings > Install an update**.

## Requirements
macOS on Apple Silicon (Intel works, but vocal measuring runs on the CPU). The launcher installs everything else.
