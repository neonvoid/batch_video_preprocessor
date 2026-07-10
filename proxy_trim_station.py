"""Proxy Trim Station — local web UI for marking trim in/out points on shoot takes.

Compiled: 2026-07-07 · Last updated: 2026-07-10
Sits on top of the headless engine (batch_preprocess_proxies.py) — imports it,
never shells out. Operator docs: OPERATOR_GUIDE.md; full reference: README.

Usage:
    python proxy_trim_station.py --csv path\\to\\batch.csv
        [--proxy-dir path]   default: <csv dir>\\proxies
        [--port 8177] [--crf 19]

Then open http://127.0.0.1:8177/ . Keyboard: I/O mark in/out at playhead,
arrows step one frame (shift = 1s), P previews the trimmed window, S saves.

Security posture: binds localhost ONLY; media is served by job_id lookup into
the CSV's plate_file column — no arbitrary-path GET. StudioRecords paths are
refused at the media layer too. Single-operator assumption; saves re-read the
CSV first so an external edit isn't clobbered wholesale, and saving is blocked
while a processing run owns the CSV.
"""

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import threading
import time

from aiohttp import web

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import batch_preprocess_proxies as eng  # noqa: E402

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mts", ".mxf"}

# Extra normalized columns surfaced read-only in the worklist when present.
NOTE_COLS = ("notes", "status", "label")


