"""shot_match.py — Lane-0 shot-match/organize CLI (take log -> proposal -> copy-only organize).

Compiled: 2026-07-10 · Last updated: 2026-07-10
Sibling of batch_csv_init.py / batch_preprocess_proxies.py (same house rules:
stdlib-only, copy-only sources, atomic writes + .bak, dry-run-safe by default,
all-or-nothing apply, tiny-assert tests).

Matches flat studio-recorder output against a production take-log CSV export and
organizes COPIES into Organized*/{shot_id}/ folders with canonical names
`{shot_id}_{take}_{quality}_{channel}_{HH-MM-SS}.mp4` plus rename_manifest.csv,
per-folder _summary.csv, shot_summary.csv and a README stub.

Design (multi-AI reviewed 2026-07-10, R0 consensus):
  * Matching = order-preserving DP alignment (Needleman-Wunsch) between log takes
    sorted by `Shot count` (the day's shooting order) and file EVENTS sorted by
    timestamp. Ops: MATCH / SKIP_LOG (logged, never recorded) / EXTRA_EVENT
    (recorded, never logged). Duration delta is the match cost (<=2s ~ free);
    timestamps NEVER drive matching — they only order events and group channels.
  * Events are BASE-ANCHORED: every base file (no CHn_ prefix) is its own event;
    channel files attach to the nearest base within --event-window-s; a duplicate
    channel on one base or an orphan channel becomes a flagged event. Two bases
    2 s apart are two events, never merged.
  * Confidence comes from margin + neighborhood, not absolute cost. Anything not
    clean is AMBIGUOUS with a `reason` — the tool NEVER guesses; frame extraction
    (--frames) is the adjudication aid.
  * Two strict subcommands: `propose` (read-only, always writes the proposal CSV
    audit artifact) and `apply` (refuses unless every row is resolved). There is
    deliberately no propose --apply shortcut.

Usage:
    python shot_match.py inspect-log --log take_log.csv [--col-* ...]
    python shot_match.py propose --source <RECORDS> --log take_log.csv --out <Organized_dst>
        [--matrix shot_matrix.csv] [--exclude-manifest prev/rename_manifest.csv]
        [--mapping columns.json] [--col-shot ...] [--frames] [--event-window-s 3]
        [--max-duration-delta 2.5] [--json-summary]
    python shot_match.py validate-proposal --proposal match_proposal.csv
    python shot_match.py apply --proposal match_proposal.csv [--md5 spot|all|off]

Exit codes: 0 = clean · 1 = fatal/validation error · 2 = proposal needs review
            3 = apply refused (unresolved rows)

Resolution column values (agent/human fills in match_proposal.csv), validated
PER DECISION TYPE (e.g. skip-log is only legal on a SKIP_LOG row):
    confirm                    accept the proposed match as-is (MATCH rows)
    reassign:<shot_id>:<take>  override the match (quality becomes 'unconfirmed')
    extras:<desc>              not a logged take; file under _extras (desc prefixed
                               'unlogged' routes to _unlogged instead)
    skip-log                   acknowledge a SKIP_LOG row (logged take, no recording)

Note: generated CSVs are audit artifacts; free-text fields (log notes, reasons)
are written verbatim. Open them with spreadsheet formula execution disabled.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import random
import re
import shutil
import subprocess
import sys

__version__ = "0.1.0"

FFPROBE = os.environ.get("SHOT_MATCH_FFPROBE", "ffprobe")
FFMPEG = os.environ.get("SHOT_MATCH_FFMPEG", "ffmpeg")

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".mxf", ".m4v"}
TIME_RX = re.compile(r"(\d{2}-\d{2}-\d{2})\.[A-Za-z0-9]+$")
CHAN_RX = re.compile(r"^(CH\d+)_", re.IGNORECASE)

DEFAULT_CHANNEL_LABELS = {
    "MAIN": "MAIN-sceneext", "CH1": "CH1-sceneext",
    "CH2": "CH2-rawcam", "CH3": "CH3-unreal",
}

# match cost model (R0 consensus)
DUR_FREE_S = 2.0          # recorder pre/post-roll slack — delta below this is free
UNKNOWN_DUR_COST = 3.0    # log said xx / 0:00:00 / blank
GAP_COST = 10.0           # SKIP_LOG / EXTRA_EVENT flat penalty
NEAR_TIE_MARGIN = 2.0     # an alternate take this close in cost = neighbor-swap risk

HEADER_ALIASES = {
    "shot_id":   {"shot", "shotid", "shot id", "scene", "sceneshot", "scene shot", "id"},
    "take":      {"take", "tk", "take number", "take no", "takeno", "take #"},
    "shot_count": {"shot count", "shotcount", "count", "order", "shooting order", "no", "#"},
    "duration":  {"duration", "dur", "time", "length", "len"},
    "select":    {"circle", "circled", "select", "selected", "good", "keep", "circle take"},
    "note":      {"note", "notes", "comment", "comments", "remark", "remarks"},
}

PROPOSAL_COLUMNS = [
    "proposal_version", "tool_version", "row", "decision", "confidence", "reason",
    "resolution", "event_id", "base_time", "file_duration_s", "channels", "main_file",
    "source_files", "log_index", "shot_count", "matched_shot_id", "take", "quality",
    "log_duration_s", "duration_delta_s", "log_note", "alternates", "output_folder",
    "output_names", "review_frames",
]

SUMMARY_COLUMNS = [  # schema parity with the validated PS1 outputs — do not reorder
    "file_name", "folder", "absolute_path", "shot_id", "variant_description",
    "camera_setup", "take", "quality", "is_circle_select", "channel",
    "channel_meaning", "duration_s", "size_MB", "log_note", "original_name",
    "original_path",
]

MANIFEST_COLUMNS = [
    "original", "new_name", "folder", "shot_id", "take", "quality", "channel",
    "channel_meaning", "log_note", "size_MB",
]


# --------------------------------------------------------------------------- #
# small utilities (house style)
# --------------------------------------------------------------------------- #

def die(msg: str, code: int = 1) -> "NoReturn":  # noqa: F821
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def atomic_write_csv(path: str, header: list[str], rows: list[list]) -> None:
    """tmp + rename; .bak of any existing file first."""
    path = os.path.abspath(path)
    if os.path.isfile(path):
        shutil.copy2(path, path + ".bak")
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write_text(path: str, text: str) -> None:
    path = os.path.abspath(path)
    if os.path.isfile(path):
        shutil.copy2(path, path + ".bak")
    tmp = path + ".tmp"
    with io.open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def norm_header(h: str) -> str:
    return re.sub(r"[^a-z0-9# ]+", " ", (h or "").strip().lower()).strip()


def _is_within(child: str, parent: str) -> bool:
    """True if child == parent or child is nested under parent. Windows-safe:
    realpath + normcase + commonpath (drive roots included); cross-drive
    comparisons raise ValueError in commonpath = simply 'not within'."""
    c = os.path.normcase(os.path.realpath(child))
    p = os.path.normcase(os.path.realpath(parent))
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


SAFE_COMPONENT_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\- ]*$")


def safe_component(value: str, what: str, row: str) -> str:
    """Path-component allowlist for anything that becomes a folder/filename part
    (shot_id, take, extras desc). Rejects separators, '..', drive prefixes."""
    v = (value or "").strip()
    if not SAFE_COMPONENT_RX.match(v) or ".." in v:
        die(f"row {row}: unsafe path component for {what}: {value!r} "
            "(letters/digits/._- only, no separators)")
    return v


def time_to_sec(hms: str) -> int:
    h, m, s = (int(p) for p in hms.split("-"))
    return h * 3600 + m * 60 + s


DUR_RX = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(\d+(?:\.\d+)?)s?$")


def parse_log_duration(raw: str) -> float | None:
    """'0:00:17' / '1:17' (M:SS) / '17' / '17s' / '1m17s' -> seconds;
    xx/blank/0 -> None. Colon forms are parsed positionally from the RIGHT
    (S, M, H) — '1:17' is 77 s, never 1 h 17 s (R1 fix)."""
    v = (raw or "").strip().lower().replace(" ", "")
    if not v or v in {"x", "xx", "xxx", "-", "?"}:
        return None
    if ":" in v:
        try:
            parts = [float(p) for p in v.split(":")]
        except ValueError:
            return None
        if len(parts) > 3:
            return None
        total = sum(p * (60 ** i) for i, p in enumerate(reversed(parts)))
        return total if total > 0 else None
    m = DUR_RX.match(v)
    if not m:
        return None
    h, mi, s = m.groups()
    total = (int(h or 0)) * 3600 + (int(mi or 0)) * 60 + float(s)
    return total if total > 0 else None


TRUTHY_SELECT = {"x", "true", "yes", "y", "1", "good", "circled", "✓", "✔", "o"}


def parse_quality(select_raw: str, note_raw: str) -> str:
    """Select rule (user decision 2026-07-09): good iff circle ticked OR note says
    'good take'. 'safety take' / 'ok take' do NOT promote."""
    if (select_raw or "").strip().lower() in TRUTHY_SELECT:
        return "good"
    if "good take" in (note_raw or "").lower():
        return "good"
    return "ng"


def probe_duration(path: str) -> float:
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True)
    except FileNotFoundError:
        die(f"{FFPROBE!r} not found on PATH — install ffmpeg or set SHOT_MATCH_FFPROBE.")
    if out.returncode != 0 or not out.stdout.strip():
        die(f"ffprobe failed on {path}: {out.stderr.strip()[:200]}")
    return float(out.stdout.strip())


def md5_of(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --------------------------------------------------------------------------- #
# take-log ingestion
# --------------------------------------------------------------------------- #

def resolve_columns(header: list[str], overrides: dict, mapping: dict) -> dict:
    """explicit --col-* > mapping file > normalized-header inference. Fail fast
    (listing what WAS found) if shot_id/take can't be resolved."""
    resolved, provenance = {}, {}
    # duplicate/ambiguous headers: same normalized name twice -> demand overrides
    seen_norm: dict[str, str] = {}
    for h in header:
        n = norm_header(h)
        if n and n in seen_norm and h != seen_norm[n]:
            die(f"ambiguous take-log headers ({seen_norm[n]!r} vs {h!r} both "
                f"normalize to {n!r}) — use --col-* overrides or a mapping file.")
        seen_norm.setdefault(n, h)
    normed = {norm_header(h): h for h in header}
    for field, aliases in HEADER_ALIASES.items():
        if overrides.get(field):
            if overrides[field] not in header:
                die(f"--col-{field.replace('_', '-')} {overrides[field]!r} not in CSV header {header}")
            resolved[field], provenance[field] = overrides[field], "override"
            continue
        if mapping.get(field):
            if mapping[field] not in header:
                die(f"mapping file column {mapping[field]!r} (for {field}) not in CSV header {header}")
            resolved[field], provenance[field] = mapping[field], "mapping"
            continue
        for n, orig in normed.items():
            if n in aliases:
                resolved[field], provenance[field] = orig, "heuristic"
                break
    missing = [f for f in ("shot_id", "take") if f not in resolved]
    if missing:
        die("could not resolve take-log column(s) "
            f"{missing} — headers found: {header}. Use --col-* overrides or a "
            "--mapping file (run `inspect-log` to see what was inferred).")
    return {"columns": resolved, "provenance": provenance}


