"""Offline tests for batch_csv_init.py — folder -> batch CSV bootstrap.

Scanning never probes video content, so fixtures are empty touch-files; only
the final engine-handoff check encodes a real synthetic clip.

Run: python tests/test_batch_csv_init.py
"""
import csv
import os
import shutil
import subprocess
import sys
import tempfile

_TOOLS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, _TOOLS)

import batch_csv_init as ini  # noqa: E402
import batch_preprocess_proxies as eng  # noqa: E402

_PASS = _FAIL = 0
_FAILURES = []


def check(name, cond, detail=""):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
    else:
        _FAIL += 1
        _FAILURES.append(f"{name}: {detail}")
        print(f"  FAIL {name}: {detail}")


WORK = tempfile.mkdtemp(prefix="csv_init_test_")


def touch(*parts):
    path = os.path.join(WORK, *parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb"):
        pass
    return path


def read_csv(path):
    with open(path, "r", encoding="utf-8", newline="") as f:
        return [r for r in csv.reader(f)]


# fixture folders
f1 = os.path.dirname(touch("shot1", "Organized", "1.1k-1_T2.mp4"))
touch("shot1", "Organized", "1.1k-1_T3.MOV")          # ext case-insensitive
touch("shot1", "Organized", "take with spaces.mp4")   # sanitization
touch("shot1", "Organized", "notes.txt")              # non-video ignored
touch("shot1", "Organized", "nested", "deep_T1.mp4")  # only with --recursive
f2 = os.path.dirname(touch("shot1_b", "Organized", "2.1k-1_T1.mp4"))
touch("shot1_b", "Organized", "1.1k-1_T2.mp4")        # same stem as f1 -> collision

# --------------------------------------------------------------------------- #
# 1. unit: sanitize + scan
# --------------------------------------------------------------------------- #
check("sanitize", ini.sanitize_job_id('a b\\c:d*e"f') == "a_b_c_d_e_f",
      ini.sanitize_job_id('a b\\c:d*e"f'))
names = [os.path.basename(p) for p, _, _ in ini.scan_folders([f1])]
check("scan finds videos", names == ["1.1k-1_T2.mp4", "1.1k-1_T3.MOV",
                                     "take with spaces.mp4"], str(names))
trips = ini.scan_folders([f1], recursive=True)
names = [os.path.basename(p) for p, _, _ in trips]
check("recursive finds nested", "deep_T1.mp4" in names, str(names))
rel = {os.path.basename(p): rd for p, _, rd in trips}
check("rel_dir root empty", rel["1.1k-1_T2.mp4"] == "", str(rel))
check("rel_dir nested", rel["deep_T1.mp4"] == "nested", str(rel))
pairs = ini.scan_folders([f1], pattern=r"T2")
check("pattern filters", [os.path.basename(p) for p, _, _ in pairs] ==
      ["1.1k-1_T2.mp4"], str(pairs))
pairs = ini.scan_folders([f1], pattern=r"^(1\.1k-1)_T\d\.")
check("capture group job_id", pairs and all(j == "1.1k-1" for _, j, _ in pairs),
      str(pairs))
names = [os.path.basename(p) for p, _, _ in
         ini.scan_folders([f1], recursive=True, exclude=r"nested/|spaces")]
check("exclude rel-path", "deep_T1.mp4" not in names
      and "take with spaces.mp4" not in names and "1.1k-1_T2.mp4" in names,
      str(names))
try:
    ini.scan_folders([os.path.join(WORK, "StudioRecords(Unorganized)")])
    check("guarded folder refused", False, "no exception")
except RuntimeError:
    check("guarded folder refused", True)

# --------------------------------------------------------------------------- #
# 2. fresh init
# --------------------------------------------------------------------------- #
csv1 = os.path.join(WORK, "batch.csv")
plan = ini.init_csv(csv1, [f1])
check("fresh created", plan["csv_created"] and os.path.isfile(csv1))
check("fresh count", len(plan["added"]) == 3, str(plan["added"]))
table = read_csv(csv1)
check("fresh header", table[0] == ini.DEFAULT_HEADER, str(table[0]))
by_job = {r[0]: r for r in table[1:]}
check("fresh job ids", set(by_job) == {"1.1k-1_T2", "1.1k-1_T3",
                                       "take_with_spaces"}, str(set(by_job)))
r = by_job["1.1k-1_T2"]
check("fresh plate abs", os.path.isabs(r[2]) and r[2].endswith("1.1k-1_T2.mp4"), r[2])
check("fresh defaults", r[5] == "24" and r[6] == "720p", str(r))
check("fresh blanks", r[1] == "" and r[3] == "" and r[4] == "" and r[7] == "", str(r))

# 3. idempotent re-run
plan = ini.init_csv(csv1, [f1])
check("rerun adds none", len(plan["added"]) == 0, str(plan["added"]))
check("rerun skips all", len(plan["skipped"]) == 3, str(plan["skipped"]))
check("rerun csv stable", read_csv(csv1) == table)

# 4. collision across folders -> loud error, CSV untouched
try:
    ini.init_csv(csv1, [f2])
    check("collision raises", False, "no exception")
except RuntimeError as e:
    check("collision raises", "1.1k-1_T2" in str(e), str(e))
check("collision csv untouched", read_csv(csv1) == table)

# 5. --job-prefix resolves it; appended rows preserve existing ones
plan = ini.init_csv(csv1, [f2], job_prefix="b_")
check("prefix adds both", sorted(j for j, _ in plan["added"]) ==
      ["b_1.1k-1_T2", "b_2.1k-1_T1"], str(plan["added"]))
table2 = read_csv(csv1)
check("prefix kept old rows", table2[:len(table)] == table)
check("prefix new rows appended", len(table2) == len(table) + 2)

# 6. append into a CSV with extra/reordered columns (batch-agent authored)
csv2 = os.path.join(WORK, "authored.csv")
with open(csv2, "w", encoding="utf-8", newline="") as f:
    w = csv.writer(f)
    w.writerow(["job_id", "seed", "prompt", "plate_file", "proxy_res", "owner"])
    w.writerow(["existing_row", "424242", "a prompt", "somewhere.mp4", "1080p", "derek"])
plan = ini.init_csv(csv2, [f2], job_prefix="b_", proxy_fps="", proxy_res="480p")
table = read_csv(csv2)
check("authored header untouched",
      table[0] == ["job_id", "seed", "prompt", "plate_file", "proxy_res", "owner"],
      str(table[0]))
check("authored row untouched",
      table[1] == ["existing_row", "424242", "a prompt", "somewhere.mp4",
                   "1080p", "derek"], str(table[1]))
new = {r[0]: r for r in table[2:]}
check("authored new rows", set(new) == {"b_1.1k-1_T2", "b_2.1k-1_T1"}, str(set(new)))
check("authored res col used", new["b_2.1k-1_T1"][4] == "480p", str(new))
check("authored unknown cols blank",
      new["b_2.1k-1_T1"][1] == "" and new["b_2.1k-1_T1"][5] == "", str(new))
check("authored bak kept", os.path.isfile(csv2 + ".bak"))

# 6b. --mirror-dirs fills per-row proxy_dir mirroring the source tree
csv_m = os.path.join(WORK, "mirror.csv")
base = os.path.join(WORK, "proxies_out")
plan = ini.init_csv(csv_m, [f1], recursive=True, mirror_dirs=base)
table = read_csv(csv_m)
check("mirror col appended", table[0][-1] == "proxy_dir", str(table[0]))
by_job = {r[0]: r for r in table[1:]}
check("mirror root row", by_job["1.1k-1_T2"][-1] == base, str(by_job["1.1k-1_T2"]))
check("mirror nested row", by_job["deep_T1"][-1] == os.path.join(base, "nested"),
      str(by_job["deep_T1"]))
try:
    ini.init_csv(csv_m, [f1], mirror_dirs=os.path.join(WORK, "Organized"))
    check("mirror guarded", False, "no exception")
except RuntimeError as e:
    check("mirror guarded", "read-only" in str(e), str(e))

# 7. dry-run writes nothing
csv3 = os.path.join(WORK, "dry.csv")
plan = ini.init_csv(csv3, [f1], dry_run=True)
check("dry-run plan", len(plan["added"]) == 3, str(plan))
check("dry-run no file", not os.path.exists(csv3))

# 8. main() exit codes
check("main ok", ini.main(["--csv", os.path.join(WORK, "m.csv"),
                           "--folder", f1]) == 0)
check("main no match", ini.main(["--csv", os.path.join(WORK, "m2.csv"),
                                 "--folder", f1, "--pattern", "zzz"]) == 1)
check("main collision", ini.main(["--csv", os.path.join(WORK, "m.csv"),
                                  "--folder", f2]) == 1)

# --------------------------------------------------------------------------- #
# 9. handoff: init from a REAL clip -> engine dry-run plans an encode
# --------------------------------------------------------------------------- #
real_dir = os.path.join(WORK, "real")
os.makedirs(real_dir, exist_ok=True)
subprocess.run(
    [eng.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
     "-f", "lavfi", "-i", "testsrc=duration=3:size=320x240:rate=30",
     "-c:v", "libx264", "-pix_fmt", "yuv420p",
     os.path.join(real_dir, "real_T1.mp4")], check=True, timeout=120)
csv4 = os.path.join(WORK, "handoff.csv")
ini.init_csv(csv4, [real_dir], proxy_fps="15", proxy_res="120p")
rep = eng.process_csv(csv4, dry_run=True)
check("handoff planned", len(rep) == 1 and rep[0]["status"] == "would-encode",
      str(rep))
check("handoff name", "real_T1_in0.0_out" in rep[0]["detail"]
      and "_15fps_120p.mp4" in rep[0]["detail"], str(rep[0]))

# --------------------------------------------------------------------------- #
print(f"\n{_PASS} passed, {_FAIL} failed")
shutil.rmtree(WORK, ignore_errors=True)
if _FAIL:
    for f in _FAILURES:
        print(" -", f)
    sys.exit(1)