class Station:
    def __init__(self, csv_path, proxy_dir, crf, group_pattern=None):
        self.csv_path = os.path.abspath(csv_path)
        self.proxy_dir = os.path.abspath(
            proxy_dir or os.path.join(os.path.dirname(csv_path), "proxies"))
        self.crf = crf
        # take-group key: capture group 1 of this regex on job_id (e.g.
        # "^(.+?_T\d+)" groups the 4 channel rows of one take)
        self.group_rx = re.compile(group_pattern, re.IGNORECASE) \
            if group_pattern else None
        self.lock = threading.Lock()      # guards progress + running flag
        self.csv_lock = threading.Lock()  # serializes CSV read-modify-writes
        self.running = False
        self.progress = {}                # job_id -> {status, detail}

    # ---- CSV helpers ------------------------------------------------------ #

    def locked(self, fn, *a, **k):
        """Serialize CSV read-modify-write operations — rapid-fire UI actions
        (double-clicked Remove, Apply during a snapshot) must never interleave."""
        with self.csv_lock:
            return fn(*a, **k)

    def read(self):
        return eng.load_csv(self.csv_path)

    def worklist(self):
        header, rows, colmap = self.read()
        out = []
        for row in rows:
            job = self._cell(row, colmap, eng.COL_JOB_ID)
            plate = self._cell(row, colmap, eng.COL_PLATE)
            ext = os.path.splitext(plate)[1].lower()
            item = {
                "job_id": job,
                "plate_file": plate,
                "plate_name": os.path.basename(plate),
                "trim_in_s": self._cell(row, colmap, eng.COL_TRIM_IN),
                "trim_out_s": self._cell(row, colmap, eng.COL_TRIM_OUT),
                "proxy_fps": self._cell(row, colmap, eng.COL_FPS),
                "proxy_res": self._cell(row, colmap, eng.COL_RES),
                "proxy_file": self._cell(row, colmap, eng.COL_PROXY),
                "proxy_dir": self._cell(row, colmap, eng.COL_PROXY_DIR),
                "playable": bool(plate) and ext in VIDEO_EXTS
                            and not plate.lower().count("studiorecords")
                            and os.path.isfile(plate),
                "notes": " | ".join(
                    v for v in (self._cell(row, colmap, c) for c in NOTE_COLS) if v),
            }
            m = self.group_rx.search(job) if (self.group_rx and job) else None
            item["group"] = m.group(1) if m and m.groups() else ""
            with self.lock:
                item["run"] = self.progress.get(job, {})
            out.append(item)
        return out

    @staticmethod
    def _cell(row, colmap, key):
        i = colmap.get(key)
        return (row[i] if i is not None and i < len(row) else "").strip()

    def plate_for(self, job_id):
        _, rows, colmap = self.read()
        for row in rows:
            if self._cell(row, colmap, eng.COL_JOB_ID) == job_id:
                return self._cell(row, colmap, eng.COL_PLATE)
        return None

    @staticmethod
    def _ensure_cols(header, rows, colmap, cols):
        for col in cols:
            if col not in colmap:        # append at END, never reorder
                header.append(col)
                colmap[col] = len(header) - 1
                for r in rows:
                    r.append("")

    @staticmethod
    def _apply(row, colmap, values):
        """values: {engine col name: cell string} — None means leave alone."""
        for col, val in values.items():
            if val is not None:
                row[colmap[col]] = val

    def save_row(self, job_id, values):
        """Re-read, patch ONE row's recipe cells, atomic write (engine rules)."""
        header, rows, colmap = self.read()
        self._ensure_cols(header, rows, colmap,
                          [c for c, v in values.items() if v is not None])
        for row in rows:
            if self._cell(row, colmap, eng.COL_JOB_ID) == job_id:
                self._apply(row, colmap, values)
                eng.write_csv_atomic(self.csv_path, header, rows)
                return True
        return False

    def save_bulk(self, values, pattern=None, job_ids=None):
        """Paste one recipe (trim window / fps / res) onto many rows — matched
        either by an explicit job_ids list (UI checkboxes) or a case-insensitive
        regex on job_id (scripting). Same-take-variation workflow: mark one
        clip, apply to its siblings. Returns the list of updated job_ids."""
        rx = re.compile(pattern, re.IGNORECASE) if pattern else None
        wanted = set(job_ids) if job_ids else None
        header, rows, colmap = self.read()
        self._ensure_cols(header, rows, colmap,
                          [c for c, v in values.items() if v is not None])
        updated = []
        for row in rows:
            job_id = self._cell(row, colmap, eng.COL_JOB_ID)
            if not job_id:
                continue
            if (wanted is not None and job_id in wanted) or (rx and rx.search(job_id)):
                self._apply(row, colmap, values)
                updated.append(job_id)
        if updated:
            eng.write_csv_atomic(self.csv_path, header, rows)
        return updated

    def duplicate_rows(self, job_ids):
        """'New beat' duplication: copy each row with a fresh job_id suffix
        (_b2, _b3, ...), cleared trims and proxy_file. Appends at the END —
        existing rows never move. Returns the new job_ids."""
        header, rows, colmap = self.read()
        self._ensure_cols(header, rows, colmap,
                          [eng.COL_TRIM_IN, eng.COL_TRIM_OUT, eng.COL_PROXY])
        existing = {self._cell(r, colmap, eng.COL_JOB_ID) for r in rows}
        by_id = {self._cell(r, colmap, eng.COL_JOB_ID): r for r in rows}
        created = []
        for job in job_ids:
            row = by_id.get(job)
            if row is None:
                continue
            n = 2
            while f"{job}_b{n}" in existing:
                n += 1
            new_id = f"{job}_b{n}"
            new_row = list(row) + [""] * (len(header) - len(row))
            new_row[colmap[eng.COL_JOB_ID]] = new_id
            for col in (eng.COL_TRIM_IN, eng.COL_TRIM_OUT, eng.COL_PROXY):
                new_row[colmap[col]] = ""
            rows.append(new_row)
            existing.add(new_id)
            created.append(new_id)
        if created:
            eng.write_csv_atomic(self.csv_path, header, rows)
        return created

    def add_row(self, plate_path):
        """Add one video by absolute path. job_id = sanitized filename stem,
        uniquified. Recipe cells left blank — set them in the UI."""
        plate_path = os.path.abspath(plate_path.strip().strip('"'))
        if "studiorecords" in plate_path.lower():
            raise ValueError("guarded path (StudioRecords)")
        if not os.path.isfile(plate_path):
            raise ValueError(f"file not found: {plate_path}")
        if os.path.splitext(plate_path)[1].lower() not in VIDEO_EXTS | eng.IMAGE_EXTS:
            raise ValueError("not a known video/image extension")
        header, rows, colmap = self.read()
        stem = re.sub(r'[\\/:*?"<>|\s]+', "_",
                      os.path.splitext(os.path.basename(plate_path))[0]).strip("_")
        existing = {self._cell(r, colmap, eng.COL_JOB_ID) for r in rows}
        plates = {os.path.normcase(os.path.abspath(self._cell(r, colmap, eng.COL_PLATE)))
                  for r in rows if self._cell(r, colmap, eng.COL_PLATE)}
        if os.path.normcase(plate_path) in plates:
            raise ValueError("that file is already a row in this CSV")
        job_id, n = stem, 2
        while job_id in existing:
            job_id, n = f"{stem}_{n}", n + 1
        new_row = [""] * len(header)
        new_row[colmap[eng.COL_JOB_ID]] = job_id
        new_row[colmap[eng.COL_PLATE]] = plate_path
        rows.append(new_row)
        eng.write_csv_atomic(self.csv_path, header, rows)
        return job_id

    def remove_rows(self, job_ids):
        """Drop rows from the CSV (a snapshot is taken by the handler first).
        Proxies already on disk are untouched — the orphan tool finds them."""
        wanted = set(job_ids)
        header, rows, colmap = self.read()
        kept = [r for r in rows
                if self._cell(r, colmap, eng.COL_JOB_ID) not in wanted]
        removed = len(rows) - len(kept)
        if removed:
            eng.write_csv_atomic(self.csv_path, header, kept)
        return removed

    def snapshot(self):
        stem = os.path.splitext(os.path.basename(self.csv_path))[0]
        snap_dir = os.path.join(os.path.dirname(self.csv_path),
                                f"{stem}_snapshots")
        os.makedirs(snap_dir, exist_ok=True)
        dest = os.path.join(
            snap_dir, f"{stem}_{time.strftime('%Y-%m-%d_%H%M%S')}.csv")
        shutil.copy2(self.csv_path, dest)
        return dest

    # ---- processing ------------------------------------------------------- #

    def start_processing(self, job_ids, proxy_dir=None):
        out_dir = os.path.abspath(proxy_dir) if proxy_dir else self.proxy_dir
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.proxy_dir = out_dir   # remember the operator's choice
            self.progress = {j: {"status": "queued", "detail": ""}
                             for j in (job_ids or [])}

        def cb(job_id, status, detail):
            with self.lock:
                self.progress[job_id] = {"status": status, "detail": detail}

        def cb_pct(job_id, frac):
            with self.lock:
                self.progress[job_id] = {"status": "encoding",
                                         "detail": f"{frac * 100:.0f}%"}

        def run():
            try:
                eng.process_csv(self.csv_path, proxy_dir=out_dir,
                                only_ids=job_ids, crf=self.crf, progress=cb,
                                encode_progress=cb_pct)
            except Exception as e:  # surface run-level failures to the UI
                with self.lock:
                    self.progress["__run__"] = {"status": "run-error",
                                                "detail": str(e)}
            finally:
                with self.lock:
                    self.running = False

        threading.Thread(target=run, daemon=True).start()
        return True


# --------------------------------------------------------------------------- #
# handlers
# --------------------------------------------------------------------------- #

