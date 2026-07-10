"""Offline tests for batch_preprocess_proxies.py — the proxy preprocess engine.

Uses tiny synthetic clips generated with ffmpeg testsrc (spec §9: never shoot data).
No API path exists in the module, so these tests cannot spend money.

Run: python tests/test_batch_preprocess_proxies.py
"""
import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile

_TOOLS = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, _TOOLS)

import batch_preprocess_proxies as eng  # noqa: E402

# --------------------------------------------------------------------------- #
# Tiny assert harness (same pattern as the other tests in this repo)
# --------------------------------------------------------------------------- #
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


# --------------------------------------------------------------------------- #
# Fixture: one 6s 320x240@30 synthetic clip, one workspace per scenario
# --------------------------------------------------------------------------- #
WORK = tempfile.mkdtemp(prefix="proxy_eng_test_")
SRC = os.path.join(WORK, "take_T1.mp4")

subprocess.run(
    [eng.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
     "-f", "lavfi", "-i", "testsrc=duration=6:size=320x240:rate=30",
     "-c:v", "libx264", "-pix_fmt", "yuv420p", SRC],
    check=True, timeout=120)
SRC_INFO = eng.ffprobe_info(SRC)

HEADER = ["job_id", "prompt", "Plate File", "Trim_In_s", "trim_out_s",
          "proxy_fps", "proxy_res", "notes", "owner"]


def make_csv(rows, name="batch.csv", subdir=None):
    d = os.path.join(WORK, subdir or f"case_{len(os.listdir(WORK))}")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEADER)
        w.writerows(rows)
    return path


def read_csv(path):
    with open(path, "r", encoding="utf-8", newline="") as f:
        return [r for r in csv.reader(f)]


# --------------------------------------------------------------------------- #
# 1. unit: formatters / parsers
# --------------------------------------------------------------------------- #
check("fmt_s int", eng.fmt_s(12) == "12.0", eng.fmt_s(12))
check("fmt_s half", eng.fmt_s(12.5) == "12.5", eng.fmt_s(12.5))
check("fmt_s quarter", eng.fmt_s(12.25) == "12.25", eng.fmt_s(12.25))
check("fmt_s round", eng.fmt_s(60.893) == "60.89", eng.fmt_s(60.893))
check("res 720p", eng.parse_res_spec("720p") == {"kind": "height", "height": 720})
check("res bare", eng.parse_res_spec("720") == {"kind": "height", "height": 720})
check("res WxH exact", eng.parse_res_spec("1280x720") ==
      {"kind": "exact", "width": 1280, "height": 720})
check("res WxH even-snap", eng.parse_res_spec("161x121") ==
      {"kind": "exact", "width": 162, "height": 122})
check("res seedance fit", eng.parse_res_spec("SeeDance") ==
      {"kind": "seedance", "budget": None})
check("res seedance720p", eng.parse_res_spec("seedance720p") ==
      {"kind": "seedance", "budget": (1280, 720)})
check("res token normalized", eng.parse_res_spec("Seedance 720p") ==
      eng.parse_res_spec("seedance-720p") == eng.parse_res_spec("seedance720p"))
check("res wan480p", eng.parse_res_spec("wan480p") ==
      {"kind": "wan", "budget": (832, 480)})
try:
    eng.parse_res_spec("giant")
    check("res junk raises", False, "no exception")
except ValueError:
    check("res junk raises", True)
check("smart_resize_ops found", eng._SMART is not None,
      "NV_Comfy_Utils sibling repo expected on dev/runtime boxes")
check("header norm", eng.norm_header(" Trim In-S ") == "trim_in_s",
      eng.norm_header(" Trim In-S "))

# --------------------------------------------------------------------------- #
# 2. happy path: trim + fps + res
# --------------------------------------------------------------------------- #
csv1 = make_csv([["1.1k-1_T2", "a prompt, with comma", SRC, "1.0", "3.0",
                  "12", "120p", "long take needs cut", "derek"]])
rep = eng.process_csv(csv1)
check("happy status", rep[0]["status"] == "ok", str(rep[0]))
expect_name = "1.1k-1_T2_in1.0_out3.0_12fps_120p.mp4"
check("happy name", os.path.basename(rep[0]["proxy_file"]) == expect_name,
      rep[0]["proxy_file"])
check("happy proxy exists", os.path.isfile(rep[0]["proxy_file"]))
check("happy default dir",
      os.path.dirname(rep[0]["proxy_file"]) ==
      os.path.join(os.path.dirname(csv1), "proxies"), rep[0]["proxy_file"])
