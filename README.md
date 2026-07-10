# Batch Video Preprocessor — 2026-07-10

**Compiled:** 2026-07-07 · **Last updated:** 2026-07-08 · **Version:** 0.3.0

CSV-driven batch trim/retime/resize for shoot footage: turn folders of takes
into trimmed, retimed **reference proxies** for AI video generation (Seedance
batch submission, WAN/VACE plates), with a local web trim station for the
human marking step. ffmpeg does the pixels; the CSV is the single source of
truth. No API calls, no asset registration, zero spend risk — this lane ends
where the submission pipeline begins.

New to the tool? **Operators start with [OPERATOR_GUIDE.md](OPERATOR_GUIDE.md)**
— this README is the full reference. `smart_resize_ops.py` is a vendored
pure-math sizing planner; its constants derive from the published Seedance 2.0
and WAN model input specifications.

**Requirements:** Python 3.9+, `ffmpeg`/`ffprobe` on PATH (`ffmpeg -version`
to check; 6.x known-good), `pip install aiohttp` for the trim station. All
commands below run from the repo root.

---

## The four tools

| Tool | Job |
|---|---|
| `shot_match.py` | Recorder dump + take-log CSV → match proposal → copy-only organize |
| `batch_csv_init.py` | Folder(s) of takes → starter batch CSV (regex-filterable) |
| `proxy_trim_station.py` | Local web UI: scrub takes, mark trim in/out, process |
| `batch_preprocess_proxies.py` | Headless engine: CSV → trimmed/re-encoded proxies |

### 0. Match + organize raw recorder output (`shot_match.py`, v0.1.0 — 2026-07-10)

The lane BEFORE csv-init: a flat folder of timestamp-named recorder files plus the
production take-log export become organized per-shot folders, with zero guessing.

```powershell
python shot_match.py propose --source "X:\shoots\day01\RECORDS" --log take_log.csv --out "X:\shoots\day01\Organized" --frames --json-summary
# review match_proposal.csv (rows flagged AMBIGUOUS/UNMATCHED carry a reason +
# evidence + mid-frame grabs); fill the resolution column, then:
python shot_match.py apply --proposal "X:\shoots\day01\Organized\match_proposal.csv"
```

- Matching = order-preserving sequence alignment (log rows sorted by shooting
  order vs file events sorted by timestamp), cost = duration delta. It NEVER
  guesses: anything not clean is flagged for human/agent adjudication.
- Events are base-anchored (channel files attach to the nearest base file);
  two takes seconds apart never merge.
- `propose` is read-only and always writes the audit CSV; `apply` is copy-only,
  all-or-nothing (pre-checks, tmp+rename, rollback on failure, MD5 spot/all),
  and emits `rename_manifest.csv` + per-folder `_summary.csv` + `shot_summary.csv`
  + a README stub. `inspect-log` / `validate-proposal` help the review loop.
- Exit codes: 0 clean · 1 fatal · 2 proposal needs review · 3 apply refused.

## Startup commands

### 1. Init a CSV from a takes folder

```powershell
python batch_csv_init.py --csv "X:\shoots\day01\batch.csv" --folder "X:\shoots\day01\takes\1.1a" --pattern "^(.*good.*)_\d{2}-\d{2}-\d{2}\.mp4$"
```

- `--pattern` — case-insensitive regex on the **filename**; only matches become
  rows. A capture group becomes the `job_id` (above: strips the timecode).
  Omit to take every video file.
- `--folder` is repeatable; `--recursive` descends; `--job-prefix b_`
  disambiguates same-named takes across folders.
- `--exclude REGEX` — matched against the RELATIVE path (`subfolder/filename`,
  forward slashes): skip whole subtrees or channels, e.g. `"_extras/|MAIN-"`.
- `--mirror-dirs BASE` — fill each new row's `proxy_dir` with
  `BASE\<source subfolder>`, so the proxy tree reproduces the source
  organization (the engine honors `proxy_dir` per row).
