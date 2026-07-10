# Operator Guide — Batch Video Preprocessor — 2026-07-10

**Compiled:** 2026-07-10 · **Last updated:** 2026-07-10

This is the short, task-shaped guide for **operators** — you've been handed a
batch CSV (or a folder of takes) and need to produce trimmed reference
proxies. The full feature reference lives in [README.md](README.md); you
shouldn't need it for day-to-day work.

---

## One-time setup (per machine)

1. Clone the repo and install the one dependency:
   ```powershell
   git clone https://github.com/neonvoid/batch_video_preprocessor.git
   cd batch_video_preprocessor
   pip install aiohttp
   ```
2. Check ffmpeg is on your PATH: `ffmpeg -version` must print a banner
   (any recent build works; 6.x is known-good). If not, install one and
   add it to PATH.
3. Staying current: `git pull` before a work session. The version number in
   the app's stats line tells you what you're running.

## Your workflow: "here's a CSV, trim it"

**1. Launch the trim station:**

```powershell
python proxy_trim_station.py --csv "X:\shoots\day01\batch_day01.csv" --group-pattern "^(.+?_T\d+)"
```

Open **http://127.0.0.1:8177/** in your browser.

**2. Sanity-check the stats line** (under the CSV path):
`0/124 proxied · 0 marked · 31 groups · v0.3.x` — if the group count looks
wrong for the shoot (it should equal the number of takes), stop and ask
whoever prepared the CSV.

**3. The marking loop** — once per take:

1. Click the take's **grp badge** (the number in the `grp` column) — this
   ticks all of its channel rows at once.
2. Click one row to load it. Scrub to the action.
3. Press **`I`** at the start of the beat. Press **`E`** for a fixed-length
   window (set the seconds box once), or scrub and press **`O`**. **`R`**
   snaps marks to whole seconds. **`P`** plays exactly your window.
4. Keep **TRIMMED** between 2 and 15 seconds.
5. Click **Apply to selected (4)**. The grp badge must stay green — a red
   `4⚠` means the channels don't match; click the badge and Apply again.
6. Clear the filter / pick the next take. Repeat.

**4. Before encoding: click Preflight** (with nothing ticked = checks
everything). It validates every row without encoding. Amber `would-encode`
= ready. Red = broken — hover the run column for the reason, fix, Preflight
again until nothing is red.

**5. Click Process ALL rows.** Each row shows a live percentage while it
encodes. When it finishes, the stats line should read `N/N proxied` and the
status line reports `ok / skipped / FAILED` counts.

**6. Done-check:** every row shows ✓ in the proxy column. The run record is
`<csv>_preprocess_report.json` next to the CSV — that file plus the CSV is
what you hand back.

## When something goes red

| Status | Meaning | What you do |
|---|---|---|
| `source-missing` | the plate file isn't where the CSV says | check the path/share is mounted; else report it |
| `trim-out-of-range` | your window is outside the clip | re-mark that take |
| `seedance-noncompliant` | window <2s or >15s, or fps/size out of contract | re-mark; keep TRIMMED 2–15s, fps 24 |
| `name-collision` | a file with that exact name exists but doesn't match | don't touch the file — report it |
| `encode-failed` | ffmpeg failed (hover for the tail of the error) | retry once (Process again re-runs only failures); persistent = report |
| `row-error` | malformed row (bad fps value, illegal job_id, …) | hover for the reason; fix the field |

Re-running Process is **always safe** — finished rows are skipped, only
missing/failed work re-runs.

## Handy extras

- **Re-trim one take:** re-mark → Apply → Process selected. You get a new
  file (old one stays; that's intentional — never hand-delete or rename
  proxies, there's a cleanup tool for that).
- **Change res/fps without touching your trims:** untick `WRITE: trims`
  first, then Apply.
- **Second action beat in one take:** tick the group → **Dup as new beat**
  → mark the new `_b2` rows.
- **Add a missing clip:** paste its full path (Explorer: Shift+right-click →
  "Copy as path") into the **+ Add** box.
- **Remove rows:** tick → **− Remove**. A CSV snapshot is taken
  automatically first.
- **Snapshot CSV** anytime = a restorable checkpoint of all your marks.
- Ctrl+C in the terminal stops the server; your work is already saved (the
  CSV is written on every Save/Apply — there is no "unsaved project").

## Rules (the short list)

1. **Never modify anything in the source footage folders.** The tool
   physically refuses to write there; don't work around it.
2. **Never rename, move, or delete proxy files by hand.** Filenames are
   load-bearing downstream.
3. **Don't edit the CSV in Excel while the station is running.** Close one
   or the other.
4. **One person per CSV at a time.**

## Reporting a problem

Include these three things and almost anything is diagnosable without a call:
1. The **version** from the stats line (e.g. `v0.3.0`),
2. the **`_preprocess_report.json`** next to your CSV,
3. a **Snapshot CSV** taken right after the problem.

File it as a GitHub issue on this repo (or your team's usual channel).