info = eng.ffprobe_info(rep[0]["proxy_file"])
check("happy duration", abs(info["duration"] - 2.0) <= 0.2, str(info))
check("happy height", info["height"] == 120, str(info))
check("happy fps", abs(info["fps"] - 12) <= 0.1, str(info))
check("no .part left",
      not [p for p in os.listdir(os.path.dirname(rep[0]["proxy_file"]))
           if p.endswith(".part")])

table = read_csv(csv1)
check("header preserved + proxy_file appended",
      table[0] == HEADER + ["proxy_file"], str(table[0]))
check("unknown cols verbatim",
      table[1][7] == "long take needs cut" and table[1][8] == "derek", str(table[1]))
check("proxy_file cell", table[1][9] == rep[0]["proxy_file"], str(table[1]))
check("bak written", os.path.isfile(csv1 + ".bak"))
check("report written",
      os.path.isfile(os.path.splitext(csv1)[0] + "_preprocess_report.txt"))
with open(os.path.splitext(csv1)[0] + "_preprocess_report.json",
          encoding="utf-8") as f:
    jrep = json.load(f)
check("json report shape", jrep["version"] == eng.__version__
      and jrep["totals"].get("ok") == 1
      and jrep["rows"][0]["job_id"] == "1.1k-1_T2", str(jrep)[:200])
check("json report ffmpeg id", jrep.get("ffmpeg", "").startswith("ffmpeg version"),
      str(jrep.get("ffmpeg")))

# 3. idempotent re-run: validates existing proxy, no re-encode
mtime = os.path.getmtime(rep[0]["proxy_file"])
rep2 = eng.process_csv(csv1)
check("rerun ok", rep2[0]["status"] == "ok", str(rep2[0]))
check("rerun skipped encode", "skipped re-encode" in rep2[0]["detail"], str(rep2[0]))
check("rerun no rewrite", os.path.getmtime(rep[0]["proxy_file"]) == mtime)

# 4. name-collision: same target name, garbage content -> hard error, not overwrite
with open(rep[0]["proxy_file"], "wb") as f:
    f.write(b"not a video")
rep3 = eng.process_csv(csv1)
check("collision status", rep3[0]["status"] == "name-collision", str(rep3[0]))
with open(rep[0]["proxy_file"], "rb") as f:
    check("collision not overwritten", f.read() == b"not a video")

# 4b. orphan lifecycle: a re-trim supersedes the old proxy -> listed, quarantined
pdir = os.path.dirname(rep[0]["proxy_file"]) if rep[0]["proxy_file"] else \
    os.path.join(os.path.dirname(csv1), "proxies")
with open(os.path.join(pdir, "unrelated_file.mp4"), "wb") as f:
    f.write(b"not ours")  # no known job_id prefix — must never be touched
with open(csv1, encoding="utf-8", newline="") as f:
    table = list(csv.reader(f))
table[1][4] = "2.5"  # change trim_out: new recipe -> new filename
with open(csv1, "w", encoding="utf-8", newline="") as f:
    csv.writer(f).writerows(table)
rep4 = eng.process_csv(csv1)
check("retrim ok", rep4[0]["status"] == "ok", str(rep4[0]))
orphans = eng.find_orphans(csv1)
check("orphan found", len(orphans) == 1
      and orphans[0]["path"].endswith("in1.0_out3.0_12fps_120p.mp4"),
      str(orphans))
check("orphan prefix safety",
      not any("unrelated" in o["path"] for o in orphans), str(orphans))
moved = eng.quarantine_orphans(orphans)
check("orphan quarantined", len(moved) == 1
      and os.sep + "_orphans" + os.sep in moved[0] and os.path.isfile(moved[0]),
      str(moved))
check("orphans now clean", eng.find_orphans(csv1) == [], str(eng.find_orphans(csv1)))
check("unrelated untouched",
      os.path.isfile(os.path.join(pdir, "unrelated_file.mp4")))

