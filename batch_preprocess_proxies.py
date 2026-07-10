"""Batch proxy preprocessing engine — CSV-driven trim/transcode for Seedance refs.

Compiled: 2026-07-07 · Last updated: 2026-07-10

Preprocessing ONLY: no asset registration, no API calls, zero spend risk.
Consumes the batch CSV, emits trimmed/re-encoded proxies + the SAME CSV back with
one added `proxy_file` column + a per-row report. Design contract: see README.

Usage:
    python batch_preprocess_proxies.py --csv path\\to\\batch.csv
        [--proxy-dir path]      default: <csv dir>\\proxies; a per-row
                                `proxy_dir` CSV column overrides it row-by-row
        [--rows id1,id2,...]    process only these job_ids
        [--dry-run]             plan + validate everything, encode nothing
        [--crf 19]

`proxy_res` accepts:
    720p / 720       scale to that height, aspect kept (scale=-2:H)
    1280x720         exact manual dims (even-snapped; AR change noted, not blocked)
    format targets   seedance720p (recommended) / seedance1080p / seedance /
                     wan480p / wan720p — "resize to the best suitable target":
                     fit the source AR into that class's pixel area via
                     NV_Comfy_Utils smart_resize_ops, downscaling oversized
                     sources toward the budget and UPSCALING only to satisfy
                     hard API floors. Bare `seedance` keeps source size, only
                     clamping into the legal area window. Seedance kinds
                     HARD-FAIL the row (`seedance-noncompliant`) on fps outside
                     24-60, clip length outside 2-15s, image AR outside
                     0.4-2.5, or size caps (200 MB video / 30 MB image); other
                     Seedance-bound modes get the same checks as report
                     WARNINGS; wan targets skip them (different lane).
Image plates are processed only with a seedance/wan format target (named
`{job_id}_img_{W}x{H}.png`); otherwise they are skipped as before.

Contract highlights (see spec for the why):
  * Proxy name bakes the trim window in — it IS the fingerprint key downstream:
        {job_id}_in{in}_out{out}_{fps}fps_{res}.mp4
    An existing target that validates == idempotent skip (status ok). An existing
    target that does NOT validate == hard `name-collision` (never overwritten).
  * Sources are read-only; `Organized` dirs are never written into and anything
    under `StudioRecords` is never even read.
  * Writes go to `<name>.part` first, are ffprobe-validated, then renamed.
  * Unknown CSV columns pass through verbatim; no reorder, no renames. The CSV
    write is atomic (tmp + replace) and keeps a `.bak`.

stdlib + ffmpeg/ffprobe subprocess only. Importable by proxy_trim_station.py.
"""

import argparse
import csv
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

__version__ = "0.3.1"   # stamped into reports/UI — drift visibility across copies