def make_app(station):
    routes = web.RouteTableDef()

    @routes.get("/")
    async def index(_req):
        return web.Response(text=PAGE, content_type="text/html")

    @routes.get("/api/worklist")
    async def worklist(_req):
        items = await asyncio.get_event_loop().run_in_executor(
            None, station.worklist)
        with station.lock:
            running = station.running
        return web.json_response({
            "csv": station.csv_path, "proxy_dir": station.proxy_dir,
            "version": eng.__version__, "running": running, "rows": items})

    @routes.get("/media/{job_id}")
    async def media(req):
        plate = await asyncio.get_event_loop().run_in_executor(
            None, station.plate_for, req.match_info["job_id"])
        if not plate:
            raise web.HTTPNotFound(text="unknown job_id")
        if "studiorecords" in plate.lower():
            raise web.HTTPForbidden(text="guarded path")
        if not os.path.isfile(plate):
            raise web.HTTPNotFound(text="plate file missing")
        return web.FileResponse(plate)   # aiohttp FileResponse speaks Range

    def _checked_recipe(body):
        """Shared validation for the row recipe. Returns an engine-column ->
        cell-string dict; a key absent from the request stays None (untouched).
        Trims: both-blank = clear marks; otherwise the window must be sane.
        fps: blank clears; else a positive number. res: blank clears; else any
        form parse_res_spec accepts (720p / WxH / seedance)."""
        values = {eng.COL_TRIM_IN: None, eng.COL_TRIM_OUT: None,
                  eng.COL_FPS: None, eng.COL_RES: None}
        if "trim_in_s" in body or "trim_out_s" in body:
            tin, tout = str(body.get("trim_in_s", "")).strip(), \
                str(body.get("trim_out_s", "")).strip()
            if tin or tout:
                try:
                    fi, fo = float(tin), float(tout)
                except ValueError:
                    raise web.HTTPBadRequest(
                        text="trims must both be numbers (or both blank)")
                if fi < 0 or fo <= fi:
                    raise web.HTTPBadRequest(text="need 0 <= in < out")
                tin, tout = eng.fmt_s(fi), eng.fmt_s(fo)
            values[eng.COL_TRIM_IN], values[eng.COL_TRIM_OUT] = tin, tout
        if "proxy_fps" in body:
            fps = str(body.get("proxy_fps", "")).strip()
            if fps:
                try:
                    if float(fps) <= 0:
                        raise ValueError
                except ValueError:
                    raise web.HTTPBadRequest(text=f"bad proxy_fps {fps!r}")
            values[eng.COL_FPS] = fps
        if "proxy_res" in body:
            res = str(body.get("proxy_res", "")).strip()
            if res:
                try:
                    eng.parse_res_spec(res)
                except ValueError as e:
                    raise web.HTTPBadRequest(text=str(e))
            values[eng.COL_RES] = res
        return values

    def _reject_if_running():
        with station.lock:
            if station.running:
                raise web.HTTPConflict(text="processing run owns the CSV; wait")

    @routes.post("/api/save")
    async def save(req):
        _reject_if_running()
        body = await req.json()
        job_id = body.get("job_id") or ""
        values = _checked_recipe(body)
        found = await asyncio.get_event_loop().run_in_executor(
            None, station.locked, station.save_row, job_id, values)
        if not found:
            raise web.HTTPNotFound(text="unknown job_id")
        return web.json_response({"ok": True})

    @routes.post("/api/save_bulk")
    async def save_bulk(req):
        _reject_if_running()
        body = await req.json()
        pattern = (body.get("pattern") or "").strip() or None
        job_ids = body.get("job_ids") or None
        if not pattern and not job_ids:
            raise web.HTTPBadRequest(text="pattern or job_ids is required")
        if pattern:
            try:
                re.compile(pattern)
            except re.error as e:
                raise web.HTTPBadRequest(text=f"bad regex: {e}")
        values = _checked_recipe(body)
        updated = await asyncio.get_event_loop().run_in_executor(
            None, lambda: station.locked(station.save_bulk, values,
                                         pattern=pattern, job_ids=job_ids))
        if not updated:
            raise web.HTTPNotFound(text="no job_id matched")
        return web.json_response({"ok": True, "updated": updated})

    @routes.post("/api/process")
    async def process(req):
        body = await req.json() if req.can_read_body else {}
        job_ids = body.get("job_ids") or None
        proxy_dir = (body.get("proxy_dir") or "").strip() or None
        if proxy_dir and eng._is_guarded_write(proxy_dir):
            raise web.HTTPBadRequest(
                text="that output folder is read-only (Organized/StudioRecords)")
        if not station.start_processing(job_ids, proxy_dir=proxy_dir):
            raise web.HTTPConflict(text="a processing run is already active")
        return web.json_response({"ok": True})

    @routes.post("/api/snapshot")
    async def snapshot(_req):
        """Timestamped checkpoint of the CSV into <stem>_snapshots\\ — a frozen
        record of the trim/recipe state that later edits can't touch. Reload
        one by launching the station (or the engine) with --csv <snapshot>."""
        dest = await asyncio.get_event_loop().run_in_executor(
            None, station.locked, station.snapshot)
        return web.json_response({"ok": True, "path": dest})

    @routes.post("/api/preflight")
    async def preflight(req):
        """Engine dry-run: validate everything (sources, windows, recipes,
        collisions, Seedance compliance), encode nothing, touch nothing."""
        body = await req.json() if req.can_read_body else {}
        job_ids = body.get("job_ids") or None
        proxy_dir = (body.get("proxy_dir") or "").strip() or station.proxy_dir
        try:
            report = await asyncio.get_event_loop().run_in_executor(
                None, lambda: eng.process_csv(station.csv_path,
                                              proxy_dir=proxy_dir,
                                              only_ids=job_ids, dry_run=True))
        except RuntimeError as e:
            raise web.HTTPBadRequest(text=str(e))
        return web.json_response({"ok": True, "rows": report})

    @routes.post("/api/duplicate")
    async def duplicate(req):
        _reject_if_running()
        body = await req.json()
        job_ids = body.get("job_ids") or []
        if not job_ids:
            raise web.HTTPBadRequest(text="job_ids is required")
        created = await asyncio.get_event_loop().run_in_executor(
            None, station.locked, station.duplicate_rows, job_ids)
        if not created:
            raise web.HTTPNotFound(text="no matching job_ids")
        return web.json_response({"ok": True, "created": created})

    @routes.post("/api/add_row")
    async def add_row(req):
        _reject_if_running()
        body = await req.json()
        path = (body.get("plate_file") or "").strip()
        if not path:
            raise web.HTTPBadRequest(text="plate_file is required")
        try:
            job_id = await asyncio.get_event_loop().run_in_executor(
                None, station.locked, station.add_row, path)
        except ValueError as e:
            raise web.HTTPBadRequest(text=str(e))
        return web.json_response({"ok": True, "job_id": job_id})

    @routes.post("/api/remove_rows")
    async def remove_rows(req):
        _reject_if_running()
        body = await req.json()
        job_ids = body.get("job_ids") or []
        if not job_ids:
            raise web.HTTPBadRequest(text="job_ids is required")
        # auto-snapshot first: row removal is the one destructive CSV op.
        # single locked unit so nothing interleaves between snapshot + remove
        def snap_and_remove():
            return station.snapshot(), station.remove_rows(job_ids)
        snap, removed = await asyncio.get_event_loop().run_in_executor(
            None, station.locked, snap_and_remove)
        return web.json_response({"ok": True, "removed": removed,
                                  "snapshot": snap})

    @routes.get("/api/progress")
    async def progress(_req):
        with station.lock:
            return web.json_response({"running": station.running,
                                      "rows": dict(station.progress)})

    async def _ctrl_c_heartbeat(app):
        # Windows: an idle selector loop blocks in select() and never delivers
        # KeyboardInterrupt. A no-op tick keeps it waking so Ctrl+C lands.
        async def tick():
            while True:
                await asyncio.sleep(0.5)
        task = asyncio.get_event_loop().create_task(tick())
        yield
        task.cancel()

    app = web.Application()
    app.add_routes(routes)
    if sys.platform == "win32":
        app.cleanup_ctx.append(_ctrl_c_heartbeat)
    return app