def load_take_log(log_path: str, overrides: dict, mapping_path: str | None) -> dict:
    """Returns {takes: [...], report: {...}}. Takes are sorted by shot_count
    (= the day's shooting order — the load-bearing fact) and carry:
    shot_id, take, quality, note, duration_s (None = untimed), log_index."""
    mapping = {}
    if mapping_path:
        with io.open(mapping_path, encoding="utf-8") as f:
            mapping = (json.load(f) or {}).get("columns", {})
    with io.open(log_path, encoding="utf-8-sig", newline="") as f:
        raw = [r for r in csv.reader(f)]
    # strip junk rows before the real header (merged-header exports etc.):
    # the header is the first row where >=2 known fields resolve — by built-in
    # alias OR by an explicit --col-*/mapping name (R1: fully nonstandard
    # headers must still be findable when the user mapped them).
    explicit = {norm_header(v) for v in list(overrides.values()) + list(mapping.values()) if v}

    def header_score(row: list[str]) -> int:
        cells = {norm_header(c) for c in row}
        score = sum(1 for aliases in HEADER_ALIASES.values() if cells & aliases)
        return score + len(cells & explicit)

    hdr_i = next((i for i, row in enumerate(raw) if header_score(row) >= 2), None)
    if hdr_i is None:
        die(f"no recognizable header row (need >=2 known columns) in {log_path}")
    header = [c.strip() for c in raw[hdr_i]]
    res = resolve_columns(header, overrides, mapping)
    cols = res["columns"]
    idx = {f: header.index(c) for f, c in cols.items()}

    def cell(row, field):
        i = idx.get(field)
        return row[i].strip() if i is not None and i < len(row) else ""

    takes, skipped = [], 0
    for row in raw[hdr_i + 1:]:
        if not any(c.strip() for c in row):
            continue
        sid, take = cell(row, "shot_id"), cell(row, "take")
        if not sid or not take:
            skipped += 1
            continue
        take_n = take.upper() if take.upper().startswith("T") else f"T{take}"
        count_raw = cell(row, "shot_count")
        try:
            count = float(count_raw)
        except ValueError:
            count = None
        takes.append({
            "shot_id": sid, "take": take_n, "shot_count": count,
            "duration_s": parse_log_duration(cell(row, "duration")),
            "quality": parse_quality(cell(row, "select"), cell(row, "note")),
            "note": cell(row, "note"),
        })
    if not takes:
        die(f"no usable take rows in {log_path}")
    n_counts = sum(1 for t in takes if t["shot_count"] is not None)
    if 0 < n_counts < len(takes):
        die(f"{len(takes) - n_counts} take row(s) missing a Shot-count value — the "
            "log order is shot-grouped, NOT chronological; fix the export "
            "(Shot count = shooting order) before matching.")
    if n_counts:
        takes.sort(key=lambda t: t["shot_count"])
    # else: keep sheet order, but report it (caller warns)

    # repeated take counters within a shot: renumber chronologically, keep evidence
    glitches = []
    seen: dict[tuple, int] = {}
    used: dict[str, set] = {}
    for t in takes:
        used.setdefault(t["shot_id"], set())
    for t in takes:
        key = (t["shot_id"], t["take"])
        if key in seen:
            n = 1
            while f"T{n}" in used[t["shot_id"]]:
                n += 1
            glitches.append(f"{t['shot_id']}: log repeated {t['take']}, renumbered to T{n}")
            t["note"] = (t["note"] + " | " if t["note"] else "") + \
                f"take-counter glitch: log said {t['take']}"
            t["take"] = f"T{n}"
        seen[key] = 1
        used[t["shot_id"]].add(t["take"])
    for i, t in enumerate(takes):
        t["log_index"] = i

    report = {
        "log": os.path.abspath(log_path), "rows_used": len(takes),
        "rows_skipped_incomplete": skipped,
        "sorted_by_shot_count": bool(n_counts),
        "unknown_durations": sum(1 for t in takes if t["duration_s"] is None),
        "selects": sum(1 for t in takes if t["quality"] == "good"),
        "take_counter_glitches": glitches,
        "columns": cols, "column_provenance": res["provenance"],
    }
    return {"takes": takes, "report": report}