- New rows are stamped `proxy_fps=24` / `proxy_res=720p` (override with
  `--proxy-fps` / `--proxy-res`; pass `""` to leave blank).
- Idempotent: re-running appends only files not already in the CSV.
  `--dry-run` previews without writing.

### 2. Trim station (mark trims in the browser)

```powershell
python proxy_trim_station.py --csv "X:\shoots\day01\batch.csv" --group-pattern "^(.+?_T\d+)"
```

Open **http://127.0.0.1:8177/** (`--port` to change). Localhost only; serves
only files listed in the CSV. `--group-pattern` (optional) derives a take-group
key from job_id (capture group 1) — it powers the `grp` column below.

**Worklist (left pane):**

| Control | Action |
|---|---|
| filter box | show only rows whose job_id/filename contains the text; select-all + Apply-to-visible then scope to visible rows (hidden picks kept) |
| `+ Add` | append a row by pasted file path (Explorer: Shift+right-click → "Copy as path"); validated, job_id from filename |
| `− Remove` | remove ticked rows (auto-snapshot first; proxies stay on disk for the orphan tool) |
| `grp` column | take-group badge: channel count, click = tick/untick the whole group, red ⚠ = recipes differ within the group |
| stats line | `N/total proxied · N marked · N groups · vX.Y.Z` — live processing flag while encoding |

**Marking + recipe:**

| Key / control | Action |
|---|---|
| click row | load take into player |
| `I` / `O` | mark in / out at playhead |
| `←` `→` (`Shift` = 1s) | step one frame |
| `Space` | play / pause · `P` preview exactly the trimmed window |
| `R` | round IN/OUT to whole seconds |
| `E` | OUT = IN + x seconds (number field, clamps to clip end) |
| FPS / RES | the loaded row's recipe; RES is a format dropdown (seedance 720p ★ / 1080p / fit · wan 480p/720p · custom 720p/WxH) |
| WRITE boxes | arm which fields Save/Apply write (untick `trims` to change res/fps without touching saved windows) |
| `S` | save the armed recipe fields to the loaded row |

**Batch actions:**