# --------------------------------------------------------------------------- #
# page (embedded — no build step, no CDN)
# --------------------------------------------------------------------------- #

PAGE = r"""<!doctype html>
<html><head><meta charset="utf-8"><title>Proxy Trim Station</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin:0; font:13px/1.45 system-ui,Segoe UI,sans-serif;
         background:#16181d; color:#d5d9e0; display:flex; height:100vh; }
  #list { width:44%; min-width:420px; overflow-y:auto; border-right:1px solid #2a2e37; }
  #list h1 { font-size:14px; margin:10px 12px 2px; }
  #csvpath { font-size:11px; color:#8b93a3; margin:0 12px 4px; word-break:break-all; }
  #stats { font-size:12px; margin:0 12px 8px; color:#8b93a3; }
  #stats b { color:#6fd18a; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th, td { padding:4px 8px; text-align:left; border-bottom:1px solid #232730;
           white-space:nowrap; overflow:hidden; text-overflow:ellipsis; max-width:200px; }
  th { color:#8b93a3; font-weight:600; position:sticky; top:0; background:#16181d; }
  tr.row { cursor:pointer; }
  tr.row:hover { background:#1e222b; }
  tr.sel { background:#243044 !important; }
  tr.dead { opacity:.45; cursor:default; }
  .st-ok { color:#6fd18a; } .st-err { color:#ef7b7b; } .st-run { color:#e8c46a; }
  #main { flex:1; display:flex; flex-direction:column; padding:14px 16px; gap:10px;
          overflow-y:auto; }
  video { width:100%; max-height:56vh; background:#000; border-radius:6px; outline:none; }
  #marks { display:flex; gap:18px; align-items:baseline; flex-wrap:wrap; }
  #marks b { font-size:16px; font-variant-numeric:tabular-nums; }
  .k { color:#8b93a3; font-size:11px; }
  button { background:#2d3644; color:#d5d9e0; border:1px solid #3c4657;
           border-radius:5px; padding:6px 14px; cursor:pointer; font-size:13px; }
  button:hover { background:#39455a; }
  button.primary { background:#2f5130; border-color:#3f6b41; }
  button:disabled { opacity:.4; cursor:default; }
  #bar, #bar2 { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  #extsec, .boxy { background:#1e222b; color:#d5d9e0; border:1px solid #3c4657;
            border-radius:5px; padding:6px 8px; font-size:13px; width:56px;
            text-align:right; }
  .boxy { text-align:left; }
  #outdir { background:#1e222b; color:#d5d9e0; border:1px solid #3c4657;
            border-radius:5px; padding:6px 8px; font-size:12px; flex:1;
            min-width:260px; }
  input[type=checkbox] { accent-color:#6fa3e0; cursor:pointer; }
  .grp { display:flex; gap:0; align-items:center; }
  .grp button { border-radius:0 5px 5px 0; }
  .grp input { border-radius:5px 0 0 5px; border-right:none; }
  #status { color:#8b93a3; min-height:1.4em; }
  #help { color:#616a7a; font-size:11px; }
  #seek { position:relative; height:10px; background:#232730; border-radius:5px;
          margin-top:-4px; }
  #seekwin { position:absolute; top:0; bottom:0; background:#3d5f8a66;
             border-left:2px solid #6fa3e0; border-right:2px solid #6fa3e0; }
</style></head><body>
<div id="list">
  <h1>Proxy Trim Station</h1>
  <p id="csvpath"></p>
  <p id="stats"></p>
  <input id="filt" class="boxy" spellcheck="false" placeholder="filter rows… (e.g. 1.1b)"
         style="width:calc(100% - 24px);margin:0 12px 4px;text-align:left"
         title="show only rows whose job_id or filename contains this (case-insensitive); the select-all checkbox then applies to visible rows only">
  <div style="display:flex;gap:6px;margin:0 12px 8px">
    <input id="addpath" class="boxy" spellcheck="false" style="flex:1;text-align:left"
           placeholder='add video by path (Explorer: Shift+right-click → "Copy as path")'
           title="absolute path of a video/image to add as a new CSV row; job_id derives from the filename">
    <button id="badd" title="append a new row for this file">+ Add</button>
    <button id="bremove" title="remove the ticked rows from the CSV (auto-snapshot first; proxies on disk stay put — the orphan tool finds them)">− Remove</button>
  </div>
  <table><thead><tr>
    <th><input type="checkbox" id="selall" title="select all"></th>
    <th title="take group (from --group-pattern): channel count, ⚠ = inconsistent recipes within the group; click to tick/untick the whole group">grp</th>
    <th>job_id</th><th>take</th><th>in</th><th>out</th><th>fps</th><th>res</th>
    <th>proxy</th><th>run</th>
  </tr></thead><tbody id="rows"></tbody></table>
</div>
<div id="main">
  <video id="v" controls preload="metadata"></video>
  <div id="seek"><div id="seekwin"></div></div>
  <div id="marks">
    <span><span class="k">IN</span> <b id="min">–</b></span>
    <span><span class="k">OUT</span> <b id="mout">–</b></span>
    <span><span class="k">TRIMMED</span> <b id="mdur">–</b></span>
    <span><span class="k">PLAYHEAD</span> <b id="mcur">0.00</b></span>
  </div>
  <div id="bar2">
    <button id="bround" title="snap IN/OUT to whole seconds">Round to seconds (R)</button>
    <span class="grp">
      <input id="extsec" type="number" value="10" min="1" step="0.5">
      <button id="bext" title="set OUT = IN + this many seconds">OUT = IN + s (E)</button>
    </span>
    <span class="k" style="margin-left:10px">WRITE</span>
    <label class="k" title="include the IN/OUT window when saving/applying"><input type="checkbox" id="wtrim" checked> trims</label>
    <label class="k" title="include the FPS field when saving/applying"><input type="checkbox" id="wfps" checked> fps</label>
    <label class="k" title="include the RES field when saving/applying"><input type="checkbox" id="wres" checked> res</label>
    <span class="k" style="margin-left:10px">FPS</span>
    <input id="pfps" type="number" min="1" step="1" style="width:56px"
           class="boxy" title="proxy_fps for this row — Seedance accepts 24-60; blank = no retime">
    <span class="k">RES</span>
    <select id="pres" class="boxy" style="width:140px;text-align:left"
            title="resize-to-format for this row: picks the best-suitable dims for the target (AR kept; upscales only to API floors); blank = no resize">
      <option value="">(no resize)</option>
      <option value="seedance720p">seedance 720p ★</option>
      <option value="seedance1080p">seedance 1080p</option>
      <option value="seedance">seedance fit</option>
      <option value="wan480p">wan 480p</option>
      <option value="wan720p">wan 720p</option>
      <option value="__custom">custom…</option>
    </select>
    <input id="presc" class="boxy" style="width:90px;display:none"
           spellcheck="false" placeholder="720p|WxH"
           title="manual proxy_res: 720p (height) or 1280x720 (exact dims)">
  </div>
  <div id="bar2">
    <span class="k">OUTPUT&nbsp;FOLDER</span>
    <input id="outdir" spellcheck="false"
           title="where processed proxies land; a per-row proxy_dir CSV column overrides this">
    <span id="dirwarn" style="color:#e8c46a;font-size:11px;display:none"></span>
  </div>
  <div id="bar">
    <button id="bsave" class="primary">Save trims (S)</button>
    <button id="bprev">Preview window (P)</button>
    <button id="bclear">Clear marks</button>
    <button id="bapplysel">Apply to selected</button>
    <button id="bapplyvis" title="apply the armed recipe fields to the rows currently shown by the filter box — independent of checkbox selection">Apply to visible</button>
    <button id="bdup" title="copy the ticked rows as fresh rows (_b2 suffix, cleared marks) — for a second action beat in the same take">Dup as new beat</button>
    <button id="bpre" title="validate everything (sources, windows, recipes, collisions, Seedance compliance) WITHOUT encoding — results land in the run column">Preflight</button>
    <button id="bprocsel">Process selected</button>
    <button id="bprocall">Process ALL rows</button>
    <button id="bsnap" title="save a timestamped read-only copy of the CSV (trims/recipes/proxy pointers) into <csv>_snapshots\">Snapshot CSV</button>
  </div>
  <div id="status"></div>
  <div id="help">I / O = mark in/out at playhead · ← → = step frame ·
    shift+← → = 1s · space = play/pause · R = round marks to whole seconds ·
    E = OUT = IN + x · WRITE boxes arm which fields Save/Apply touch (e.g.
    untick trims to change res without disturbing saved windows) ·
    Apply to selected = ticked rows; Apply to visible = rows shown by the
    filter (selection untouched — trim a sub-group while keeping your
    processing set ticked) · Process selected/ALL encodes what's saved in
    the CSV</div>
</div>
<script>
"use strict";
const $ = id => document.getElementById(id);
const v = $("v");
let rows = [], sel = null, tin = null, tout = null, previewing = false;
let running = false, pollTimer = null;
const picked = new Set();   // job_ids ticked in the worklist
const FRAME = 1/59.94;

const fmt = t => t == null ? "–" : t.toFixed(2);

let toolVersion = "";
async function refresh() {
  const d = await (await fetch("/api/worklist")).json();
  rows = d.rows; running = d.running; toolVersion = d.version || "";
  $("csvpath").textContent = d.csv;
  const od = $("outdir");
  if (!od.value && document.activeElement !== od) {
    // sticky per-CSV: last folder the operator processed with wins over the default
    od.value = localStorage.getItem("nv_outdir:" + d.csv) || d.proxy_dir;
  }
  const routed = rows.filter(r => r.proxy_dir).length;
  const dw = $("dirwarn");
  dw.style.display = routed ? "" : "none";
  dw.textContent = routed
    ? "⚠ " + routed + " row(s) carry their own proxy_dir — this field is ignored for them"
    : "";
  renderRows();
}
function groupStats() {
  // group -> {n, consistent} over ALL rows (not just visible)
  const g = {};
  for (const r of rows) {
    if (!r.group) continue;
    const recipe = [r.trim_in_s, r.trim_out_s, r.proxy_fps, r.proxy_res].join("|");
    if (!g[r.group]) g[r.group] = { n: 0, recipes: new Set() };
    g[r.group].n++; g[r.group].recipes.add(recipe);
  }
  return g;
}
function renderRows() {
  const tb = $("rows"); tb.innerHTML = "";
  const needle = $("filt").value.trim().toLowerCase();
  const groups = groupStats();
  for (const r of rows) {
    if (needle && !r.job_id.toLowerCase().includes(needle) &&
        !r.plate_name.toLowerCase().includes(needle)) continue;
    const tr = document.createElement("tr");
    tr.className = "row" + (r.playable ? "" : " dead") +
                   (sel && sel.job_id === r.job_id ? " sel" : "");
    const st = r.run.status || "";
    const stTxt = st === "encoding" ? (r.run.detail || "…") : st;
    const cls = st === "ok" ? "st-ok" :
                ["queued", "would-encode", "encoding", ""].includes(st) ? "st-run" :
                st === "skipped" ? "" : "st-err";
    const tdc = document.createElement("td");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = picked.has(r.job_id);
    cb.onclick = e => {
      e.stopPropagation();
      cb.checked ? picked.add(r.job_id) : picked.delete(r.job_id);
      paintSelCount();
    };
    tdc.appendChild(cb); tr.appendChild(tdc);
    const tdg = document.createElement("td");
    if (r.group && groups[r.group]) {
      const gi = groups[r.group];
      const warn = gi.recipes.size > 1;
      tdg.textContent = gi.n + (warn ? "⚠" : "");
      tdg.className = warn ? "st-err" : "st-ok";
      tdg.style.cursor = "pointer";
      tdg.title = r.group + ": " + gi.n + " row(s)" +
                  (warn ? " — recipes DIFFER within this group" : " — recipes match") +
                  "; click to tick/untick the whole group";
      tdg.onclick = e => {
        e.stopPropagation();
        const members = rows.filter(x => x.group === r.group && x.playable)
                            .map(x => x.job_id);
        const allOn = members.every(j => picked.has(j));
        for (const j of members) allOn ? picked.delete(j) : picked.add(j);
        renderRows();
      };
    }
    tr.appendChild(tdg);
    for (const [txt, klass] of [[r.job_id,""],[r.plate_name,""],
        [r.trim_in_s,""],[r.trim_out_s,""],[r.proxy_fps,""],[r.proxy_res,""],
        [r.proxy_file ? "✓" : "",""],[stTxt, cls]]) {
      const td = document.createElement("td");
      td.textContent = txt; if (klass) td.className = klass;
      if (st && klass) td.title = r.run.detail || "";
      tr.appendChild(td);
    }
    if (r.playable) tr.onclick = () => select(r.job_id);
    tb.appendChild(tr);
  }
  paintSelCount();
  const marked = rows.filter(r => r.trim_in_s !== "" || r.trim_out_s !== "").length;
  const proxied = rows.filter(r => r.proxy_file).length;
  const shown = tb.children.length;
  const gcount = Object.keys(groups).length;
  $("stats").innerHTML =
    "<b>" + proxied + "</b>/" + rows.length + " proxied · " +
    marked + " marked" +
    (gcount ? " · " + gcount + " groups" : "") +
    (shown !== rows.length ? " · showing " + shown : "") +
    (running ? " · <b>processing…</b>" : "") +
    (toolVersion ? " · v" + toolVersion : "");
  if (running && !pollTimer) startPoll();
}

function paintSelCount() {
  $("bapplysel").textContent = picked.size
    ? `Apply to selected (${picked.size})` : "Apply to selected";
  $("bprocsel").textContent = picked.size
    ? `Process selected (${picked.size})` : "Process selected";
  const nvis = $("filt").value.trim()
    ? visibleRows().filter(r => r.playable).length : 0;
  $("bapplyvis").textContent = nvis
    ? `Apply to visible (${nvis})` : "Apply to visible";
  $("bapplyvis").disabled = !nvis;
}

function setResUI(value) {
  const sel = $("pres"), custom = $("presc");
  const known = [...sel.options].some(o => o.value === value && value !== "__custom");
  if (known) { sel.value = value; custom.style.display = "none"; custom.value = ""; }
  else { sel.value = "__custom"; custom.style.display = ""; custom.value = value; }
  if (!value) { sel.value = ""; custom.style.display = "none"; custom.value = ""; }
}
function resValue() {
  return $("pres").value === "__custom" ? $("presc").value.trim() : $("pres").value;
}
function select(jobId) {
  const r = rows.find(x => x.job_id === jobId);
  if (!r) return;
  sel = r; previewing = false;
  tin  = r.trim_in_s  !== "" ? parseFloat(r.trim_in_s)  : null;
  tout = r.trim_out_s !== "" ? parseFloat(r.trim_out_s) : null;
  $("pfps").value = r.proxy_fps;
  setResUI(r.proxy_res);
  v.src = "/media/" + encodeURIComponent(jobId);
  v.load();
  paint(); refreshTableSel();
}
function refreshTableSel() {
  document.querySelectorAll("#rows tr").forEach((tr, i) =>
    tr.classList.toggle("sel", sel && rows[i] && rows[i].job_id === sel.job_id));
}
function paint() {
  $("min").textContent = fmt(tin); $("mout").textContent = fmt(tout);
  $("mdur").textContent = (tin != null && tout != null && tout > tin)
    ? (tout - tin).toFixed(2) + "s" : "–";
  const w = $("seekwin"), dur = v.duration || 0;
  if (dur && tin != null && tout != null) {
    w.style.left = (100 * tin / dur) + "%";
    w.style.width = (100 * Math.max(0, tout - tin) / dur) + "%";
    w.style.display = "block";
  } else w.style.display = "none";
}
function say(msg, err) {
  $("status").textContent = msg;
  $("status").style.color = err ? "#ef7b7b" : "#8b93a3";
}

v.addEventListener("timeupdate", () => {
  $("mcur").textContent = v.currentTime.toFixed(2);
  if (previewing && tout != null && v.currentTime >= tout) {
    v.pause(); previewing = false;
  }
});
v.addEventListener("loadedmetadata", paint);
$("seek").onclick = e => {
  if (!v.duration) return;
  const r = $("seek").getBoundingClientRect();
  v.currentTime = v.duration * (e.clientX - r.left) / r.width;
};

document.addEventListener("keydown", e => {
  if (!sel || e.target.tagName === "INPUT") return;
  const k = e.key.toLowerCase();
  if (k === "i") { tin = v.currentTime; if (tout != null && tout <= tin) tout = null; paint(); }
  else if (k === "o") { tout = v.currentTime; if (tin != null && tin >= tout) tin = null; paint(); }
  else if (k === "arrowleft" || k === "arrowright") {
    e.preventDefault(); v.pause(); previewing = false;
    const step = (e.shiftKey ? 1.0 : FRAME) * (k === "arrowleft" ? -1 : 1);
    v.currentTime = Math.max(0, Math.min(v.duration || 1e9, v.currentTime + step));
  }
  else if (k === " ") { e.preventDefault(); v.paused ? v.play() : v.pause(); previewing = false; }
  else if (k === "p") preview();
  else if (k === "s") save();
  else if (k === "r") roundMarks();
  else if (k === "e") extendOut();
});

function roundMarks() {
  if (tin == null && tout == null) return say("no marks to round", true);
  if (tin != null) tin = Math.max(0, Math.round(tin));
  if (tout != null) {
    tout = Math.round(tout);
    if (v.duration) tout = Math.min(tout, v.duration);
    if (tin != null && tout <= tin) tout = tin + 1;
  }
  paint(); say("rounded to whole seconds: in=" + fmt(tin) + " out=" + fmt(tout));
}
function extendOut() {
  if (tin == null) return say("mark IN first (I)", true);
  const x = parseFloat($("extsec").value);
  if (!(x > 0)) return say("extend seconds must be > 0", true);
  tout = tin + x;
  if (v.duration && tout > v.duration) {
    tout = v.duration;
    say("clip ends at " + fmt(v.duration) + "s — OUT clamped", true);
  } else say("OUT = IN + " + x + "s = " + fmt(tout));
  paint();
}

function preview() {
  if (tin == null || tout == null || tout <= tin) return say("mark IN and OUT first", true);
  previewing = true; v.currentTime = tin; v.play();
}
function recipeBody() {
  // only ARMED fields are sent — absent keys leave the CSV cells untouched
  const body = {};
  if ($("wtrim").checked) {
    body.trim_in_s = tin == null ? "" : tin;
    body.trim_out_s = tout == null ? "" : tout;
  }
  if ($("wfps").checked) body.proxy_fps = $("pfps").value.trim();
  if ($("wres").checked) body.proxy_res = resValue();
  return body;
}
function recipeText() {
  const parts = [];
  if ($("wtrim").checked) parts.push("in=" + fmt(tin) + " out=" + fmt(tout));
  if ($("wfps").checked) parts.push("fps=" + ($("pfps").value.trim() || "–"));
  if ($("wres").checked) parts.push("res=" + (resValue() || "–"));
  return parts.join(" ");
}
function armedOk(bulk) {
  if (!$("wtrim").checked && !$("wfps").checked && !$("wres").checked) {
    say("nothing armed — tick at least one WRITE box (trims/fps/res)", true);
    return false;
  }
  // bulk guard: don't mass-clear trims by applying null marks to many rows
  if (bulk && $("wtrim").checked && (tin == null || tout == null)) {
    say("mark IN and OUT first (or untick WRITE:trims to apply fps/res only)", true);
    return false;
  }
  return true;
}
async function save() {
  if (!sel) return;
  if (!armedOk(false)) return;
  const body = Object.assign({ job_id: sel.job_id }, recipeBody());
  const r = await fetch("/api/save", { method: "POST",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify(body) });
  if (!r.ok) return say("save failed: " + await r.text(), true);
  say("saved " + sel.job_id + "  " + recipeText());
  await refresh();
}
async function applyTo(jobIds, label) {
  if (!jobIds.length) return say("no target rows for " + label, true);
  if (!armedOk(true)) return;
  const r = await fetch("/api/save_bulk", { method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(Object.assign({ job_ids: jobIds }, recipeBody())) });
  if (!r.ok) return say("apply failed: " + await r.text(), true);
  const d = await r.json();
  say("applied " + recipeText() + " to " + d.updated.length +
      " " + label + " row(s): " + d.updated.join(", "));
  await refresh();
}
function applySelected() {
  if (!picked.size) return say("tick at least one row first", true);
  applyTo([...picked], "selected");
}
function applyVisible() {
  if (!$("filt").value.trim())
    return say("type a filter first — Apply to visible without a filter would hit every row", true);
  applyTo(visibleRows().filter(r => r.playable).map(r => r.job_id), "visible");
}
async function jpost(path, obj) {
  const r = await fetch(path, { method: "POST",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify(obj) });
  if (!r.ok) throw new Error(await r.text());
  return r.json();
}
async function preflight() {
  const body = picked.size ? { job_ids: [...picked] } : {};
  const od = $("outdir").value.trim();
  if (od) body.proxy_dir = od;
  say("preflighting" + (picked.size ? " " + picked.size + " selected" : " ALL") +
      " (no encoding)…");
  let d;
  try { d = await jpost("/api/preflight", body); }
  catch (e) { return say("preflight failed: " + e.message, true); }
  const counts = {};
  for (const e of d.rows) {
    counts[e.status] = (counts[e.status] || 0) + 1;
    const row = rows.find(x => x.job_id === e.job_id);
    if (row) row.run = { status: e.status, detail: e.detail };
  }
  renderRows();
  const bad = d.rows.filter(e => !["ok", "would-encode", "skipped"].includes(e.status));
  say("preflight: " + Object.entries(counts).map(([k, v]) => v + " " + k).join(", ") +
      (bad.length ? " — fix the red rows before processing" : " — all clear"),
      bad.length > 0);
}
async function dupBeat() {
  if (!picked.size) return say("tick the rows to duplicate first", true);
  let d;
  try { d = await jpost("/api/duplicate", { job_ids: [...picked] }); }
  catch (e) { return say("duplicate failed: " + e.message, true); }
  say("new beat rows: " + d.created.join(", ") + " — mark their windows and save");
  await refresh();
}
async function addRow() {
  const path = $("addpath").value.trim();
  if (!path) return say("paste a file path first", true);
  let d;
  try { d = await jpost("/api/add_row", { plate_file: path }); }
  catch (e) { return say("add failed: " + e.message, true); }
  $("addpath").value = "";
  say("added row " + d.job_id + " — set its recipe and mark trims");
  await refresh();
}
async function removeRows() {
  if (!picked.size) return say("tick the rows to remove first", true);
  if (!confirm("Remove " + picked.size + " row(s) from the CSV?\n" +
               "A snapshot is taken first; proxies on disk are untouched.")) return;
  let d;
  try { d = await jpost("/api/remove_rows", { job_ids: [...picked] }); }
  catch (e) { return say("remove failed: " + e.message, true); }
  picked.clear();
  say("removed " + d.removed + " row(s) — snapshot: " + d.snapshot);
  await refresh();
}
async function process(ids) {
  const body = ids ? { job_ids: ids } : {};
  const od = $("outdir").value.trim();
  if (od) {
    body.proxy_dir = od;
    localStorage.setItem("nv_outdir:" + $("csvpath").textContent, od);
  }
  const r = await fetch("/api/process", { method: "POST",
    headers: {"Content-Type": "application/json"}, body: JSON.stringify(body) });
  if (!r.ok) return say("process failed: " + await r.text(), true);
  say(ids ? "processing " + ids.length + " selected row(s)…"
          : "processing all rows…");
  startPoll();
}
function startPoll() {
  if (pollTimer) return;
  pollTimer = setInterval(async () => {
    const d = await (await fetch("/api/progress")).json();
    for (const r of rows) if (d.rows[r.job_id]) r.run = d.rows[r.job_id];
    if (!d.running) {
      clearInterval(pollTimer); pollTimer = null;
      if (d.rows.__run__) {
        say("run error: " + d.rows.__run__.detail, true);
      } else {
        const sts = Object.values(d.rows).map(x => x.status);
        const ok = sts.filter(s => s === "ok").length;
        const skip = sts.filter(s => s === "skipped").length;
        const bad = sts.length - ok - skip;
        say("processing done: " + ok + " ok" +
            (skip ? ", " + skip + " skipped" : "") +
            (bad ? ", " + bad + " FAILED — hover the run column for reasons" : ""),
            bad > 0);
      }
      await refresh();
    } else {
      await refresh();  // re-render statuses (cheap, local CSV)
    }
  }, 1000);
}

$("bsave").onclick = save;
$("bprev").onclick = preview;
$("bclear").onclick = () => { tin = tout = null; paint(); };
$("bround").onclick = roundMarks;
$("bext").onclick = extendOut;
$("pres").onchange = () => {
  $("presc").style.display = $("pres").value === "__custom" ? "" : "none";
  if ($("pres").value === "__custom") $("presc").focus();
};
$("bapplysel").onclick = applySelected;
$("bapplyvis").onclick = applyVisible;
$("bpre").onclick = preflight;
$("bdup").onclick = dupBeat;
$("badd").onclick = addRow;
$("bremove").onclick = removeRows;
$("addpath").addEventListener("keydown", e => { if (e.key === "Enter") addRow(); });
$("bprocsel").onclick = () =>
  picked.size ? process([...picked]) : say("tick at least one row first", true);
$("bprocall").onclick = () => process(null);
$("bsnap").onclick = async () => {
  const r = await fetch("/api/snapshot", { method: "POST" });
  if (!r.ok) return say("snapshot failed: " + await r.text(), true);
  say("snapshot saved: " + (await r.json()).path);
};
function visibleRows() {
  const needle = $("filt").value.trim().toLowerCase();
  return rows.filter(r => !needle || r.job_id.toLowerCase().includes(needle) ||
                          r.plate_name.toLowerCase().includes(needle));
}
$("selall").onclick = () => {
  const on = $("selall").checked;   // scoped to VISIBLE rows — filter first,
  for (const r of visibleRows())    // tick all, and hidden picks are kept
    if (r.playable) { on ? picked.add(r.job_id) : picked.delete(r.job_id); }
  refresh();
};
$("filt").oninput = () => refresh();
refresh();
</script></body></html>
"""