def load_matrix(matrix_path: str | None) -> dict:
    """Optional shot_matrix.csv: first col = shot id / variant letter / setup
    prefix, second col = description. Used for summary enrichment only."""
    if not matrix_path:
        return {}
    out = {}
    with io.open(matrix_path, encoding="utf-8-sig", newline="") as f:
        for row in csv.reader(f):
            if len(row) >= 2 and row[0].strip():
                out[row[0].strip().lower()] = row[1].strip()
    return out


# --------------------------------------------------------------------------- #
# recorder-file scan + base-anchored event grouping
# --------------------------------------------------------------------------- #

def scan_source(source: str, exclude_names: set) -> list[dict]:
    files = []
    for name in sorted(os.listdir(source)):
        p = os.path.join(source, name)
        if not os.path.isfile(p) or os.path.splitext(name)[1].lower() not in VIDEO_EXTS:
            continue
        if name in exclude_names:
            continue
        m = TIME_RX.search(name)
        if not m:
            print(f"  warn: no HH-MM-SS timestamp in name, skipping: {name}")
            continue
        cm = CHAN_RX.match(name)
        files.append({
            "name": name, "path": p, "time": m.group(1),
            "sec": time_to_sec(m.group(1)),
            "channel": cm.group(1).upper() if cm else "MAIN",
            "size_mb": round(os.path.getsize(p) / 1048576, 1),
        })
    return files


def group_events(files: list[dict], window_s: float) -> list[dict]:
    """Base-anchored grouping (R0 consensus): every MAIN file is its own event;
    channel files attach to the NEAREST base within the window; duplicate channel
    on one base or an orphan channel => flagged. Never blind-cluster."""
    bases = sorted([f for f in files if f["channel"] == "MAIN"], key=lambda f: f["sec"])
    chans = [f for f in files if f["channel"] != "MAIN"]
    events = [{"base": b, "channels": {}, "flags": []} for b in bases]
    orphans = []
    for c in chans:
        best, best_d = None, None
        for ev in events:
            d = abs(ev["base"]["sec"] - c["sec"])
            if best_d is None or d < best_d:
                best, best_d = ev, d
        if best is not None and best_d <= window_s:
            if c["channel"] in best["channels"]:
                # R1: duplicates stay IN the event (evidence + copied on apply,
                # names stay unique via timestamps); flag forces adjudication.
                best["flags"].append(f"duplicate {c['channel']} candidates "
                                     f"({best['channels'][c['channel']]['name']} + {c['name']})")
                best.setdefault("dupes", []).append(c)
            else:
                best["channels"][c["channel"]] = c
        else:
            orphans.append(c)
    # orphan channels (or channel-only subsets): cluster among themselves,
    # anchored to the cluster's FIRST file (no transitive hour-long chains — R1)
    orphans.sort(key=lambda f: f["sec"])
    cluster = []
    for c in orphans + [None]:
        if c is not None and cluster and abs(c["sec"] - cluster[0]["sec"]) <= window_s:
            cluster.append(c)
            continue
        if cluster:
            ev = {"base": cluster[0], "channels": {}, "flags": ["missing_main"]}
            for extra in cluster[1:]:
                if extra["channel"] in ev["channels"]:
                    ev["flags"].append(f"duplicate {extra['channel']} candidates")
                    ev.setdefault("dupes", []).append(extra)
                else:
                    ev["channels"][extra["channel"]] = extra
            events.append(ev)
        cluster = [c] if c is not None else []
    events.sort(key=lambda ev: ev["base"]["sec"])
    for i, ev in enumerate(events):
        ev["event_id"] = f"E{i+1:03d}"
        ev["files"] = ([ev["base"]]
                       + sorted(ev["channels"].values(), key=lambda f: f["channel"])
                       + sorted(ev.get("dupes", []), key=lambda f: (f["channel"], f["sec"])))
    return events