# --------------------------------------------------------------------------- #
# 5. error rows: missing source, trim range, bad values, guards
# --------------------------------------------------------------------------- #
csv2 = make_csv([
    ["r_missing", "p", os.path.join(WORK, "nope.mp4"), "1", "3", "12", "120p", "", ""],
    ["r_range", "p", SRC, "2", "99", "12", "120p", "", ""],
    ["r_inverted", "p", SRC, "3", "1", "", "", "", ""],
    ["r_badfps", "p", SRC, "1", "3", "abc", "", "", ""],
    ["r_guard", "p", "Z:\\X\\StudioRecords(Unorganized)\\a.mp4", "1", "3", "", "", "", ""],
    ["", "p", SRC, "1", "3", "", "", "no job id", ""],
])
rep = eng.process_csv(csv2)
by_id = {e["job_id"]: e for e in rep}
check("source-missing", by_id["r_missing"]["status"] == "source-missing")
check("trim-out-of-range", by_id["r_range"]["status"] == "trim-out-of-range")
check("inverted window", by_id["r_inverted"]["status"] == "trim-out-of-range")
check("bad fps row-error", by_id["r_badfps"]["status"] == "row-error")
check("StudioRecords guard", by_id["r_guard"]["status"] == "row-error"
      and "StudioRecords" in by_id["r_guard"]["detail"], str(by_id["r_guard"]))
check("missing job_id row-error", by_id["<no job_id>"]["status"] == "row-error")

# 6. skip rows: nothing requested / image plate
csv3 = make_csv([
    ["r_blank", "p", SRC, "", "", "", "", "", ""],
    ["r_image", "p", os.path.join(WORK, "plate.png"), "", "", "24", "720p", "", ""],
])
rep = eng.process_csv(csv3)
by_id = {e["job_id"]: e for e in rep}
check("all-blank skipped", by_id["r_blank"]["status"] == "skipped", str(by_id["r_blank"]))
check("image plate skipped", by_id["r_image"]["status"] == "skipped",
      str(by_id["r_image"]))

# --------------------------------------------------------------------------- #
# 7. whole-clip re-encode (blank trims, fps only) — name carries full window
# --------------------------------------------------------------------------- #
csv4 = make_csv([["r_whole", "p", SRC, "", "", "15", "", "", ""]])
rep = eng.process_csv(csv4)
expect = f"r_whole_in0.0_out{eng.fmt_s(SRC_INFO['duration'])}_15fps_240p.mp4"
check("whole-clip ok", rep[0]["status"] == "ok", str(rep[0]))
check("whole-clip name", os.path.basename(rep[0]["proxy_file"]) == expect,
      rep[0]["proxy_file"])
info = eng.ffprobe_info(rep[0]["proxy_file"])
check("whole-clip duration",
      abs(info["duration"] - SRC_INFO["duration"]) <= 0.2, str(info))
check("whole-clip no scale", info["height"] == 240, str(info))

# --------------------------------------------------------------------------- #
# 7b. exact WxH mode + per-row proxy_dir override
# --------------------------------------------------------------------------- #
csv_ex = make_csv([["r_exact", "p", SRC, "1", "3", "12", "160x120", "", ""]])
rep = eng.process_csv(csv_ex)
check("exact ok", rep[0]["status"] == "ok", str(rep[0]))
check("exact name token", "_12fps_160x120.mp4" in rep[0]["proxy_file"],
      rep[0]["proxy_file"])
info = eng.ffprobe_info(rep[0]["proxy_file"])
check("exact dims", info["width"] == 160 and info["height"] == 120, str(info))

rowdir = os.path.join(WORK, "custom_out")
d = os.path.join(WORK, "case_rowdir"); os.makedirs(d, exist_ok=True)
csv_rd = os.path.join(d, "batch.csv")
with open(csv_rd, "w", encoding="utf-8", newline="") as f:
    w = csv.writer(f)
    w.writerow(HEADER + ["proxy_dir"])
    w.writerow(["r_rowdir", "p", SRC, "1", "3", "12", "120p", "", "", rowdir])
rep = eng.process_csv(csv_rd)
check("rowdir ok", rep[0]["status"] == "ok", str(rep[0]))
check("rowdir used", os.path.dirname(rep[0]["proxy_file"]) ==
      os.path.abspath(rowdir), rep[0]["proxy_file"])
with open(csv_rd, "w", encoding="utf-8", newline="") as f:
    w = csv.writer(f)
    w.writerow(HEADER + ["proxy_dir"])
    w.writerow(["r_rowdir", "p", SRC, "1", "3", "12", "120p", "", "",
                "Z:\\X\\Organized"])
rep = eng.process_csv(csv_rd)
check("rowdir guarded", rep[0]["status"] == "row-error"
      and "read-only" in rep[0]["detail"], str(rep[0]))