def main(argv=None):
    ap = argparse.ArgumentParser(description="Local trim-station UI for the "
                                             "proxy preprocess engine.")
    ap.add_argument("--csv", required=True, help="batch CSV path")
    ap.add_argument("--proxy-dir", default=None)
    ap.add_argument("--port", type=int, default=8177)
    ap.add_argument("--crf", type=int, default=eng.DEFAULT_CRF)
    ap.add_argument("--group-pattern", default=None,
                    help="regex on job_id; capture group 1 = take-group key "
                         '(e.g. "^(.+?_T\\d+)" groups the channel rows of one '
                         "take for the grp column / group-select)")
    args = ap.parse_args(argv)
    if args.group_pattern:
        try:
            re.compile(args.group_pattern)
        except re.error as e:
            print(f"bad --group-pattern: {e}", file=sys.stderr)
            return 1

    if not os.path.isfile(args.csv):
        print(f"CSV not found: {args.csv}", file=sys.stderr)
        return 1
    if sys.platform == "win32":
        # Proactor loop spews ConnectionResetError tracebacks every time the
        # browser aborts a Range request (i.e. every scrub). Selector loop
        # handles peer resets cleanly; we don't need proactor features here.
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    station = Station(args.csv, args.proxy_dir, args.crf,
                      group_pattern=args.group_pattern)
    print(f"Trim station on http://127.0.0.1:{args.port}/")
    print(f"  csv:       {station.csv_path}")
    print(f"  proxy dir: {station.proxy_dir}")
    web.run_app(make_app(station), host="127.0.0.1", port=args.port,
                print=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