# --------------------------------------------------------------------------- #
# DP alignment (order-preserving; MATCH / SKIP_LOG / EXTRA_EVENT)
# --------------------------------------------------------------------------- #

def match_cost(take: dict, ev_dur: float) -> float:
    if take["duration_s"] is None:
        return UNKNOWN_DUR_COST
    d = abs(take["duration_s"] - ev_dur)
    return 0.0 if d <= DUR_FREE_S else d - DUR_FREE_S


def align(takes: list[dict], events: list[dict]) -> list[dict]:
    """Needleman-Wunsch. Returns ops: {op: MATCH|SKIP_LOG|EXTRA_EVENT,
    take_i, event_j}. Full O(n*m) — trivial at shoot scale."""
    n, m = len(takes), len(events)
    INF = float("inf")
    dp = [[INF] * (m + 1) for _ in range(n + 1)]
    back = [[None] * (m + 1) for _ in range(n + 1)]
    dp[0][0] = 0.0
    for i in range(n + 1):
        for j in range(m + 1):
            cur = dp[i][j]
            if cur == INF:
                continue
            if i < n and j < m:
                c = cur + match_cost(takes[i], events[j]["duration_s"])
                if c < dp[i + 1][j + 1]:
                    dp[i + 1][j + 1] = c
                    back[i + 1][j + 1] = "M"
            if i < n and cur + GAP_COST < dp[i + 1][j]:
                dp[i + 1][j] = cur + GAP_COST
                back[i + 1][j] = "S"      # SKIP_LOG
            if j < m and cur + GAP_COST < dp[i][j + 1]:
                dp[i][j + 1] = cur + GAP_COST
                back[i][j + 1] = "E"      # EXTRA_EVENT
    ops = []
    i, j = n, m
    while i or j:
        b = back[i][j]
        if b == "M":
            i, j = i - 1, j - 1
            ops.append({"op": "MATCH", "take_i": i, "event_j": j})
        elif b == "S":
            i -= 1
            ops.append({"op": "SKIP_LOG", "take_i": i, "event_j": None})
        else:
            j -= 1
            ops.append({"op": "EXTRA_EVENT", "take_i": None, "event_j": j})
    ops.reverse()
    return ops


def judge_confidence(ops: list[dict], takes: list[dict], events: list[dict],
                     max_delta: float) -> None:
    """Annotate MATCH ops with confidence + reason + alternates (margin +
    neighborhood, per R0). Mutates ops in place."""
    # each take's cost in ITS OWN current assignment (SKIP_LOG = the gap price):
    # an alternate only truly competes for this event if switching would not
    # cost it a good match of its own.
    assigned_cost = {i: GAP_COST for i in range(len(takes))}
    for op in ops:
        if op["op"] == "MATCH":
            assigned_cost[op["take_i"]] = match_cost(
                takes[op["take_i"]], events[op["event_j"]]["duration_s"])
    for k, op in enumerate(ops):
        if op["op"] != "MATCH":
            continue
        take, ev = takes[op["take_i"]], events[op["event_j"]]
        reasons, alternates = [], []
        delta = (abs(take["duration_s"] - ev["duration_s"])
                 if take["duration_s"] is not None else None)
        own_cost = match_cost(take, ev["duration_s"])
        # neighbor-swap risk: another take within +/-2 log positions that (a)
        # fits THIS event within the near-tie margin AND (b) is not firmly
        # anchored to a better match of its own
        for alt_i in range(max(0, op["take_i"] - 2), min(len(takes), op["take_i"] + 3)):
            if alt_i == op["take_i"]:
                continue
            alt_cost = match_cost(takes[alt_i], ev["duration_s"])
            if alt_cost <= own_cost + NEAR_TIE_MARGIN and \
               alt_cost < assigned_cost[alt_i] + NEAR_TIE_MARGIN:
                alternates.append(f"{takes[alt_i]['shot_id']}/{takes[alt_i]['take']}"
                                  f":cost={alt_cost:.1f}")
        if alternates:
            reasons.append(f"near-tie alternates within margin ({len(alternates)})")
        if delta is not None and delta > max_delta:
            reasons.append(f"duration delta {delta:.1f}s > {max_delta}s limit")
        adjacent_indel = (
            (k > 0 and ops[k - 1]["op"] != "MATCH")
            or (k + 1 < len(ops) and ops[k + 1]["op"] != "MATCH"))
        if take["duration_s"] is None:
            reasons.append("untimed take in log (xx/blank)")
            if not adjacent_indel and not alternates:
                # clean neighborhood: order alone is trustworthy only if both
                # neighbors matched (sequence boundaries count as clean — R1)
                prev_ok = k == 0 or ops[k - 1]["op"] == "MATCH"
                next_ok = k + 1 >= len(ops) or ops[k + 1]["op"] == "MATCH"
                if prev_ok and next_ok:
                    reasons = [r for r in reasons if not r.startswith("untimed")]
        elif adjacent_indel and own_cost > 0:
            reasons.append("adjacent to unmatched row/event")
        if ev["flags"]:
            reasons.append("; ".join(ev["flags"]))
        op["confidence"] = "AMBIGUOUS" if reasons else "HIGH"
        op["reason"] = "; ".join(reasons)
        op["alternates"] = ";".join(alternates)
        op["duration_delta_s"] = "" if delta is None else f"{delta:.1f}"


