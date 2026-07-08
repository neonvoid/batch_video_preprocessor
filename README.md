# Batch Video Preprocessor — 2026-07-07

**Compiled:** 2026-07-07 · **Last updated:** 2026-07-07

CSV-driven batch trim/retime/resize for shoot footage: turn folders of takes
into trimmed, retimed **reference proxies** for AI video generation (Seedance
batch submission, WAN/VACE plates), with a local web trim station for the
human marking step. ffmpeg does the pixels; the CSV is the single source of
truth. No API calls, no asset registration, zero spend risk — this lane ends
where the submission pipeline begins.

Extracted 2026-07-07 from the internal `zerogen_comfy_custom` repo (through
commit `dc91b44`); the design doc (`PROXY_PREPROCESS_TOOL_CONTEXT.md`) and the
batch-CSV contract (`BATCH_CSV_TEMPLATE.md` §3a) live there.
`smart_resize_ops.py` is vendored verbatim from `NV_Comfy_Utils` (pure-math
sizing planner; same Seedance/WAN doc-derived constants).

**Requirements:** Python 3.9+, `ffmpeg`/`ffprobe` on PATH (`ffmpeg -version`
to check), `pip install aiohttp` for the trim station. All commands below run
from the repo root.

---

## The three tools

| Tool | Job |
|---|---|
| `batch_csv_init.py` | Folder(s) of takes → starter batch CSV (regex-filterable) |
| `proxy_trim_station.py` | Local web UI: scrub takes, mark trim in/out, process |
| `batch_preprocess_proxies.py` | Headless engine: CSV → trimmed/re-encoded proxies |

## Startup commands

### 1. Init a CSV from a takes folder

```powershell
python batch_csv_init.py --csv "Z:\...\0706\batch.csv" --folder "Z:\...\shot1\Organized\1.1a" --pattern "^(.*good.*)_\d{2}-\d{2}-\d{2}\.mp4$"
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
python proxy_trim_station.py --csv "Z:\...\0706\batch.csv"
```

Open **http://127.0.0.1:8177/** (`--port` to change). Localhost only; serves
only files listed in the CSV.

| Key / control | Action |
|---|---|
| filter box (top of worklist) | show only rows whose job_id/filename contains the text; select-all then applies to **visible** rows only (hidden picks are kept) |
| click row | load take into player |
| `I` / `O` | mark in / out at playhead |
| `←` `→` (`Shift` = 1s) | step one frame |
| `Space` | play / pause |
| `P` | preview exactly the trimmed window |
| `R` | round IN/OUT to whole seconds |
| `E` | OUT = IN + x seconds (number field, clamps to clip end) |
| FPS / RES fields | the loaded row's `proxy_fps` / `proxy_res` (720p · WxH · seedance), editable |
| `S` | save the row's recipe (marks + fps + res) to the CSV |
| checkboxes + **Apply trims to selected** | paste the current recipe (IN/OUT + fps + res) onto all ticked rows |
| **Process selected** / **Process ALL rows** | encode via the engine, live status per row |

Same-take variation sets (e.g. the four channel recordings of one take): mark
one clip, tick the siblings (header checkbox = select all), Apply, Process.

### 3. Headless engine (no UI)

```powershell
python batch_preprocess_proxies.py --csv "Z:\...\0706\batch.csv" --proxy-dir "Z:\...\0706\proxies" [--rows id1,id2] [--dry-run] [--crf 19]
```

Exit code 0 = every processed row `ok`. A report file
(`<csv>_preprocess_report.txt`) lands next to the CSV. Always safe to re-run:
finished rows validate and skip; failed rows retry.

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