| Button | Action |
|---|---|
| **Apply to selected (N)** | paste the armed recipe onto ticked rows |
| **Apply to visible (N)** | same, onto filter-scoped rows — selection untouched (trim a sub-group while keeping the processing set ticked) |
| **Dup as new beat** | copy ticked rows as `_b2` rows with cleared marks — second action beat in the same take |
| **Preflight** | engine dry-run on selected-or-all: validates sources/windows/recipes/collisions/compliance, encodes nothing; results paint into the run column |
| **Process selected / ALL** | encode via the engine; run column shows a live % per encoding row |
| **Snapshot CSV** | timestamped checkpoint into `<csv>_snapshots\` |

Same-take channel sets: mark one clip, click the group badge (or tick
siblings), Apply, Process. Recommended run discipline for a big batch:
confirm version + group count in the stats line → Preflight ALL → fix red
rows → Process ALL → the JSON report is the run record.

### 3. Headless engine (no UI)

```powershell
python batch_preprocess_proxies.py --csv "X:\shoots\day01\batch.csv" --proxy-dir "X:\shoots\day01\proxies" [--rows id1,id2] [--dry-run] [--crf 19]
```

Exit code 0 = every processed row `ok`. Reports land next to the CSV:
`<csv>_preprocess_report.txt` (human) + `.json` (machine: tool version,
totals, per-row status/detail). Always safe to re-run: finished rows validate
and skip; failed rows retry.

**Orphan lifecycle** — re-trims never overwrite, so superseded proxies
accumulate by design:

```powershell
python batch_preprocess_proxies.py --csv "X:\shoots\day01\batch.csv" --orphans              # list, with sizes
python batch_preprocess_proxies.py --csv "X:\shoots\day01\batch.csv" --orphans --quarantine # move to _orphans\
```

The CSV is the authority; only files prefixed by a known job_id are ever
considered, and nothing is ever deleted.

## Resizing / fps / Seedance compliance

`proxy_res` per row — in the station this is the **RES dropdown** ("resize to
format"); in the CSV it's the token:

| Value | Behavior |
|---|---|
| `seedance720p` ★ | **recommended ref default** — fit the source AR into the ~720p pixel-area class (downscales 1080p sources toward it, upscales only to the API floor) |
| `seedance1080p` | same, ~1080p class |
| `seedance` | fit-in-window only: keeps source size unless it's outside the legal area window |
| `wan480p` / `wan720p` | WAN targets — WanVideoWrapper-parity dims (/16 latent snap) at that class |
| `720p` / `720` | manual: scale to that height, aspect kept (custom… in the dropdown) |
| `1280x720` | manual exact dims (even-snapped; an aspect change is noted, not blocked) |
| *(blank)* | no resize |

All format targets keep aspect ratio and never resample a source that already
matches. **Resize ≠ shrink**: sources below a hard API floor (video area
409,600 px²; image short side 300 px) are upscaled to comply, and that's noted
in the report.

In `seedance*` modes the row **hard-fails** (`seedance-noncompliant`) on: fps
outside 24–60 (`proxy_fps=24` is the standard), trimmed clip outside 2–15 s,
image aspect outside 0.4–2.5, or the 200 MB video / 30 MB image size caps. In
manual/height modes the same checks appear as `warn:` notes in the report;
`wan*` targets skip them (different lane). (Remember the separate batch-level
rule: all ref videos on one request total ≤ 15 s.)

Image plates are processed only with a seedance/wan format target (output
`{job_id}_img_{W}x{H}.png`); otherwise they're skipped as before. Format
targets use the vendored `smart_resize_ops.py` (override path via
`ZEROGEN_SMART_RESIZE_OPS`).

## Output folders

Precedence, most specific wins:
1. **`proxy_dir` CSV column** — per-row export folder (handoff column, ignored
   by the submit node).
2. **Trim station OUTPUT FOLDER field / engine `--proxy-dir`** — the run-level
   destination.
3. Default: `proxies\` next to the CSV.

All destinations get the same guards: never `Organized\`, never
`StudioRecords`, created on demand, `.part`→rename writes.

## Contract highlights (what keeps this safe)

- Proxy filename bakes the trim window in — a re-trim is a **new file**, so
  downstream fingerprint caches can never hit a stale asset. Existing targets
  with different content are a hard `name-collision` error, never overwritten.
- Sources are read-only; nothing is ever written into `Organized\` and nothing
  under `StudioRecords` is ever touched. Proxies are written `.part` →
  validated → renamed.
- The CSV comes back with **one added column** (`proxy_file`); every other
  column, row, and ordering is preserved verbatim. Writes are atomic + `.bak`.
- Row statuses: `ok` / `skipped` / `source-missing` / `trim-out-of-range` /
  `duration-mismatch` / `name-collision` / `row-error` / `encode-failed`.

## Session persistence (trim station)

- The CSV **is** the live save file — every Save/Apply/Process persists
  immediately; relaunch with the same `--csv` to resume exactly where you were.
- **Snapshot CSV** button: timestamped checkpoint into `<csv>_snapshots\` —
  a frozen record of the trim/recipe state; reload one via `--csv <snapshot>`.
- The OUTPUT FOLDER field is sticky per CSV (browser localStorage); an amber
  warning appears when rows carry their own `proxy_dir` override.
- Aggregate tally (`N/total proxied · N marked`) lives above the worklist.

## Tests

```powershell
python tests\test_batch_preprocess_proxies.py   # engine, 84 checks
python tests\test_batch_csv_init.py             # csv-init, 41 checks
```

Both offline, synthetic clips only — they cannot touch shoot data or spend.