# --------------------------------------------------------------------------- #
# propose
# --------------------------------------------------------------------------- #

def canonical_names(take: dict, ev: dict, channel_labels: dict) -> tuple[str, list[str]]:
    folder = take["shot_id"]
    names, seen = [], {}
    for f in ev["files"]:
        label = channel_labels.get(f["channel"], f["channel"])
        stem = f"{take['shot_id']}_{take['take']}_{take['quality']}_{label}_{f['time']}"
        # same-channel duplicates at the same second: deterministic suffix so
        # the audited names never collide at apply (R2)
        n = seen.get(stem, 0)
        seen[stem] = n + 1
        if n:
            stem += f"_dup{n + 1}"
        names.append(stem + os.path.splitext(f["name"])[1].lower())
    return folder, names


def cmd_propose(args) -> int:
    source = os.path.abspath(args.source)
    out_dir = os.path.abspath(args.out)
    if not os.path.isdir(source):
        die(f"--source not a folder: {source}")
    if _is_within(out_dir, source):
        die("--out must not be inside --source (sources are read-only)")
    overrides = {f: getattr(args, f"col_{f}") for f in HEADER_ALIASES}
    log = load_take_log(args.log, overrides, args.mapping)
    takes = log["takes"]
    if not log["report"]["sorted_by_shot_count"]:
        print("  warn: no Shot-count column resolved — using sheet row order as "
              "chronology. Only safe if the export is already chronological.")

    exclude = set()
    if args.exclude_manifest:
        with io.open(args.exclude_manifest, encoding="utf-8-sig", newline="") as f:
            exclude = {r.get("original", "").strip() for r in csv.DictReader(f)}

    files = scan_source(source, exclude)
    if not files:
        die("no matchable video files in --source (after exclusions)")
    events = group_events(files, args.event_window_s)
    for ev in events:
        ev["duration_s"] = round(probe_duration(ev["base"]["path"]), 1)

    ops = align(takes, events)
    judge_confidence(ops, takes, events, args.max_duration_delta)

    channel_labels = dict(DEFAULT_CHANNEL_LABELS)
    for pair in (args.channel_map or "").split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            channel_labels[k.strip().upper()] = v.strip()

    review_dir = args.review_dir or os.path.join(out_dir, "_review")
    rows, n_action = [], 0
    for r, op in enumerate(ops, start=1):
        base = dict.fromkeys(PROPOSAL_COLUMNS, "")
        base.update({"proposal_version": "1", "tool_version": __version__,
                     "row": r, "decision": op["op"], "resolution": ""})
        if op["op"] == "MATCH":
            take, ev = takes[op["take_i"]], events[op["event_j"]]
            folder, names = canonical_names(take, ev, channel_labels)
            base.update({
                "confidence": op["confidence"], "reason": op["reason"],
                "event_id": ev["event_id"], "base_time": ev["base"]["time"],
                "file_duration_s": ev["duration_s"],
                "channels": "|".join(f["channel"] for f in ev["files"]),
                "main_file": ev["base"]["path"],
                "source_files": "|".join(f["path"] for f in ev["files"]),
                "log_index": take["log_index"],
                "shot_count": "" if take["shot_count"] is None else take["shot_count"],
                "matched_shot_id": take["shot_id"], "take": take["take"],
                "quality": take["quality"],
                "log_duration_s": "" if take["duration_s"] is None else take["duration_s"],
                "duration_delta_s": op["duration_delta_s"], "log_note": take["note"],
                "alternates": op["alternates"], "output_folder": folder,
                "output_names": "|".join(names),
            })
            if op["confidence"] != "HIGH":
                n_action += 1
        elif op["op"] == "EXTRA_EVENT":
            ev = events[op["event_j"]]
            base.update({
                "confidence": "UNMATCHED",
                "reason": "recorded event with no matching log row"
                          + ("; " + "; ".join(ev["flags"]) if ev["flags"] else ""),
                "event_id": ev["event_id"], "base_time": ev["base"]["time"],
                "file_duration_s": ev["duration_s"],
                "channels": "|".join(f["channel"] for f in ev["files"]),
                "main_file": ev["base"]["path"],
                "source_files": "|".join(f["path"] for f in ev["files"]),
            })
            n_action += 1
        else:  # SKIP_LOG
            take = takes[op["take_i"]]
            base.update({
                "confidence": "UNRESOLVED",
                "reason": "logged take with no recorded event",
                "log_index": take["log_index"],
                "shot_count": "" if take["shot_count"] is None else take["shot_count"],
                "matched_shot_id": take["shot_id"], "take": take["take"],
                "quality": take["quality"],
                "log_duration_s": "" if take["duration_s"] is None else take["duration_s"],
                "log_note": take["note"],
            })
            n_action += 1
        rows.append([base[c] for c in PROPOSAL_COLUMNS])

    # frames for review cases
    if args.frames:
        os.makedirs(review_dir, exist_ok=True)
        col = {c: i for i, c in enumerate(PROPOSAL_COLUMNS)}
        for row in rows:
            if row[col["confidence"]] in ("AMBIGUOUS", "UNMATCHED") and row[col["main_file"]]:
                stem = f"row_{row[col['row']]:>03}_{row[col['event_id']]}_mid.jpg"
                dst = os.path.join(review_dir, stem)
                mid = max(0.5, float(row[col["file_duration_s"]]) / 2)
                subprocess.run([FFMPEG, "-v", "error", "-ss", str(mid), "-i",
                                row[col["main_file"]], "-frames:v", "1", "-y", dst],
                               capture_output=True)
                row[col["review_frames"]] = dst

    os.makedirs(out_dir, exist_ok=True)
    proposal_path = os.path.join(out_dir, "match_proposal.csv")
    atomic_write_csv(proposal_path, PROPOSAL_COLUMNS, rows)

    # collision pre-check across proposed output names (early warning)
    seen_names = {}
    col = {c: i for i, c in enumerate(PROPOSAL_COLUMNS)}
    for row in rows:
        for name in (row[col["output_names"]] or "").split("|"):
            if name and name in seen_names:
                print(f"  warn: output name collision: {name} (rows "
                      f"{seen_names[name]} + {row[col['row']]})")
            elif name:
                seen_names[name] = row[col["row"]]

    summary = {
        "tool_version": __version__, "source": source, "out": out_dir,
        "log_report": log["report"],
        "events": len(events), "log_takes": len(takes),
        "decisions": {
            "MATCH": sum(1 for o in ops if o["op"] == "MATCH"),
            "EXTRA_EVENT": sum(1 for o in ops if o["op"] == "EXTRA_EVENT"),
            "SKIP_LOG": sum(1 for o in ops if o["op"] == "SKIP_LOG"),
        },
        "high": sum(1 for o in ops if o.get("confidence") == "HIGH"),
        "needs_action": n_action,
        "proposal": proposal_path,
        "apply_command": f"python shot_match.py apply --proposal \"{proposal_path}\"",
    }
    if args.json_summary:
        atomic_write_text(os.path.join(out_dir, "match_proposal_summary.json"),
                          json.dumps(summary, indent=1))

    print(f"\n{len(events)} event(s) vs {len(takes)} log take(s): "
          f"{summary['decisions']['MATCH']} matched "
          f"({summary['high']} HIGH), "
          f"{summary['decisions']['EXTRA_EVENT']} extra event(s), "
          f"{summary['decisions']['SKIP_LOG']} unrecorded log row(s).")
    print(f"proposal -> {proposal_path}")
    if n_action:
        need = [str(row[col['row']]) for row in rows
                if row[col["confidence"]] != "HIGH"]
        print(f"[ACTION REQUIRED] {n_action} row(s) need review: rows {', '.join(need)}.")
        print("Edit the 'resolution' column: confirm / reassign:<shot_id>:<take> / "
              "extras:<desc> / skip-log. Then run:")
        print(f"  {summary['apply_command']}")
        return 2
    print(f"All rows HIGH. Apply with:\n  {summary['apply_command']}")
    return 0


