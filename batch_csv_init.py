"""CSV init — bootstrap a batch CSV from folder(s) of shoot takes.

Compiled: 2026-07-07 · Last updated: 2026-07-07
Companion to batch_preprocess_proxies.py / proxy_trim_station.py: scans folders
for video files (regex-filterable), and creates OR idempotently appends rows to
the batch CSV those tools ingest. One job only: folder -> worklist rows. It
never probes, never encodes, never touches source files.

Usage:
    python batch_csv_init.py --csv path\\to\\batch.csv --folder Z:\\...\\Organized
        [--folder more ...]      scan multiple folders into one CSV
        [--pattern REGEX]        case-insensitive match on the FILENAME.
                                 A capture group, if present, becomes job_id
                                 (e.g. "^(.+?)_cam\\d\\.mp4$"). Default: job_id
                                 = filename stem, sanitized.
        [--exclude REGEX]        case-insensitive match on the RELATIVE path
                                 (subfolder/filename, forward slashes) — skip
                                 whole subtrees or channels, e.g.
                                 "_extras/|MAIN-"
        [--mirror-dirs BASE]     fill each new row's proxy_dir with
                                 BASE\\<source subfolder>, so the proxy tree
                                 mirrors the source organization
        [--recursive]            descend into subfolders
        [--job-prefix s1_]       prefixed onto every derived job_id (use to
                                 disambiguate same-named takes across folders)
        [--proxy-fps 24] [--proxy-res 720p]   defaults written into new rows
                                 (pass "" to leave blank = no preprocessing yet)
        [--dry-run]              print the plan, write nothing

Behavior contract (matches the engine's ethos):
  * All-or-nothing: every new row is validated (unique job_id, no collision
    with existing rows) BEFORE anything is written. On any conflict the run
    errors loudly and the CSV is untouched.
  * Idempotent: a file already referenced by an existing row's plate_file is
    skipped — re-scanning after adding takes only appends the new ones.
  * Existing CSVs keep their header, column order, and rows verbatim; new rows
    fill only the columns this tool owns and leave everything else blank.
  * Anything under StudioRecords is never listed. Atomic write + .bak.
"""

import argparse
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import batch_preprocess_proxies as eng  # noqa: E402

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".mts", ".mxf"}

DEFAULT_HEADER = ["job_id", "prompt", "plate_file", "trim_in_s", "trim_out_s",
                  "proxy_fps", "proxy_res", "notes"]

_ILLEGAL = re.compile(r'[\\/:*?"<>|\s]+')


def sanitize_job_id(stem):
    return _ILLEGAL.sub("_", stem).strip("_")


def scan_folders(folders, pattern=None, recursive=False, exclude=None):
    """Yield (path, job_id_stem, rel_dir) for matching video files, sorted,
    deduped. rel_dir is the file's subfolder relative to its scanned root
    ('' at the root) — used by --mirror-dirs.

    pattern is matched case-insensitively against the FILENAME (basename);
    a capture group becomes the job_id stem. exclude is matched against the
    RELATIVE PATH (subfolder/filename, forward slashes) so whole subtrees can
    be skipped regardless of how their files are named (e.g. '_extras/').
    """
    rx = re.compile(pattern, re.IGNORECASE) if pattern else None
    rx_ex = re.compile(exclude, re.IGNORECASE) if exclude else None
    found = {}
    for folder in folders:
        folder = os.path.abspath(folder)
        if not os.path.isdir(folder):
            raise RuntimeError(f"not a folder: {folder}")
        if eng._is_guarded_read(folder):
            raise RuntimeError(f"guarded folder (StudioRecords): {folder}")
        walker = (os.walk(folder) if recursive
                  else [(folder, [], os.listdir(folder))])
        for root, _dirs, files in walker:
            if eng._is_guarded_read(root):
                continue
            for name in files:
                if os.path.splitext(name)[1].lower() not in VIDEO_EXTS:
                    continue
                path = os.path.abspath(os.path.join(root, name))
                rel = os.path.relpath(path, folder).replace(os.sep, "/")
                if rx_ex and rx_ex.search(rel):
                    continue
                m = rx.search(name) if rx else None
                if rx and not m:
                    continue
                stem = (m.group(1) if m and m.groups()
                        else os.path.splitext(name)[0])
                rel_dir = os.path.dirname(rel).replace("/", os.sep)
                found[os.path.normcase(path)] = (path, sanitize_job_id(stem),
                                                 rel_dir)
    return [found[k] for k in sorted(found)]