FFMPEG = os.environ.get("ZEROGEN_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("ZEROGEN_FFPROBE", "ffprobe")

DURATION_TOL_S = 0.2   # spec §5a: every proxy duration ≈ (out - in) ±0.2s
FPS_TOL = 0.1
DEFAULT_CRF = 19

# --- Seedance 2.0 ref-input contract (SEEDANCE_2.0_CAPABILITIES.md "Input limits",
# BytePlus doc 2298881). Pixel-geometry planning is delegated to NV_SmartResize's
# smart_resize_ops (same doc, same constants, offline-tested there); the caps below
# are the non-geometry parts of the contract that module deliberately does not own.
SEEDANCE_VID_FPS_MIN = 24.0
SEEDANCE_VID_FPS_MAX = 60.0
SEEDANCE_VID_CLIP_MIN_S = 2.0
SEEDANCE_VID_CLIP_MAX_S = 15.0
SEEDANCE_VID_MAX_BYTES = 200 * 1024 * 1024
SEEDANCE_IMG_MAX_BYTES = 30 * 1024 * 1024


def _load_smart_resize_ops():
    """Import the pure sizing math (no torch). Search order: env override,
    the vendored copy shipped with this repo, then the NV_Comfy_Utils sibling
    (when running from inside a ComfyUI custom_nodes checkout). Returns None
    if nowhere found — only seedance/wan proxy_res rows need it."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("ZEROGEN_SMART_RESIZE_OPS"),
        os.path.join(here, "smart_resize_ops.py"),          # vendored
        os.path.join(here, "..", "..", "NV_Comfy_Utils",    # sibling repo
                     "src", "KNF_Utils", "smart_resize_ops.py"),
    ]
    for path in candidates:
        if not path:
            continue
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            continue
        spec = importlib.util.spec_from_file_location("nv_smart_resize_ops", path)
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)
        except Exception:
            continue
        return mod
    return None


_SMART = _load_smart_resize_ops()

# Statuses (spec §4.3): ok / source-missing / trim-out-of-range /
# duration-mismatch / name-collision — plus the operational extras below.
S_OK = "ok"
S_SOURCE_MISSING = "source-missing"
S_TRIM_RANGE = "trim-out-of-range"
S_DURATION = "duration-mismatch"
S_COLLISION = "name-collision"
S_SKIPPED = "skipped"          # nothing for this tool to do on the row
S_ROW_ERROR = "row-error"      # malformed row / guarded path
S_ENCODE_FAILED = "encode-failed"
S_NONCOMPLIANT = "seedance-noncompliant"  # proxy_res=seedance row breaks the contract
S_WOULD_ENCODE = "would-encode"  # dry-run only

FAILURE_STATUSES = {S_SOURCE_MISSING, S_TRIM_RANGE, S_DURATION, S_COLLISION,
                    S_ROW_ERROR, S_ENCODE_FAILED, S_NONCOMPLIANT}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".exr", ".gif"}

# Columns this tool reads / writes (normalized names). Everything else is the
# submit contract and passes through untouched.
COL_JOB_ID = "job_id"
COL_PLATE = "plate_file"
COL_TRIM_IN = "trim_in_s"
COL_TRIM_OUT = "trim_out_s"
COL_FPS = "proxy_fps"
COL_RES = "proxy_res"
COL_PROXY = "proxy_file"
COL_PROXY_DIR = "proxy_dir"    # optional per-row output-folder override
_ALIASES = {"id": COL_JOB_ID}  # BATCH_CSV_TEMPLATE §1 alias that matters here


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def norm_header(h):
    """Case/space/underscore-insensitive header key (matches the node's rules)."""
    return re.sub(r"[\s_\-]+", "_", (h or "").strip().lower())


def fmt_s(x):
    """Canonical seconds formatter for filenames: 12 -> '12.0', 12.25 -> '12.25'."""
    s = f"{float(x):.2f}"
    if s.endswith("0") and not s.endswith(".0"):
        s = s[:-1]
    return s


# Format targets: (kind, area-budget WxH). The budget is the "best suitable"
# target class — the planner fits the source AR into that pixel area, DOWN-scales
# oversized sources toward it, UP-scales only to satisfy hard API floors, and
# passes through untouched when the source already matches. WAN targets use the
# WanVideoWrapper-parity math (/16 latent snap) from the same module.
SMART_RES_TOKENS = {
    "seedance720p":  ("seedance", (1280, 720)),    # recommended ref default
    "seedance1080p": ("seedance", (1920, 1080)),
    "seedance":      ("seedance", None),           # fit-in-window, keep source size
    "wan480p":       ("wan", (832, 480)),
    "wan720p":       ("wan", (1280, 720)),
}


def parse_res_spec(text):
    """proxy_res cell -> dict describing the resize intent.

    '720p' / '720'   -> {'kind': 'height', 'height': 720}   scale=-2:H, AR kept
    '1280x720'       -> {'kind': 'exact', 'width': 1280, 'height': 720}
                        manual dims, even-snapped; AR change is deliberate + noted
    'seedance720p' / 'seedance1080p' / 'seedance' / 'wan480p' / 'wan720p'
                     -> {'kind': 'seedance'|'wan', 'budget': (W,H)|None}
                        format target via NV_SmartResize planning (see
                        SMART_RES_TOKENS); seedance kinds also gate the row on
                        the ref-input contract. Spaces/dashes tolerated
                        ('seedance 720p' == 'seedance720p').
    Raises ValueError on junk.
    """
    t = (text or "").strip().lower()
    if not t:
        raise ValueError("empty res")
    token = re.sub(r"[\s_\-]+", "", t)
    if token in SMART_RES_TOKENS:
        kind, budget = SMART_RES_TOKENS[token]
        return {"kind": kind, "budget": budget}
    m = re.fullmatch(r"(\d+)\s*p?", t)
    if m:
        return {"kind": "height", "height": int(m.group(1))}
    m = re.fullmatch(r"(\d+)\s*x\s*(\d+)", t)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        return {"kind": "exact", "width": w + (w % 2), "height": h + (h % 2)}
    raise ValueError(f"unrecognized proxy_res {text!r} (want 720p, 1280x720, "
                     f"or one of: {', '.join(SMART_RES_TOKENS)})")


def _parse_rate(rate):
    if not rate or rate in ("0/0", "N/A"):
        return None
    if "/" in rate:
        num, den = rate.split("/", 1)
        den = float(den)
        return float(num) / den if den else None
    return float(rate)


def _is_guarded_read(path):
    return "studiorecords" in path.replace("/", "\\").lower()


def _is_guarded_write(directory):
    parts = [p.lower() for p in re.split(r"[\\/]+", os.path.abspath(directory))]
    return any(p == "organized" or p.startswith("studiorecords") for p in parts)


def ffprobe_info(path, need_duration=True):
    """Return {'duration': float|None, 'width': int, 'height': int, 'fps': float|None}.

    Raises RuntimeError on probe failure (missing/corrupt/unreadable file), or
    when a video path reports no duration. Images probe fine with
    need_duration=False (their duration is None/irrelevant).
    """
    cmd = [FFPROBE, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=width,height,avg_frame_rate,duration",
           "-show_entries", "format=duration", "-of", "json", path]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except OSError as e:
        raise RuntimeError(f"ffprobe not runnable: {e}")
    except subprocess.TimeoutExpired:
        raise RuntimeError("ffprobe timed out (SMB stall?)")
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {(out.stderr or '').strip()[:300]}")
    data = json.loads(out.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError("no video stream")
    st = streams[0]
    dur = data.get("format", {}).get("duration") or st.get("duration")
    if dur is None and need_duration:
        raise RuntimeError("no duration reported")
    return {
        "duration": float(dur) if dur is not None else None,
        "width": int(st.get("width") or 0),
        "height": int(st.get("height") or 0),
        "fps": _parse_rate(st.get("avg_frame_rate")),
    }


# --------------------------------------------------------------------------- #
# CSV IO — preserve everything verbatim except the one column we own
# --------------------------------------------------------------------------- #

def load_csv(csv_path):
    """Read the batch CSV. Returns (header:list[str], rows:list[list[str]], colmap).

    colmap maps our normalized column names -> index in header (missing = absent).
    Blank lines are skipped (template §1). Cells are kept as raw strings.
    """
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        table = [r for r in reader if any((c or "").strip() for c in r)]
    if not table:
        raise RuntimeError(f"empty CSV: {csv_path}")
    header, rows = table[0], table[1:]
    # pad ragged rows so index writes are safe
    for r in rows:
        while len(r) < len(header):
            r.append("")
    colmap = {}
    for i, h in enumerate(header):
        key = norm_header(h)
        key = _ALIASES.get(key, key)
        if key and key not in colmap:
            colmap[key] = i
    return header, rows, colmap


def ensure_proxy_column(header, rows, colmap):
    """Append `proxy_file` at the END of the header if absent (no reordering)."""
    if COL_PROXY in colmap:
        return
    header.append(COL_PROXY)
    colmap[COL_PROXY] = len(header) - 1
    for r in rows:
        r.append("")


def write_csv_atomic(csv_path, header, rows):
    """tmp + os.replace, keeping a .bak of the pre-write file (spec §4.2)."""
    tmp = csv_path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)
    if os.path.exists(csv_path):
        shutil.copy2(csv_path, csv_path + ".bak")
    os.replace(tmp, csv_path)


# --------------------------------------------------------------------------- #
# planning
# --------------------------------------------------------------------------- #

def _cell(row, colmap, key):
    i = colmap.get(key)
    return (row[i] if i is not None and i < len(row) else "").strip()


def plan_row(row, colmap, proxy_dir):
    """Decide what to do with one CSV row. Returns a plan dict:

    {status, detail, job_id, source, trim_in, trim_out, fps, width, height,
     is_image, seedance, target, expected_dur}
    width/height are the EXACT output dims when known (exact/seedance modes),
    or None with `scale_height` set for the classic '720p' scale=-2:H path.
    status is S_OK (target exists + validates), S_SKIPPED, an error status, or
    None meaning "needs encode".
    """
    job_id = _cell(row, colmap, COL_JOB_ID)
    plan = {"job_id": job_id or "<no job_id>", "status": None, "detail": "",
            "target": "", "expected_dur": None}

    src = _cell(row, colmap, COL_PLATE)
    trim_in_raw = _cell(row, colmap, COL_TRIM_IN)
    trim_out_raw = _cell(row, colmap, COL_TRIM_OUT)
    fps_raw = _cell(row, colmap, COL_FPS)
    res_raw = _cell(row, colmap, COL_RES)
    row_dir = _cell(row, colmap, COL_PROXY_DIR)

    if not any((trim_in_raw, trim_out_raw, fps_raw, res_raw)):
        plan.update(status=S_SKIPPED, detail="no preprocessing columns set")
        return plan
    if not src:
        plan.update(status=S_ROW_ERROR,
                    detail="preprocessing columns set but plate_file is empty")
        return plan
    if not job_id:
        plan.update(status=S_ROW_ERROR, detail="job_id is required")
        return plan
    if re.search(r'[\\/:*?"<>|]', job_id):
        plan.update(status=S_ROW_ERROR,
                    detail=f"job_id {job_id!r} contains filename-illegal characters")
        return plan
    if _is_guarded_read(src):
        plan.update(status=S_ROW_ERROR,
                    detail="plate_file is under StudioRecords — guarded, never read")
        return plan

    try:
        res = parse_res_spec(res_raw) if res_raw else None
    except ValueError as e:
        plan.update(status=S_ROW_ERROR, detail=str(e))
        return plan

    # per-row output-folder override (same guards as the run-level dir)
    if row_dir:
        if _is_guarded_write(row_dir):
            plan.update(status=S_ROW_ERROR,
                        detail=f"proxy_dir {row_dir!r} is read-only "
                               "(Organized/StudioRecords)")
            return plan
        proxy_dir = os.path.abspath(row_dir)

    is_image = os.path.splitext(src)[1].lower() in IMAGE_EXTS
    if is_image:
        if not res or res["kind"] not in ("seedance", "wan"):
            plan.update(status=S_SKIPPED,
                        detail="plate is an image (set a seedance/wan proxy_res "
                               "format target to resize it)")
            return plan
        return _plan_image_row(plan, src, proxy_dir, res,
                               trim_in_raw, trim_out_raw, fps_raw)

    if not os.path.isfile(src):
        plan.update(status=S_SOURCE_MISSING, detail=src)
        return plan
    try:
        info = ffprobe_info(src)
    except RuntimeError as e:
        plan.update(status=S_SOURCE_MISSING, detail=f"probe failed: {e}")
        return plan
    src_dur = info["duration"]

    try:
        trim_in = float(trim_in_raw) if trim_in_raw else 0.0
        trim_out = float(trim_out_raw) if trim_out_raw else src_dur
    except ValueError:
        plan.update(status=S_ROW_ERROR,
                    detail=f"non-numeric trim ({trim_in_raw!r}/{trim_out_raw!r})")
        return plan
    if trim_in < 0 or trim_out <= trim_in or trim_out > src_dur + 0.05:
        plan.update(status=S_TRIM_RANGE,
                    detail=f"window [{trim_in}, {trim_out}] vs source {src_dur:.2f}s")
        return plan

    try:
        fps = float(fps_raw) if fps_raw else None
        if fps is not None and fps <= 0:
            raise ValueError
    except ValueError:
        plan.update(status=S_ROW_ERROR, detail=f"bad proxy_fps {fps_raw!r}")
        return plan

    # resolve output dims per res kind
    width = height = scale_height = None
    seedance = bool(res and res["kind"] == "seedance")
    is_wan = bool(res and res["kind"] == "wan")
    notes = []
    if res is None:
        pass                                   # no scaling
    elif res["kind"] == "height":
        scale_height = res["height"]
    elif res["kind"] == "exact":
        width, height = res["width"], res["height"]
        in_ar = info["width"] / info["height"] if info["height"] else 0
        out_ar = width / height
        if in_ar and abs(out_ar - in_ar) / in_ar > 0.01:
            notes.append(f"manual {width}x{height} changes aspect "
                         f"({in_ar:.3f} -> {out_ar:.3f})")
    else:  # seedance / wan format target
        if _SMART is None:
            plan.update(status=S_ROW_ERROR,
                        detail="seedance/wan proxy_res targets need NV_Comfy_Utils "
                               "smart_resize_ops (sibling repo not found; or set "
                               "ZEROGEN_SMART_RESIZE_OPS to the file)")
            return plan
        bw, bh = res.get("budget") or (info["width"], info["height"])
        mode = "seedance_video" if seedance else "wan_closest"
        rp = _SMART.plan_resize(mode, info["height"], info["width"],
                                bw, bh, "keep_input", 2)
        width, height = rp.width, rp.height
        notes.extend(rp.notes)

    expected = trim_out - trim_in
    eff_fps = fps if fps is not None else info["fps"]

    # Seedance ref-video contract: hard gate in seedance mode, warnings for the
    # other Seedance-bound modes; suppressed entirely for WAN targets (that
    # lane never touches the Seedance API).
    violations = []
    if eff_fps is not None and not (SEEDANCE_VID_FPS_MIN - FPS_TOL <= eff_fps
                                    <= SEEDANCE_VID_FPS_MAX + FPS_TOL):
        violations.append(f"fps {eff_fps:g} outside Seedance [{SEEDANCE_VID_FPS_MIN:g}"
                          f"-{SEEDANCE_VID_FPS_MAX:g}] (set proxy_fps=24)")
    if not (SEEDANCE_VID_CLIP_MIN_S <= expected <= SEEDANCE_VID_CLIP_MAX_S):
        violations.append(f"clip {expected:.2f}s outside Seedance "
                          f"[{SEEDANCE_VID_CLIP_MIN_S:g}-{SEEDANCE_VID_CLIP_MAX_S:g}]s "
                          "(adjust the trim window)")
    if seedance and violations:
        plan.update(status=S_NONCOMPLIANT, detail="; ".join(violations))
        return plan
    if not is_wan:
        notes.extend("warn: " + v for v in violations)

    if width is not None:
        res_token = f"{width}x{height}"
    elif scale_height is not None:
        res_token = f"{scale_height}p"
    else:
        res_token = f"{info['height']}p"
    name_fps = fps if fps is not None else (info["fps"] or 0)
    target = os.path.join(
        proxy_dir,
        f"{job_id}_in{fmt_s(trim_in)}_out{fmt_s(trim_out)}"
        f"_{name_fps:g}fps_{res_token}.mp4")

    plan.update(source=src, trim_in=trim_in, trim_out=trim_out,
                whole_clip=(not trim_in_raw and not trim_out_raw),
                fps=fps, width=width, height=height, scale_height=scale_height,
                is_image=False, seedance=seedance, target=target,
                expected_dur=expected, detail="; ".join(notes))

    if os.path.exists(target):
        ok, why = _validate_proxy(target, expected, fps, width,
                                  height if width is not None else scale_height)
        if ok:
            plan.update(status=S_OK, detail="existing proxy validates (skipped re-encode)")
        else:
            plan.update(status=S_COLLISION,
                        detail=f"target exists but does not validate ({why}) — refusing to overwrite")
    return plan


def _plan_image_row(plan, src, proxy_dir, res, trim_in_raw, trim_out_raw,
                    fps_raw):
    """A seedance/wan format target on an image plate: fit it to that format's
    geometry (Seedance image contract / WAN latent-snapped dims), re-encoded
    to PNG."""
    seedance = res["kind"] == "seedance"
    if _SMART is None:
        plan.update(status=S_ROW_ERROR,
                    detail="seedance/wan proxy_res targets need NV_Comfy_Utils "
                           "smart_resize_ops (sibling repo not found; or set "
                           "ZEROGEN_SMART_RESIZE_OPS to the file)")
        return plan
    if not os.path.isfile(src):
        plan.update(status=S_SOURCE_MISSING, detail=src)
        return plan
    try:
        info = ffprobe_info(src, need_duration=False)
    except RuntimeError as e:
        plan.update(status=S_SOURCE_MISSING, detail=f"probe failed: {e}")
        return plan
    bw, bh = res.get("budget") or (info["width"], info["height"])
    mode = "seedance_image" if seedance else "wan_closest"
    try:
        rp = _SMART.plan_resize(mode, info["height"], info["width"],
                                bw, bh, "keep_input", 2)
    except ValueError as e:  # AR outside the legal window — needs a crop decision
        plan.update(status=S_NONCOMPLIANT, detail=str(e))
        return plan

    notes = list(rp.notes)
    if trim_in_raw or trim_out_raw or fps_raw:
        notes.append("trim/fps columns ignored for an image plate")
    target = os.path.join(proxy_dir,
                          f"{plan['job_id']}_img_{rp.width}x{rp.height}.png")
    plan.update(source=src, is_image=True, seedance=seedance,
                width=rp.width, height=rp.height, scale_height=None,
                fps=None, expected_dur=None, target=target,
                detail="; ".join(notes))

    if os.path.exists(target):
        ok, why = _validate_proxy(target, None, None, rp.width, rp.height,
                                  is_image=True)
        if ok:
            plan.update(status=S_OK, detail="existing proxy validates (skipped re-encode)")
        else:
            plan.update(status=S_COLLISION,
                        detail=f"target exists but does not validate ({why}) — refusing to overwrite")
    return plan


def _validate_proxy(path, expected_dur, fps, width, height, is_image=False):
    try:
        info = ffprobe_info(path, need_duration=not is_image)
    except RuntimeError as e:
        return False, f"probe failed: {e}"
    if not is_image and expected_dur is not None:
        if abs(info["duration"] - expected_dur) > DURATION_TOL_S:
            return False, (f"duration {info['duration']:.2f}s vs expected "
                           f"{expected_dur:.2f}s (tol ±{DURATION_TOL_S}s)")
    if fps is not None and info["fps"] is not None and abs(info["fps"] - fps) > FPS_TOL:
        return False, f"fps {info['fps']:.3f} vs expected {fps:g}"
    if width is not None and info["width"] != width:
        return False, f"width {info['width']} vs expected {width}"
    if height is not None and info["height"] != height:
        return False, f"height {info['height']} vs expected {height}"
    return True, ""


# --------------------------------------------------------------------------- #
# encoding
# --------------------------------------------------------------------------- #

def _run_ffmpeg(cmd, expected_dur=None, progress=None, timeout_s=1800):
    """Run ffmpeg. With `progress` + `expected_dur`, streams -progress updates
    as a 0..1 fraction. Returns (ok, error_detail)."""
    if progress and expected_dur:
        cmd = cmd[:-1] + ["-progress", "pipe:1", "-nostats", cmd[-1]]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
    except OSError as e:
        return False, f"ffmpeg not runnable: {e}"
    stderr_buf = []
    drain = threading.Thread(target=lambda: stderr_buf.append(proc.stderr.read()),
                             daemon=True)
    drain.start()
    # Watchdog: a wedged ffmpeg that emits NOTHING would block readline past
    # any in-loop deadline check — the timer kills it regardless (the old
    # subprocess.run(timeout=) guarantee, preserved).
    timed_out = []
    killer = threading.Timer(timeout_s,
                             lambda: (timed_out.append(True), proc.kill()))
    killer.start()
    try:
        for line in proc.stdout:
            if progress and expected_dur and line.startswith("out_time_us="):
                try:
                    frac = int(line.split("=", 1)[1]) / 1e6 / expected_dur
                    progress(max(0.0, min(1.0, frac)))
                except ValueError:
                    pass
        rc = proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        return False, "ffmpeg timed out"
    finally:
        killer.cancel()
    drain.join(timeout=5)
    if timed_out:
        return False, "ffmpeg timed out"
    if rc != 0:
        err = (stderr_buf[0] if stderr_buf else "").strip()[-400:]
        return False, err or f"ffmpeg exit {rc}"
    return True, ""


def encode_row(plan, crf=DEFAULT_CRF, progress=None):
    """Run ffmpeg for a planned row. Returns (status, detail).

    Writes `<target>.part`, ffprobe-validates it, then renames — never a partial
    file at the final name (spec §3, SMB safety). `progress` (optional) receives
    a 0..1 fraction while the encode runs.
    """
    target = plan["target"]
    part = target + ".part"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if os.path.exists(part):
        os.remove(part)  # stale leftover from a killed run

    filters = []
    if not plan.get("is_image") and plan["fps"] is not None:
        filters.append(f"fps={plan['fps']:g}")          # plain drop, no interpolation
    if plan.get("width") is not None:
        filters.append(f"scale={plan['width']}:{plan['height']}")
    elif plan.get("scale_height") is not None:
        filters.append(f"scale=-2:{plan['scale_height']}")  # -2 keeps width even

    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
           "-i", plan["source"]]
    if plan.get("is_image"):
        if filters:
            cmd += ["-vf", ",".join(filters)]
        cmd += ["-frames:v", "1", "-c:v", "png", "-f", "image2", part]
    else:
        if not plan.get("whole_clip"):
            # output-side -ss/-to: decode-accurate trim (we re-encode anyway, §5a)
            cmd += ["-ss", f"{plan['trim_in']:.3f}", "-to", f"{plan['trim_out']:.3f}"]
        cmd += ["-map", "0:v:0", "-an", "-sn", "-dn"]
        if filters:
            cmd += ["-vf", ",".join(filters)]
        cmd += ["-c:v", "libx264", "-crf", str(crf), "-preset", "medium",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", "-f", "mp4", part]

    ok_run, err = _run_ffmpeg(
        cmd, expected_dur=None if plan.get("is_image") else plan["expected_dur"],
        progress=progress)
    if not ok_run:
        _cleanup(part)
        return S_ENCODE_FAILED, err

    check_h = plan["height"] if plan.get("width") is not None \
        else plan.get("scale_height")
    ok, why = _validate_proxy(part, plan["expected_dur"], plan["fps"],
                              plan.get("width"), check_h,
                              is_image=plan.get("is_image", False))
    if not ok:
        _cleanup(part)
        return S_DURATION, why

    if plan.get("seedance"):  # file-size part of the ref-input contract
        cap = SEEDANCE_IMG_MAX_BYTES if plan.get("is_image") \
            else SEEDANCE_VID_MAX_BYTES
        size = os.path.getsize(part)
        if size > cap:
            _cleanup(part)
            return S_NONCOMPLIANT, (f"encoded file {size / 1e6:.0f} MB exceeds the "
                                    f"Seedance {cap // (1024 * 1024)} MB cap")
    os.replace(part, target)
    return S_OK, "encoded"


def _cleanup(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #

def process_csv(csv_path, proxy_dir=None, only_ids=None, dry_run=False,
                crf=DEFAULT_CRF, progress=None, encode_progress=None):
    """Full run: plan + encode every (selected) row, update CSV, return report.

    progress: optional callable(job_id, status, detail) fired per finished row —
    used by proxy_trim_station.py to stream per-row status.
    encode_progress: optional callable(job_id, fraction 0..1) fired while a
    row's ffmpeg encode runs (parsed from -progress output).
    Report is a list of dicts: {job_id, status, detail, proxy_file, duration_s}.
    """
    csv_path = os.path.abspath(csv_path)
    proxy_dir = os.path.abspath(proxy_dir or
                                os.path.join(os.path.dirname(csv_path), "proxies"))
    if _is_guarded_write(proxy_dir):
        raise RuntimeError(
            f"refusing proxy dir {proxy_dir!r}: Organized/StudioRecords are read-only")

    header, rows, colmap = load_csv(csv_path)
    for col in (COL_JOB_ID, COL_PLATE):
        if col not in colmap:
            raise RuntimeError(f"CSV has no {col!r} column: {csv_path}")
    ensure_proxy_column(header, rows, colmap)

    wanted = {s.strip() for s in only_ids} if only_ids else None
    report, csv_dirty = [], False

    for row in rows:
        job_id = _cell(row, colmap, COL_JOB_ID)
        if wanted is not None and job_id not in wanted:
            continue
        plan = plan_row(row, colmap, proxy_dir)
        status, detail = plan["status"], plan["detail"]

        if status is None:  # needs encode
            notes = plan["detail"]
            if dry_run:
                status, detail = S_WOULD_ENCODE, os.path.basename(plan["target"])
            else:
                row_cb = ((lambda f, j=plan["job_id"]: encode_progress(j, f))
                          if encode_progress else None)
                status, detail = encode_row(plan, crf=crf, progress=row_cb)
            if notes:  # planning notes/warnings survive into the report
                detail = "; ".join(x for x in (detail, notes) if x)

        entry = {"job_id": plan["job_id"], "status": status, "detail": detail,
                 "proxy_file": plan["target"] if status == S_OK else "",
                 "duration_s": plan["expected_dur"]}
        if status == S_OK and not dry_run:
            if row[colmap[COL_PROXY]] != plan["target"]:
                row[colmap[COL_PROXY]] = plan["target"]
                csv_dirty = True
        report.append(entry)
        if progress:
            progress(plan["job_id"], status, detail)

    if csv_dirty and not dry_run:
        write_csv_atomic(csv_path, header, rows)
    if not dry_run:
        _write_report(csv_path, report)
    return report


_FFMPEG_VER = None


def _ffmpeg_version():
    """First line of `ffmpeg -version`, cached — stamped into reports so
    'my proxies look different' bug reports carry the encoder identity."""
    global _FFMPEG_VER
    if _FFMPEG_VER is None:
        try:
            out = subprocess.run([FFMPEG, "-version"], capture_output=True,
                                 text=True, timeout=15)
            _FFMPEG_VER = ((out.stdout or "").splitlines() or ["unknown"])[0].strip() \
                if out.returncode == 0 else "unknown"
        except Exception:
            _FFMPEG_VER = "unknown"
    return _FFMPEG_VER


def _write_report(csv_path, report):
    """Human .txt + machine .json, side by side next to the CSV."""
    stem = os.path.splitext(csv_path)[0]
    counts = {}
    for e in report:
        counts[e["status"]] = counts.get(e["status"], 0) + 1

    lines = [f"proxy preprocess report — {os.path.basename(csv_path)} "
             f"(tool v{__version__})", ""]
    for e in report:
        dur = f"{e['duration_s']:.2f}s" if e["duration_s"] is not None else "-"
        lines.append(f"{e['job_id']:<28} {e['status']:<18} {dur:<9} {e['detail']}")
    lines += ["", "totals: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))]
    path = stem + "_preprocess_report.txt"
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    with open(stem + "_preprocess_report.json", "w", encoding="utf-8") as f:
        json.dump({"tool": "batch_video_preprocessor", "version": __version__,
                   "ffmpeg": _ffmpeg_version(),
                   "csv": os.path.abspath(csv_path),
                   "generated": time.strftime("%Y-%m-%dT%H:%M:%S"),
                   "totals": counts, "rows": report}, f, indent=2)
    return path


def find_orphans(csv_path, proxy_dir=None):
    """Superseded-recipe proxies: files in the output dirs whose name starts
    with a known job_id but which no row's current proxy_file points at.
    The CSV is the authority; files not owned by a known job_id are never
    touched. Returns [{path, job_id, size}], no side effects."""
    csv_path = os.path.abspath(csv_path)
    header, rows, colmap = load_csv(csv_path)
    current, job_ids, dirs = set(), [], set()
    dirs.add(os.path.abspath(proxy_dir or
                             os.path.join(os.path.dirname(csv_path), "proxies")))
    for row in rows:
        job = _cell(row, colmap, COL_JOB_ID)
        if job:
            job_ids.append(job)
        pf = _cell(row, colmap, COL_PROXY)
        if pf:
            current.add(os.path.normcase(os.path.abspath(pf)))
            dirs.add(os.path.dirname(os.path.abspath(pf)))
        rd = _cell(row, colmap, COL_PROXY_DIR)
        if rd:
            dirs.add(os.path.abspath(rd))
    job_ids.sort(key=len, reverse=True)   # longest prefix wins (a vs a_b2)
    orphans = []
    for d in sorted(dirs):
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            path = os.path.join(d, name)
            if not os.path.isfile(path):
                continue
            owner = next((j for j in job_ids if name.startswith(j + "_")), None)
            if owner is None:
                continue
            if os.path.normcase(os.path.abspath(path)) in current:
                continue
            orphans.append({"path": path, "job_id": owner,
                            "size": os.path.getsize(path)})
    return orphans


def quarantine_orphans(orphans):
    """Move orphans into an `_orphans\\` subfolder beside each file (same
    volume, so os.replace is atomic). Never deletes. Returns new paths."""
    moved = []
    for o in orphans:
        dest_dir = os.path.join(os.path.dirname(o["path"]), "_orphans")
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, os.path.basename(o["path"]))
        stem, ext = os.path.splitext(dest)
        n = 2
        while os.path.exists(dest):
            dest = f"{stem}~{n}{ext}"
            n += 1
        os.replace(o["path"], dest)
        moved.append(dest)
    return moved


def print_report(report):
    for e in report:
        dur = f"{e['duration_s']:.2f}s" if e["duration_s"] is not None else "-"
        print(f"  {e['job_id']:<28} {e['status']:<18} {dur:<9} {e['detail']}")
    failed = sum(1 for e in report if e["status"] in FAILURE_STATUSES)
    print(f"\n{len(report)} row(s) processed, {failed} failed.")
    return failed


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Trim/re-encode reference proxies from a Seedance batch CSV.")
    ap.add_argument("--csv", required=True, help="batch CSV path")
    ap.add_argument("--proxy-dir", default=None,
                    help="output dir for proxies (default: <csv dir>\\proxies)")
    ap.add_argument("--rows", default=None,
                    help="comma-separated job_ids to process (default: all)")
    ap.add_argument("--dry-run", action="store_true",
                    help="plan + validate only, encode nothing, touch nothing")
    ap.add_argument("--crf", type=int, default=DEFAULT_CRF)
    ap.add_argument("--orphans", action="store_true",
                    help="list superseded-recipe proxies (CSV is the authority) "
                         "instead of processing")
    ap.add_argument("--quarantine", action="store_true",
                    help="with --orphans: move them to _orphans\\ subfolders "
                         "(never deletes)")
    args = ap.parse_args(argv)

    if args.orphans:
        orphans = find_orphans(args.csv, proxy_dir=args.proxy_dir)
        for o in orphans:
            print(f"  orphan  {o['size'] / 1e6:8.1f} MB  {o['path']}")
        total = sum(o["size"] for o in orphans)
        print(f"\n{len(orphans)} orphan(s), {total / 1e6:.1f} MB total.")
        if args.quarantine and orphans:
            for dest in quarantine_orphans(orphans):
                print(f"  moved -> {dest}")
        return 0

    only = args.rows.split(",") if args.rows else None
    report = process_csv(args.csv, proxy_dir=args.proxy_dir, only_ids=only,
                         dry_run=args.dry_run, crf=args.crf)
    failed = print_report(report)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