# --------------------------------------------------------------------------- #
# 7c. seedance mode: smart-fit + hard compliance gate (videos)
# --------------------------------------------------------------------------- #
csv_sd = make_csv([
    ["r_sd", "p", SRC, "1", "4", "24", "seedance", "", ""],       # 3s, ok
    ["r_sd_fps", "p", SRC, "1", "4", "12", "seedance", "", ""],   # fps < 24
    ["r_sd_short", "p", SRC, "0.5", "1.5", "24", "seedance", "", ""],  # 1s < 2s
])
rep = eng.process_csv(csv_sd)
by_id = {e["job_id"]: e for e in rep}
check("sd ok", by_id["r_sd"]["status"] == "ok", str(by_id["r_sd"]))
info = eng.ffprobe_info(by_id["r_sd"]["proxy_file"])
area = info["width"] * info["height"]
check("sd area in window",
      eng._SMART.SEEDANCE_VID_AREA_MIN <= area <= eng._SMART.SEEDANCE_VID_AREA_MAX,
      f"{info['width']}x{info['height']}={area}")
ar = info["width"] / info["height"]
check("sd AR kept", abs(ar - 320 / 240) / (320 / 240) < 0.02, str(ar))
check("sd name token", f"_{info['width']}x{info['height']}.mp4"
      in by_id["r_sd"]["proxy_file"], by_id["r_sd"]["proxy_file"])
check("sd fps gate", by_id["r_sd_fps"]["status"] == "seedance-noncompliant"
      and "fps" in by_id["r_sd_fps"]["detail"], str(by_id["r_sd_fps"]))
check("sd duration gate", by_id["r_sd_short"]["status"] == "seedance-noncompliant"
      and "2-15" in by_id["r_sd_short"]["detail"], str(by_id["r_sd_short"]))

# format targets with a budget: downscale toward the class, keep AR
big = os.path.join(WORK, "take_big.mp4")   # 1280x960 > seedance720p budget area
subprocess.run([eng.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=4:size=1280x960:rate=30",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", big],
               check=True, timeout=120)
csv_fmt = make_csv([
    ["r_sd720", "p", big, "0.5", "3.5", "24", "seedance 720p", "", ""],
    ["r_wan", "p", SRC, "1", "4", "16", "wan480p", "", ""],
])
rep = eng.process_csv(csv_fmt)
by_id = {e["job_id"]: e for e in rep}
check("sd720 ok", by_id["r_sd720"]["status"] == "ok", str(by_id["r_sd720"]))
info = eng.ffprobe_info(by_id["r_sd720"]["proxy_file"])
check("sd720 downscaled toward budget", info["height"] < 960
      and abs(info["width"] * info["height"] - 1280 * 720) < 1280 * 720 * 0.05,
      f"{info['width']}x{info['height']}")
check("sd720 AR kept", abs(info["width"] / info["height"] - 4 / 3) < 0.03,
      f"{info['width']}x{info['height']}")
check("wan ok", by_id["r_wan"]["status"] == "ok", str(by_id["r_wan"]))
info = eng.ffprobe_info(by_id["r_wan"]["proxy_file"])
check("wan /16 snapped", info["width"] % 16 == 0 and info["height"] % 16 == 0,
      f"{info['width']}x{info['height']}")
check("wan no seedance warns", "warn:" not in by_id["r_wan"]["detail"],
      str(by_id["r_wan"]))

# non-seedance rows get the same checks as WARNINGS, not failures
csv_warn = make_csv([["r_warn", "p", SRC, "0.5", "1.5", "12", "120p", "", ""]])
rep = eng.process_csv(csv_warn)
check("warn status ok", rep[0]["status"] == "ok", str(rep[0]))
check("warn fps noted", "warn: fps 12" in rep[0]["detail"], str(rep[0]))
check("warn duration noted", "warn: clip 1.00s" in rep[0]["detail"], str(rep[0]))

# seedance without smart_resize_ops -> loud row-error
_saved = eng._SMART
eng._SMART = None
rep = eng.process_csv(make_csv([["r_nosmart", "p", SRC, "1", "4", "24",
                                 "seedance", "", ""]]))
check("sd needs smart ops", rep[0]["status"] == "row-error"
      and "smart_resize_ops" in rep[0]["detail"], str(rep[0]))
eng._SMART = _saved

# --------------------------------------------------------------------------- #
# 7d. seedance mode on IMAGE plates (contract fit, PNG out)
# --------------------------------------------------------------------------- #
img_small = os.path.join(WORK, "plate_small.png")   # short side < 300 floor
subprocess.run([eng.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=0.1:size=200x150:rate=1",
                "-frames:v", "1", img_small], check=True, timeout=120)