# --------------------------------------------------------------------------- #
# proposal validation (shared by validate-proposal + apply)
# --------------------------------------------------------------------------- #

RESOLUTION_RX = re.compile(
    r"^(confirm|skip-log|extras:.+|reassign:[^:]+:[^:]+)$")


def read_proposal(path: str) -> list[dict]:
    with io.open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        die(f"empty proposal: {path}")
    missing = [c for c in PROPOSAL_COLUMNS if c not in rows[0]]
    if missing:
        die(f"proposal missing column(s) {missing} — regenerate with `propose`.")
    return rows


ALLOWED_RESOLUTIONS = {  # per decision type (R1: skip-log on a MATCH dropped media)
    "MATCH": ("", "confirm", "reassign:", "extras:"),
    "EXTRA_EVENT": ("reassign:", "extras:"),
    "SKIP_LOG": ("skip-log",),
}


def validate_proposal(rows: list[dict]) -> list[str]:
    """Returns list of per-row problems (empty = applicable). Resolution values
    are validated BY DECISION TYPE first — a grammar-valid value on the wrong
    row type is an error, never silently honored."""
    problems = []
    for r in rows:
        res = (r["resolution"] or "").strip()
        conf = r["confidence"]
        if res and not RESOLUTION_RX.match(res):
            problems.append(f"row {r['row']}: invalid resolution {res!r}")
            continue
        allowed = ALLOWED_RESOLUTIONS.get(r["decision"])
        if allowed is None:
            problems.append(f"row {r['row']}: unknown decision {r['decision']!r}")
            continue
        if res and not any((res == a) if not a.endswith(":") else res.startswith(a)
                           for a in allowed if a):
            problems.append(f"row {r['row']}: resolution {res!r} not allowed on a "
                            f"{r['decision']} row (allowed: {', '.join(a or 'blank' for a in allowed)})")
            continue
        if r["decision"] == "MATCH":
            if conf == "HIGH" or res:
                continue
            problems.append(f"row {r['row']}: {conf} match unresolved ({r['reason']})")
        elif r["decision"] == "EXTRA_EVENT":
            if not res:
                problems.append(f"row {r['row']}: extra event needs extras:<desc> or "
                                f"reassign:<shot_id>:<take>")
        else:  # SKIP_LOG
            if res != "skip-log":
                problems.append(f"row {r['row']}: unrecorded log row needs skip-log ack")
    return problems


def cmd_validate(args) -> int:
    rows = read_proposal(args.proposal)
    problems = validate_proposal(rows)
    for p in problems:
        print("  " + p)
    print(f"{'OK — applicable' if not problems else f'{len(problems)} problem(s)'}: "
          f"{len(rows)} row(s)")
    return 0 if not problems else 2


# --------------------------------------------------------------------------- #
# apply (copy-only organize; all-or-nothing)
# --------------------------------------------------------------------------- #

