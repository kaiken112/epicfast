# epicfast

A fast, adaptive, multi-CDN downloader for Epic Games Store builds. Login and manifest
parsing come from [Legendary](https://github.com/derrod/legendary); the download engine is new.

## Why

Legendary (and so Heroic) downloads with at most 16 worker processes, each fetching one
chunk at a time from a **single** CDN, and funnels everything through a **single sequential
file writer**. When one connection to the CDN is slow but your line is fast, that is the limit.

epicfast changes the parts that limit you:

| | Legendary | epicfast |
|---|---|---|
| Connections | fixed, max 16 | adaptive, ramps to the knee (up to 128), backs off on errors |
| CDNs | first one only | all of them at once, weighted by measured speed, circuit-breaker on failures |
| Writes | one sequential writer, shared-memory staging | positional writes straight to each file as chunks arrive, no staging copy |
| Tail latency | one slow chunk holds up the finish | last stragglers are raced on a second connection/CDN ("hedging") |
| Verification | none during download | SHA-1 of every finished file, pipelined; bad files are re-fetched |
| Resume | per-file resume file | per-chunk journal; existing correct files are skipped by hash |

## Results (simulated CDNs — read the caveats)

Legendary's real `DLManager` (16 workers) vs epicfast, same 343 MB / 279-chunk build in
real Epic chunk format, mock CDNs with per-stream and per-node caps. Two runs each,
all files verified byte-exact:

| Scenario | Legendary | epicfast | Speed-up |
|---|---|---|---|
| A. one CDN, 0.5 MB/s per stream, 15 MB/s pipe | 29.1 s | 18.2 s | **1.6×** |
| B. three uneven CDNs (Legendary uses only the first) | 27.1 s | 15.6 s | **1.7×** |
| C. first CDN flaky (8 % 503s), two healthy alternatives | 36.1 s | 17.7 s | **2.0×** |

**Caveats:** this table is a simulation on a 2-core container with mock CDNs (real-service numbers are
below). The gain on your connection depends on what actually limits it (per-stream throttling → big win;
a saturated line or slow disk → little). The ceiling is your line speed.

## Real-world results (live Epic, one Windows PC, ~600 Mbps line)

| Download | Epic launcher | Heroic | epicfast |
|---|---|---|---|
| Rocket League (43.7 GB) | ~1 MB/s (8.6 Mbps), ~10 h estimated | not run | not run yet |
| Fortnite base (3.4 GB) | | 28 MB/s | **50.1 MB/s avg**, 0 retries, 64 s |
| Fortnite core (52 GB, 719 files) | | 28 MB/s | **44.7 MB/s avg** (peak ~60), 0 retries, 17 min 48 s, game launches |

One machine, one line, one evening: treat these as a data point, not a benchmark. Your connection is the ceiling.

## Install (Windows)

```
python -m venv .venv
.venv\Scripts\activate
pip install .
```

Login — either run `legendary auth` once, or reuse Heroic's existing login:

```
epicfast list --config-dir "%APPDATA%\heroic\legendaryConfig\legendary"
```

## Use

Try the dry run first. It logs in and shows the plan and CDNs but downloads nothing:

```
epicfast install Sugar --path "D:\Games\rocketleague" --dry-run --config-dir "%APPDATA%\heroic\legendaryConfig\legendary"
epicfast install Sugar --path "D:\Games\rocketleague" --config-dir "%APPDATA%\heroic\legendaryConfig\legendary"
```

(`Sugar` is Rocket League's Epic app name.) Ctrl+C then re-run the same command to resume.
Re-running over an existing install verifies it and downloads only what's missing or damaged.

Games with optional content (Fortnite, some others) use install tags. epicfast refuses to guess:
run `--list-tags` to see each tag's size, then choose `--base-only`, `--tags a,b`, or `--all-tags`.

Useful flags: `--prefer fastly|akamai|cloudfront`, `--exclude <cdn>`, `--fixed N` (no adaptation),
`--max-concurrency N`, `--no-verify`, `--yes` (skip the "folder doesn't look like this game" prompt), `--register` (register the finished install with
Legendary/Heroic so it shows as installed).

## GUI

```
python -m epicfast gui
```

Opens epicfast as its own desktop window (Edge or Chrome in app mode, with its own profile, so no tabs or
address bar), styled after Heroic: sign-in page, library grid with grayscale covers for games you haven't
installed, an install dialog (components with exact sizes, folder browser, download / on-disk / free-space
readout), and a Downloads page with live Download and Disk speed, a trace split by CDN, and Downloading /
Queued / Completed lists. Downloads run one at a time. Pausing keeps progress (the same journal the CLI uses).
Closing the window quits the app and pauses anything running; start it again and resume.

Sign in: the first screen opens Epic's sign-in page; paste the code it shows. If Heroic is already signed in on
the same PC there is a "Use my Heroic login" button (signing out of epicfast never signs Heroic out).

```
python -m epicfast shortcut     # Desktop and Start-menu shortcut with the epicfast icon (Windows)
python -m epicfast gui --browser   # open in a normal browser tab instead
```

It listens on 127.0.0.1 only. Every request needs a per-run token (handed to the window in a SameSite=Strict
cookie), the Host header must be loopback, and state-changing calls must come from the page itself, so other
websites can't drive it.

## Play, game updates and updating epicfast itself

- **Play**: installed games get a Play button (starts the game with your Epic login, no launcher needed).
- **Game updates**: installed games with a newer build show an UPDATE badge; click it, or use "Update all". Only
  the changed data is downloaded, and the same optional parts (e.g. Fortnite's components) are kept.
- **Updating epicfast**: the installed app checks for a new release when it starts and shows "Update to x.y.z" in
  the sidebar; one click downloads the installer, verifies its SHA-256, installs over the old copy and reopens.
  To publish a release (on the Windows PC with the venv active):

```
python tools\release.py 0.2.0 --notes "what changed" --publish
```

  This bumps the version, builds the installer, writes `latest.json` and creates a GitHub release containing both.
  One-time setup: create a **public** GitHub repository for releases only, put its `owner/name` in `REPO` in
  `epicfast/version.py`, and sign in with the GitHub CLI (`gh auth login`). Copies that were not installed with the
  installer (zip or source) only get a link to the download page.

## Updates

Re-running `install` over an existing install of an older build is delta-aware: it finds the
installed manifest (the `.egstore` folder, or Legendary's record), keeps every part that is
byte-identical, fetches only the changed chunks, SHA-1-verifies every touched file (a mismatch
re-fetches that whole file) and then removes files the new build dropped. `--no-delta` turns that off,
`--keep-obsolete` keeps the dropped files. It also checks free disk space before starting.

## Compatibility check (run this first)

Epic games differ (manifest versions, encryption, install tags, chunk layouts), so "works on every
Epic game" should be measured, not assumed. `check` runs the whole pipeline against your library
using only a few MB per game: it fetches each manifest, builds and validates the plan, and with
`--probe` also downloads two real chunks from every CDN and decodes them.

```
epicfast check --probe --report epicfast-check.json --config-dir "%APPDATA%\heroic\legendaryConfig\legendary"
epicfast check --probe --all          # whole library instead of the first 25
epicfast check Sugar Fortnite --probe # specific games
```

The report holds game names, sizes and CDN results only (no login data).

## How it works

```
chunk queue -> [N async fetches, N adapts; each from the best CDN; tail hedged]
            -> [thread pool: inflate/decrypt + write every part at its file offset]
            -> [file complete -> SHA-1 verify -> done]
```

* `limiter.py` — hill-climbing concurrency controller (ramp, hold at the knee, probe, AIMD back-off).
* `sources.py` — per-CDN throughput EWMA, weighted selection, circuit breaker.
* `engine.py` — the pipeline, hedging, retries, resume.
* `store.py` — preallocated files, positional writes (seek+write fallback on Windows).
* `chunkfmt.py` — decoder for Epic's `.chunk` container (cross-checked against Legendary's writer).
* `plan.py` — manifest → download plan adapter.

## Tests and benchmark

```
pip install -e .[dev]
pytest                                   # 92 tests: engine, failures, resume, hedging, manifest round-trip, GUI server
python bench/bench.py --mb 400           # epicfast vs Legendary's real downloader on mock CDNs
```

## Limits

HTTP/1.1 only. Optional install tags (Fortnite and a few others) are chosen with `--components` /
`--list-tags` / `--base-only` / `--tags`, or in the GUI. DLC that is a separate Epic app (Fortnite's Ballistic,
LEGO content, ...) is not handled; add those from Heroic. epicfast downloads and verifies; it doesn't launch games.
Games managed by another store (EA App) are skipped.

Confirmed on a real account: login via Heroic's config, manifest fetch and plan building, `check --probe` across
25 games, live downloads (3.4 GB and 52 GB), install tags and components, `--register`. Not yet run on the live
service: delta updates over an existing install, and the GUI against the real Epic backend (covered by tests with
a fake Epic core and mock CDNs).

## License

GPL-3.0-or-later (it depends on Legendary, which is GPL-3.0-or-later). See `LICENSE`.