img_wide = os.path.join(WORK, "plate_wide.png")     # AR 10 — outside [0.4, 2.5]
subprocess.run([eng.FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=0.1:size=1000x100:rate=1",
                "-frames:v", "1", img_wide], check=True, timeout=120)
csv_img = make_csv([
    ["r_img", "p", img_small, "", "", "", "seedance", "", ""],
    ["r_img_ar", "p", img_wide, "", "", "", "seedance", "", ""],
])
rep = eng.process_csv(csv_img)
by_id = {e["job_id"]: e for e in rep}
check("img ok", by_id["r_img"]["status"] == "ok", str(by_id["r_img"]))
check("img name", by_id["r_img"]["proxy_file"].endswith("r_img_img_400x300.png"),
      by_id["r_img"]["proxy_file"])
info = eng.ffprobe_info(by_id["r_img"]["proxy_file"], need_duration=False)
check("img dims", info["width"] == 400 and info["height"] == 300, str(info))
check("img AR gate", by_id["r_img_ar"]["status"] == "seedance-noncompliant"
      and "aspect ratio" in by_id["r_img_ar"]["detail"], str(by_id["r_img_ar"]))
# idempotent image re-run
rep = eng.process_csv(csv_img, only_ids=["r_img"])
check("img rerun skips", "skipped re-encode" in rep[0]["detail"], str(rep[0]))

# image with a WAN target: latent-snapped dims
csv_imw = make_csv([["r_img_wan", "p", img_small, "", "", "", "wan480p", "", ""]])
rep = eng.process_csv(csv_imw)
check("img wan ok", rep[0]["status"] == "ok", str(rep[0]))
info = eng.ffprobe_info(rep[0]["proxy_file"], need_duration=False)
check("img wan /16", info["width"] % 16 == 0 and info["height"] % 16 == 0,
      f"{info['width']}x{info['height']}")

# --------------------------------------------------------------------------- #
# 7e. streaming encode progress callback
# --------------------------------------------------------------------------- #
fracs = []
csv_pr = make_csv([["r_prog", "p", SRC, "1", "4", "12", "120p", "", ""]])
rep = eng.process_csv(csv_pr,
                      encode_progress=lambda j, f: fracs.append((j, f)))
check("progress row ok", rep[0]["status"] == "ok", str(rep[0]))
check("progress fired", len(fracs) >= 1
      and all(j == "r_prog" for j, _ in fracs)
      and 0.0 <= fracs[-1][1] <= 1.0 and fracs[-1][1] > 0.5,
      str(fracs[-3:]))
check("progress monotonic-ish",
      all(b >= a - 0.01 for (_, a), (_, b) in zip(fracs, fracs[1:])), str(fracs))

# --------------------------------------------------------------------------- #
# 8. dry-run touches nothing; --rows filters; exit codes
# --------------------------------------------------------------------------- #
csv5 = make_csv([
    ["row_a", "p", SRC, "0.5", "2.5", "12", "120p", "", ""],
    ["row_b", "p", SRC, "1.0", "2.0", "12", "120p", "", ""],
])
before = read_csv(csv5)
rep = eng.process_csv(csv5, dry_run=True)
check("dry-run status", all(e["status"] == "would-encode" for e in rep), str(rep))
check("dry-run csv untouched", read_csv(csv5) == before)
check("dry-run no proxies",
      not os.path.isdir(os.path.join(os.path.dirname(csv5), "proxies")))
check("dry-run no report",
      not os.path.isfile(os.path.splitext(csv5)[0] + "_preprocess_report.txt"))

rep = eng.process_csv(csv5, only_ids=["row_b"])
check("rows filter count", len(rep) == 1 and rep[0]["job_id"] == "row_b", str(rep))
table = read_csv(csv5)
check("rows filter: row_a untouched", table[1][-1] == "", str(table[1]))
check("rows filter: row_b filled", table[2][-1].endswith(".mp4"), str(table[2]))

check("main exit 0", eng.main(["--csv", csv5]) == 0)
check("main exit 1 on failures", eng.main(["--csv", csv2]) == 1)

# 9. guarded proxy dir refused
try:
    eng.process_csv(csv5, proxy_dir=os.path.join(WORK, "Organized"))
    check("guarded proxy dir", False, "no exception")
except RuntimeError as e:
    check("guarded proxy dir", "read-only" in str(e), str(e))

# --------------------------------------------------------------------------- #
print(f"\n{_PASS} passed, {_FAIL} failed")
shutil.rmtree(WORK, ignore_errors=True)
if _FAIL:
    for f in _FAILURES:
        print(" -", f)
    sys.exit(1)