def cmd_apply(args) -> int:
    proposal_path = os.path.abspath(args.proposal)
    rows = read_proposal(proposal_path)
    problems = validate_proposal(rows)
    if problems:
        for p in problems:
            print("  " + p, file=sys.stderr)
        die(f"apply refused — {len(problems)} unresolved row(s). "
            "Run validate-proposal after editing resolutions.", code=3)

    out_dir = args.out or os.path.dirname(proposal_path)
    out_dir = os.path.abspath(out_dir)
    matrix = load_matrix(args.matrix)
    channel_labels = dict(DEFAULT_CHANNEL_LABELS)
    for pair in (getattr(args, "channel_map", None) or "").split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            channel_labels[k.strip().upper()] = v.strip()

    # plan: expand rows -> copy jobs (resolutions applied)
    jobs, caveats = [], []
    for r in rows:
        res = (r["resolution"] or "").strip()
        if r["decision"] == "SKIP_LOG":
            caveats.append(f"unrecorded log row acknowledged: "
                           f"{r['matched_shot_id']} {r['take']} ({r['log_note']})")
            continue
        files = [p for p in (r["source_files"] or "").split("|") if p]
        if not files:
            continue
        proposal_names = None
        if res.startswith("extras:"):
            desc = safe_component(res.split(":", 1)[1].strip().replace(" ", "-"),
                                  "extras description", r["row"])
            folder = "_unlogged" if desc.lower().startswith("unlogged") else "_extras"
            shot_id, take, quality, note = "(none)", "", "", r["log_note"] or r["reason"]
            name_stem = desc
        else:
            if res.startswith("reassign:"):
                _, shot_id, take = res.split(":", 2)
                shot_id = safe_component(shot_id, "shot_id", r["row"])
                take = safe_component(take, "take", r["row"])
                quality, name_stem = "unconfirmed", None
                caveats.append(f"row {r['row']} reassigned to {shot_id} {take} "
                               f"(was {r['matched_shot_id'] or 'unmatched'}; {r['reason']})")
            else:
                # confirmed/HIGH MATCH: reuse the AUDITED names from the proposal
                # verbatim (R1: apply must never re-derive what propose promised)
                shot_id = safe_component(r["matched_shot_id"], "shot_id", r["row"])
                take, quality, name_stem = r["take"], r["quality"], None
                proposal_names = [n for n in (r["output_names"] or "").split("|") if n]
                if len(proposal_names) != len(files):
                    die(f"row {r['row']}: output_names/source_files count mismatch "
                        f"({len(proposal_names)} vs {len(files)}) — regenerate the proposal.")
                if r["confidence"] != "HIGH":
                    caveats.append(f"row {r['row']} confirmed despite {r['confidence']}: "
                                   f"{r['reason']}")
            folder, note = shot_id, r["log_note"]
        try:
            row_dur = round(float(r["file_duration_s"]), 1)
        except (ValueError, TypeError):
            row_dur = None
        row_seen: dict[str, int] = {}   # same-second duplicate suffixing (R2)
        for fi, p in enumerate(files):
            fname = os.path.basename(p)
            m = TIME_RX.search(fname)
            if not m:
                die(f"row {r['row']}: source file has no HH-MM-SS timestamp: {fname}")
            cm = CHAN_RX.match(fname)
            channel = cm.group(1).upper() if cm else "MAIN"
            label = channel_labels.get(channel, channel)
            ext = os.path.splitext(fname)[1].lower()
            if proposal_names is not None:
                new_name = proposal_names[fi]
                # label column derives from the audited name (never re-guessed);
                # strip a _dupN suffix, then take the span between the known
                # prefix and the trailing timestamp (labels may contain '_')
                core = os.path.splitext(new_name)[0]
                dm = re.match(r"^(.*)_dup\d+$", core)
                core = dm.group(1) if dm else core
                prefix = f"{shot_id}_{take}_{quality}_"
                if core.startswith(prefix) and core.endswith("_" + m.group(1)):
                    label = core[len(prefix):-(len(m.group(1)) + 1)]
            else:
                if name_stem:
                    stem = f"{name_stem}_{label}_{m.group(1)}"
                else:
                    stem = f"{shot_id}_{take}_{quality}_{label}_{m.group(1)}"
                n = row_seen.get(stem, 0)
                row_seen[stem] = n + 1
                new_name = stem + (f"_dup{n + 1}" if n else "") + ext
            safe_component(new_name, "output name", r["row"])
            jobs.append({"src": p, "folder": folder, "new_name": new_name,
                         "shot_id": shot_id, "take": take, "quality": quality,
                         "channel": channel, "label": label, "note": note,
                         "dur": row_dur})

    if not jobs:
        die("nothing to apply (no copy jobs derived from the proposal)")

    # all-or-nothing pre-checks: sources exist, dests contained, no collisions,
    # never overwrite different content
    seen_dest, errors = {}, []
    for j in jobs:
        dest = os.path.join(out_dir, j["folder"], j["new_name"])
        if not _is_within(dest, out_dir):
            errors.append(f"destination escapes --out (refusing): {dest}")
        src_ok = os.path.isfile(j["src"])
        if not src_ok:
            errors.append(f"missing source: {j['src']}")
        if dest in seen_dest:
            errors.append(f"destination collision: {dest}")
        seen_dest[dest] = True
        if src_ok and os.path.isfile(dest) and \
           os.path.getsize(dest) != os.path.getsize(j["src"]):
            errors.append(f"exists with DIFFERENT size (refusing overwrite): {dest}")
        if os.path.exists(dest + ".part"):
            errors.append(f"stale .part beside destination (not ours — clean it "
                          f"first): {dest}.part")
        j["dest"] = dest
    if errors:
        for e in errors:
            print("  " + e, file=sys.stderr)
        die(f"apply refused — {len(errors)} pre-check failure(s); nothing copied.")

    # copy via tmp+rename (no partial files ever land at final names — R1);
    # on any failure, roll back every file THIS run created, then die.
    copied, skipped, created, tmp = 0, 0, [], None
    try:
        for j in jobs:
            os.makedirs(os.path.dirname(j["dest"]), exist_ok=True)
            if os.path.isfile(j["dest"]):
                skipped += 1           # identical size — idempotent re-run
                continue
            tmp = j["dest"] + ".part"
            shutil.copy2(j["src"], tmp)
            if os.path.getsize(tmp) != os.path.getsize(j["src"]):
                raise RuntimeError(f"size mismatch after copy: {tmp}")
            os.replace(tmp, j["dest"])
            created.append(j["dest"])
            copied += 1
    except BaseException as e:
        for path in ([tmp] if tmp else []) + created:
            try:
                os.remove(path)
            except OSError:
                pass
        die(f"apply FAILED mid-copy ({e.__class__.__name__}: {e}) — rolled back "
            f"{len(created)} file(s) created by this run; nothing partial remains.")

    # verification: sizes checked above; MD5 per --md5 policy
    if args.md5 != "off":
        by_folder: dict[str, list[dict]] = {}
        for j in jobs:
            by_folder.setdefault(j["folder"], []).append(j)
        for folder, group in sorted(by_folder.items()):
            picks = group if args.md5 == "all" else [random.choice(group)]
            for j in picks:
                if md5_of(j["src"]) != md5_of(j["dest"]):
                    die(f"MD5 mismatch: {j['dest']}")
        print(f"MD5 verified ({args.md5}): "
              f"{sum(len(g) if args.md5 == 'all' else 1 for g in by_folder.values())} file(s)")

    # manifests + summaries (schema parity with the PS1)
    manifest_rows, summary_rows = [], []
    for j in sorted(jobs, key=lambda j: (j["folder"], j["new_name"])):
        size_mb = round(os.path.getsize(j["dest"]) / 1048576, 1)
        manifest_rows.append([os.path.basename(j["src"]), j["new_name"], j["folder"],
                              j["shot_id"], j["take"], j["quality"], j["channel"],
                              j["label"], j["note"], size_mb])
        # duration comes from the proposal (probed once at propose time — R1
        # perf); probe only if a hand-edited row lost it
        dur = j["dur"] if j["dur"] is not None else round(probe_duration(j["dest"]), 1)
        variant = ""
        if j["shot_id"] not in ("(none)", ""):
            tail = re.sub(r"^\d+\.\d+", "", j["shot_id"])
            variant = matrix.get(j["shot_id"].lower(), "") or \
                matrix.get(tail[:1].lower(), "") if tail else ""
        summary_rows.append([j["new_name"], j["folder"], j["dest"], j["shot_id"],
                             variant or "(not a logged take)" if j["shot_id"] == "(none)"
                             else variant, matrix.get(j["shot_id"].split(".")[0].lower(), ""),
                             j["take"], j["quality"], j["quality"] == "good",
                             j["channel"], j["label"], dur, size_mb, j["note"],
                             os.path.basename(j["src"]), j["src"]])

    atomic_write_csv(os.path.join(out_dir, "rename_manifest.csv"),
                     MANIFEST_COLUMNS, manifest_rows)
    atomic_write_csv(os.path.join(out_dir, "shot_summary.csv"),
                     SUMMARY_COLUMNS, summary_rows)
    by_folder_rows: dict[str, list] = {}
    for row in summary_rows:
        by_folder_rows.setdefault(row[1], []).append(row)
    for folder, group in by_folder_rows.items():
        atomic_write_csv(os.path.join(out_dir, folder, "_summary.csv"),
                         SUMMARY_COLUMNS, group)

    from datetime import date
    caveat_md = "\n".join(f"- {c}" for c in caveats) or "- none"
    atomic_write_text(os.path.join(out_dir, "README.md"), f"""# Organized takes — {date.today().isoformat()}

Compiled: {date.today().isoformat()} by shot_match.py v{__version__} (proposal: {os.path.basename(proposal_path)}).
Copy-only organize; sources untouched. {copied} file(s) copied, {skipped} already present.

## Known caveats / judgment calls
{caveat_md}

Verify: per-folder counts vs takes x channels; spot MD5 done at apply time
(--md5 {args.md5}). Full conventions: the shoot's ORGANIZE_RUNBOOK.md.
""")
    print(f"APPLIED: {copied} copied, {skipped} already present -> {out_dir}")
    print(f"manifest/summaries/README written. {len(caveats)} caveat(s) recorded.")
    return 0