def init_csv(csv_path, folders, pattern=None, recursive=False, job_prefix="",
             proxy_fps="24", proxy_res="720p", dry_run=False, exclude=None,
             mirror_dirs=None):
    """Create/append rows for scanned files. Returns a plan dict:

    {added: [(job_id, path)], skipped: [(path, why)], csv_created: bool}
    mirror_dirs: base folder — each new row's `proxy_dir` is set to
    <base>\\<file's subfolder relative to its scanned root>, so the proxy tree
    reproduces the source organization (engine honors proxy_dir per row).
    Raises RuntimeError on any job_id conflict (all-or-nothing, CSV untouched).
    """
    csv_path = os.path.abspath(csv_path)
    if mirror_dirs:
        mirror_dirs = os.path.abspath(mirror_dirs)
        if eng._is_guarded_write(mirror_dirs):
            raise RuntimeError(f"--mirror-dirs base {mirror_dirs!r} is "
                               "read-only (Organized/StudioRecords)")
    matches = scan_folders(folders, pattern=pattern, recursive=recursive,
                           exclude=exclude)
    if not matches:
        raise RuntimeError("no video files matched — check --folder/--pattern")

    csv_exists = os.path.isfile(csv_path)
    if csv_exists:
        header, rows, colmap = eng.load_csv(csv_path)
        for col in (eng.COL_JOB_ID, eng.COL_PLATE):
            if col not in colmap:
                raise RuntimeError(f"existing CSV has no {col!r} column: {csv_path}")
    else:
        header = list(DEFAULT_HEADER)
        rows = []
        colmap = {eng.norm_header(h): i for i, h in enumerate(header)}

    # what the CSV already references (idempotent skip + collision detection)
    known_plates, known_jobs = {}, {}
    for row in rows:
        plate = eng._cell(row, colmap, eng.COL_PLATE)
        job = eng._cell(row, colmap, eng.COL_JOB_ID)
        if plate:
            known_plates[os.path.normcase(os.path.abspath(plate))] = job
        if job:
            known_jobs[job] = plate

    added, skipped, conflicts = [], [], []
    new_jobs, rel_dirs = {}, {}
    for path, stem, rel_dir in matches:
        job_id = f"{job_prefix}{stem}"
        key = os.path.normcase(path)
        if key in known_plates:
            skipped.append((path, f"already in CSV as job_id "
                                  f"{known_plates[key]!r}"))
            continue
        if job_id in known_jobs:
            conflicts.append(f"job_id {job_id!r} already used by plate "
                             f"{known_jobs[job_id]!r} — new file {path}")
            continue
        if job_id in new_jobs:
            conflicts.append(f"job_id {job_id!r} derived from BOTH "
                             f"{new_jobs[job_id]} and {path} — use "
                             f"--job-prefix or a capture-group --pattern")
            continue
        new_jobs[job_id] = path
        rel_dirs[job_id] = rel_dir
        added.append((job_id, path))

    if conflicts:
        raise RuntimeError("job_id conflicts, nothing written:\n  " +
                           "\n  ".join(conflicts))

    if added and not dry_run:
        fill = {eng.COL_JOB_ID: None, eng.COL_PLATE: None,
                eng.COL_FPS: proxy_fps, eng.COL_RES: proxy_res}
        if mirror_dirs and eng.COL_PROXY_DIR not in colmap:
            header.append(eng.COL_PROXY_DIR)   # append at END, never reorder
            colmap[eng.COL_PROXY_DIR] = len(header) - 1
            for r in rows:
                r.append("")
        for job_id, path in added:
            row = [""] * len(header)
            row[colmap[eng.COL_JOB_ID]] = job_id
            row[colmap[eng.COL_PLATE]] = path
            for col in (eng.COL_FPS, eng.COL_RES):
                if col in colmap and fill[col]:
                    row[colmap[col]] = fill[col]
            if mirror_dirs:
                row[colmap[eng.COL_PROXY_DIR]] = os.path.join(
                    mirror_dirs, rel_dirs[job_id]).rstrip("\\/")
            rows.append(row)
        eng.write_csv_atomic(csv_path, header, rows)

    return {"added": added, "skipped": skipped,
            "csv_created": not csv_exists and not dry_run}


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Bootstrap/append a batch CSV from folder(s) of takes.")
    ap.add_argument("--csv", required=True, help="batch CSV to create or append to")
    ap.add_argument("--folder", action="append", required=True,
                    help="folder to scan (repeatable)")
    ap.add_argument("--pattern", default=None,
                    help="case-insensitive regex on the filename; a capture "
                         "group becomes the job_id")
    ap.add_argument("--exclude", default=None,
                    help="case-insensitive regex on the RELATIVE path "
                         "(subfolder/filename); matches are skipped "
                         "(e.g. \"_extras/|MAIN-\")")
    ap.add_argument("--mirror-dirs", default=None, metavar="BASE",
                    help="fill each new row's proxy_dir with BASE\\<source "
                         "subfolder>, so proxies mirror the source tree")
    ap.add_argument("--recursive", action="store_true")
    ap.add_argument("--job-prefix", default="")
    ap.add_argument("--proxy-fps", default="24")
    ap.add_argument("--proxy-res", default="720p")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    try:
        plan = init_csv(args.csv, args.folder, pattern=args.pattern,
                        recursive=args.recursive, job_prefix=args.job_prefix,
                        proxy_fps=args.proxy_fps, proxy_res=args.proxy_res,
                        dry_run=args.dry_run, exclude=args.exclude,
                        mirror_dirs=args.mirror_dirs)
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    tag = "would add" if args.dry_run else "added"
    for job_id, path in plan["added"]:
        print(f"  {tag:<9} {job_id:<28} {path}")
    for path, why in plan["skipped"]:
        print(f"  skipped   {why}: {path}")
    print(f"\n{len(plan['added'])} {tag}, {len(plan['skipped'])} skipped"
          + (f" -> {os.path.abspath(args.csv)}"
             + (" (created)" if plan["csv_created"] else "")
             if not args.dry_run else " (dry-run, nothing written)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