# --------------------------------------------------------------------------- #
# inspect-log
# --------------------------------------------------------------------------- #

def cmd_inspect(args) -> int:
    overrides = {f: getattr(args, f"col_{f}") for f in HEADER_ALIASES}
    log = load_take_log(args.log, overrides, args.mapping)
    print(json.dumps(log["report"], indent=1))
    for t in log["takes"][:8]:
        print(f"  {t['shot_count']}: {t['shot_id']} {t['take']} "
              f"{t['quality']} dur={t['duration_s']}")
    if len(log["takes"]) > 8:
        print(f"  ... {len(log['takes']) - 8} more")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def add_col_flags(p: argparse.ArgumentParser) -> None:
    for f in HEADER_ALIASES:
        p.add_argument(f"--col-{f.replace('_', '-')}", dest=f"col_{f}", default=None,
                       help=f"take-log column name for {f}")
    p.add_argument("--mapping", default=None,
                   help='per-shoot column mapping JSON: {"columns": {"shot_id": "Shot", ...}}')


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Match recorder files to a take log and organize copies "
                    f"(v{__version__}). Propose is read-only; apply is gated.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("inspect-log", help="parse the take log, print the ingest report")
    p.add_argument("--log", required=True)
    add_col_flags(p)
    p.set_defaults(fn=cmd_inspect)

    p = sub.add_parser("propose", help="read-only: align files to log, write match_proposal.csv")
    p.add_argument("--source", required=True, help="flat recorder folder (read-only)")
    p.add_argument("--log", required=True, help="take-log CSV export")
    p.add_argument("--out", required=True, help="Organized destination folder")
    p.add_argument("--matrix", default=None, help="shot_matrix.csv (descriptions)")
    p.add_argument("--exclude-manifest", default=None,
                   help="previous rename_manifest.csv — dedup ONLY, never match answers")
    p.add_argument("--frames", action="store_true",
                   help="extract mid-frames for AMBIGUOUS/UNMATCHED into --review-dir")
    p.add_argument("--review-dir", default=None)
    p.add_argument("--event-window-s", type=float, default=3.0)
    p.add_argument("--max-duration-delta", type=float, default=2.5)
    p.add_argument("--channel-map", default=None,
                   help='override channel labels, e.g. "CH2=CH2-rawcam,CH3=CH3-unreal"')
    p.add_argument("--json-summary", action="store_true",
                   help="also write match_proposal_summary.json")
    add_col_flags(p)
    p.set_defaults(fn=cmd_propose)

    p = sub.add_parser("validate-proposal", help="check a proposal's resolutions")
    p.add_argument("--proposal", required=True)
    p.set_defaults(fn=cmd_validate)

    p = sub.add_parser("apply", help="copy-only organize from a fully-resolved proposal")
    p.add_argument("--proposal", required=True)
    p.add_argument("--out", default=None,
                   help="destination (default: the proposal's folder)")
    p.add_argument("--matrix", default=None)
    p.add_argument("--channel-map", default=None,
                   help="channel label overrides for reassign/extras naming "
                        "(confirmed matches always reuse the proposal's audited names)")
    p.add_argument("--md5", choices=["spot", "all", "off"], default="spot",
                   help="copy verification depth (default spot: one file per folder)")
    p.set_defaults(fn=cmd_apply)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
