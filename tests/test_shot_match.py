"""Offline unit + E2E tests for shot_match.py (tiny-assert, synthetic data only).

Run: python tests/test_shot_match.py
Needs ffmpeg/ffprobe on PATH for the E2E section (tiny 160x120 testsrc clips).
Never touches real shoot data; workspace under tests/_tmp_shot_match (recreated).
"""
import csv
import io
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import shot_match as sm  # noqa: E402

TMP = os.path.join(HERE, "_tmp_shot_match")
PY = sys.executable

_PASS = 0
_FAIL = 0


def check(name, cond):
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name}")


def raises_exit(name, fn, *, code=None):
    global _PASS, _FAIL
    try:
        fn()
    except SystemExit as e:
        if code is not None and e.code != code:
            _FAIL += 1
            print(f"  FAIL  {name} (exit {e.code}, wanted {code})")
        else:
            _PASS += 1
            print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name} (no SystemExit)")


def write_csv(path, rows):
    with io.open(path, "w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows(rows)


def take(shot, tk, count, dur, sel="", note=""):
    return [shot, tk, count, dur, sel, note]


LOG_HEADER = ["Shot", "Take", "Shot count", "Duration", "Circle", "Notes"]


def make_log(path, rows):
    write_csv(path, [LOG_HEADER] + rows)


def fake_takes(durs):
    return [{"shot_id": f"1.{i+1}a", "take": "T1", "shot_count": i + 1,
             "duration_s": d, "quality": "good", "note": "", "log_index": i}
            for i, d in enumerate(durs)]


def fake_events(durs):
    return [{"event_id": f"E{i+1:03d}", "duration_s": d, "flags": [],
             "base": {"time": f"14-0{i}-00", "sec": i * 60, "path": f"/x/{i}.mp4",
                      "name": f"{i}.mp4"},
             "files": []} for i, d in enumerate(durs)]


# --------------------------------------------------------------------------- #
print("\n[duration + select parsing]")
check("0:00:17 -> 17", sm.parse_log_duration("0:00:17") == 17)
check("00:17 -> 17", sm.parse_log_duration("00:17") == 17)
check("17 -> 17", sm.parse_log_duration("17") == 17)
check("17s -> 17", sm.parse_log_duration("17s") == 17)
check("1m17s -> 77", sm.parse_log_duration("1m17s") == 77)
check("xx -> None", sm.parse_log_duration("xx") is None)
check("0:00:00 -> None", sm.parse_log_duration("0:00:00") is None)
check("blank -> None", sm.parse_log_duration("") is None)
check("circle ticked = good", sm.parse_quality("x", "") == "good")
check("note 'good take' promotes", sm.parse_quality("", "great, good take!") == "good")
check("'safety take' does NOT promote", sm.parse_quality("", "safety take") == "ng")
check("'ok take' does NOT promote", sm.parse_quality("", "ok take") == "ng")

# --------------------------------------------------------------------------- #
print("\n[take-log ingestion]")
shutil.rmtree(TMP, ignore_errors=True)
os.makedirs(TMP)
log1 = os.path.join(TMP, "log1.csv")
# grouped by shot (NOT chronological) + junk pre-header row + BOM
with io.open(log1, "w", encoding="utf-8-sig", newline="") as f:
    w = csv.writer(f)
    w.writerow(["Take log — day 1", "", "", "", "", ""])       # junk merged header
    w.writerow(LOG_HEADER)
    w.writerow(take("1.1a", "1", "2", "0:00:08", "x"))
    w.writerow(take("2.1a", "1", "1", "0:00:03", "", "good take"))
    w.writerow(take("2.1a", "2", "3", "0:00:13", ""))
res = sm.load_take_log(log1, {f: None for f in sm.HEADER_ALIASES}, None)
order = [(t["shot_id"], t["take"]) for t in res["takes"]]
check("junk pre-header row skipped + BOM ok", res["report"]["rows_used"] == 3)
check("sorted by Shot count (chronology)",
      order == [("2.1a", "T1"), ("1.1a", "T1"), ("2.1a", "T2")])
check("take normalized to T-form", res["takes"][0]["take"] == "T1")
check("note-text select promoted", res["takes"][0]["quality"] == "good")
check("circle select promoted", res["takes"][1]["quality"] == "good")
check("unticked = ng", res["takes"][2]["quality"] == "ng")

log2 = os.path.join(TMP, "log2.csv")
make_log(log2, [take("3.1a", "1", "1", "5", "x"),
                take("3.1a", "1", "2", "9", "")])   # repeated take counter
res2 = sm.load_take_log(log2, {f: None for f in sm.HEADER_ALIASES}, None)
check("repeated take counter renumbered chronologically",
      [t["take"] for t in res2["takes"]] == ["T1", "T2"])
check("glitch recorded in note", "glitch" in res2["takes"][1]["note"])
check("glitch in ingest report", len(res2["report"]["take_counter_glitches"]) == 1)

log3 = os.path.join(TMP, "log3.csv")
write_csv(log3, [["Foo", "Bar"], ["a", "b"]])
raises_exit("unresolvable columns fail fast",
            lambda: sm.load_take_log(log3, {f: None for f in sm.HEADER_ALIASES}, None),
            code=1)

log4 = os.path.join(TMP, "log4.csv")
write_csv(log4, [["MyShot", "MyTake", "Order", "Len"],
                 ["1.1a", "1", "1", "10"]])
mapping = os.path.join(TMP, "map.json")
with io.open(mapping, "w", encoding="utf-8") as f:
    json.dump({"columns": {"shot_id": "MyShot", "take": "MyTake",
                           "shot_count": "Order", "duration": "Len"}}, f)
res4 = sm.load_take_log(log4, {f: None for f in sm.HEADER_ALIASES}, mapping)
check("mapping file resolves nonstandard headers",
      res4["takes"][0]["duration_s"] == 10)
check("provenance says mapping",
      res4["report"]["column_provenance"]["shot_id"] == "mapping")

# --------------------------------------------------------------------------- #
print("\n[alignment DP]")
ops = sm.align(fake_takes([3, 8, 13]), fake_events([3.1, 8.2, 12.9]))
check("perfect 3-match", [o["op"] for o in ops] == ["MATCH"] * 3)

ops = sm.align(fake_takes([3, 8, 13]), fake_events([3.1, 30.0, 8.2, 12.9]))
check("extra recorder event -> EXTRA_EVENT, neighbors intact",
      [o["op"] for o in ops] == ["MATCH", "EXTRA_EVENT", "MATCH", "MATCH"])

ops = sm.align(fake_takes([3, 8, 13, 18]), fake_events([3.1, 13.2, 18.1]))
check("unrecorded log row -> SKIP_LOG, later rows still align",
      [o["op"] for o in ops] == ["MATCH", "SKIP_LOG", "MATCH", "MATCH"])

# Gemini stress test: log 10 / xx / 15; files 10, 45, 5(extra), 15.
# Which odd file the xx row absorbs is GENUINELY ambiguous — assert the shape
# (3 matches + 1 extra, anchors intact) and that the xx match gets flagged.
t = fake_takes([10, None, 15])
e = fake_events([10.1, 45.0, 5.0, 15.2])
ops = sm.align(t, e)
sm.judge_confidence(ops, t, e, 2.5)
shape = sorted(o["op"] for o in ops)
xx_match = next(o for o in ops if o["op"] == "MATCH"
                and t[o["take_i"]]["duration_s"] is None)
anchors_ok = all(o["op"] == "MATCH" for o in ops
                 if o.get("take_i") in (0, 2))
check("untimed row absorbs ONE odd file; other = extra; anchors intact",
      shape == ["EXTRA_EVENT", "MATCH", "MATCH", "MATCH"] and anchors_ok)
check("the untimed match is flagged AMBIGUOUS (adjacent indel)",
      xx_match["confidence"] == "AMBIGUOUS")

# --------------------------------------------------------------------------- #
print("\n[confidence judging]")
t, e = fake_takes([3, 8, 13]), fake_events([3.1, 8.2, 12.9])
ops = sm.align(t, e)
sm.judge_confidence(ops, t, e, 2.5)
check("clean spread durations -> all HIGH",
      [o["confidence"] for o in ops] == ["HIGH"] * 3)

t, e = fake_takes([10, 11]), fake_events([10.2, 11.1])   # neighbor-swap risk
ops = sm.align(t, e)
sm.judge_confidence(ops, t, e, 2.5)
check("similar adjacent durations -> AMBIGUOUS with alternates",
      all(o["confidence"] == "AMBIGUOUS" and o["alternates"] for o in ops))

t, e = fake_takes([3, None, 13]), fake_events([3.1, 8.0, 12.9])
ops = sm.align(t, e)
sm.judge_confidence(ops, t, e, 2.5)
check("untimed take in clean neighborhood -> HIGH",
      ops[1]["confidence"] == "HIGH")

t, e = fake_takes([3, None]), fake_events([3.1, 8.0, 30.0])
ops = sm.align(t, e)
sm.judge_confidence(ops, t, e, 2.5)
untimed = next(o for o in ops if o["op"] == "MATCH" and t[o["take_i"]]["duration_s"] is None)
check("untimed take adjacent to indel -> AMBIGUOUS",
      untimed["confidence"] == "AMBIGUOUS")

t, e = fake_takes([3, 8]), fake_events([3.1, 14.0])
ops = sm.align(t, e)
sm.judge_confidence(ops, t, e, 2.5)
m2 = [o for o in ops if o["op"] == "MATCH"][1]
check("delta over --max-duration-delta -> AMBIGUOUS with reason",
      m2["confidence"] == "AMBIGUOUS" and "delta" in m2["reason"])

# --------------------------------------------------------------------------- #
print("\n[base-anchored event grouping]")
F = lambda name, sec, ch="MAIN": {"name": name, "path": "/x/" + name,  # noqa: E731
                                  "time": f"{sec//3600:02d}-{(sec//60)%60:02d}-{sec%60:02d}",
                                  "sec": sec, "channel": ch, "size_mb": 1.0}
evs = sm.group_events([F("a.mp4", 100), F("b.mp4", 102),
                       F("CH1_a.mp4", 101, "CH1"), F("CH1_b.mp4", 103, "CH1")], 3.0)
check("two bases 2s apart stay TWO events", len(evs) == 2)
check("channels attach to NEAREST base",
      "CH1" in evs[0]["channels"] and "CH1" in evs[1]["channels"])

evs = sm.group_events([F("a.mp4", 100), F("CH1_x.mp4", 101, "CH1"),
                       F("CH1_y.mp4", 102, "CH1")], 3.0)
check("duplicate channel on one base -> flagged",
      any("duplicate" in fl for fl in evs[0]["flags"]))

evs = sm.group_events([F("CH2_only.mp4", 100, "CH2")], 3.0)
check("channel-only subset -> missing_main flag",
      evs[0]["flags"] == ["missing_main"])

evs = sm.group_events([F("a.mp4", 100), F("CH1_far.mp4", 200, "CH1")], 3.0)
check("orphan channel beyond window -> own flagged event",
      len(evs) == 2 and "missing_main" in evs[1]["flags"])

# --------------------------------------------------------------------------- #
print("\n[E2E: propose -> apply on synthetic clips]")


def make_clip(path, dur):
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=160x120:rate=24", "-t", str(dur),
                    "-pix_fmt", "yuv420p", "-y", path], check=True)


def run_cli(*argv):
    p = subprocess.run([PY, os.path.join(ROOT, "shot_match.py"), *argv],
                       capture_output=True, text=True)
    return p


SRC = os.path.join(TMP, "RECORDS")
OUT = os.path.join(TMP, "Organized_t")
os.makedirs(SRC)
make_clip(os.path.join(SRC, "2026-07-09 14-00-00.mp4"), 3)
make_clip(os.path.join(SRC, "2026-07-09 14-05-00.mp4"), 8)
make_clip(os.path.join(SRC, "2026-07-09 14-10-00.mp4"), 13)
make_clip(os.path.join(SRC, "CH2_TOK 14-05-01.mp4"), 8)     # channel sibling of #2
e2e_log = os.path.join(TMP, "e2e_log.csv")
make_log(e2e_log, [take("1.1a", "1", "1", "3", "x"),
                   take("1.1a", "2", "2", "8", "", "good take"),
                   take("2.1P", "1", "3", "13", "")])

p = run_cli("propose", "--source", SRC, "--log", e2e_log, "--out", OUT,
            "--json-summary")
check("propose exits 0 on all-HIGH", p.returncode == 0)
proposal = os.path.join(OUT, "match_proposal.csv")
check("proposal written", os.path.isfile(proposal))
check("summary json written",
      os.path.isfile(os.path.join(OUT, "match_proposal_summary.json")))
rows = list(csv.DictReader(io.open(proposal, encoding="utf-8-sig", newline="")))
check("3 MATCH rows all HIGH",
      [r["confidence"] for r in rows] == ["HIGH"] * 3)
check("channel grouped into event 2", "CH2" in rows[1]["channels"])
check("proposed output names carry canonical form",
      rows[0]["output_names"].startswith("1.1a_T1_good_MAIN-sceneext_14-00-00"))

p = run_cli("apply", "--proposal", proposal, "--md5", "all")
check("apply exits 0", p.returncode == 0)
check("organized copy exists",
      os.path.isfile(os.path.join(OUT, "1.1a", "1.1a_T1_good_MAIN-sceneext_14-00-00.mp4")))
check("channel copy named correctly",
      os.path.isfile(os.path.join(OUT, "1.1a", "1.1a_T2_good_CH2-rawcam_14-05-01.mp4")))
check("sources untouched (copy-only)", len(os.listdir(SRC)) == 4)
man = list(csv.DictReader(io.open(os.path.join(OUT, "rename_manifest.csv"),
                                  encoding="utf-8-sig", newline="")))
check("manifest schema parity", list(man[0].keys()) == sm.MANIFEST_COLUMNS)
check("manifest rows = files", len(man) == 4)
summ = list(csv.DictReader(io.open(os.path.join(OUT, "shot_summary.csv"),
                                   encoding="utf-8-sig", newline="")))
check("shot_summary schema parity (PS1)", list(summ[0].keys()) == sm.SUMMARY_COLUMNS)
check("per-folder _summary written",
      os.path.isfile(os.path.join(OUT, "1.1a", "_summary.csv")))
check("README written", os.path.isfile(os.path.join(OUT, "README.md")))

p = run_cli("apply", "--proposal", proposal, "--md5", "off")
check("apply idempotent re-run exits 0", p.returncode == 0)
check("re-run reports already-present", "already present" in p.stdout)

# exclude-manifest: second propose ignores organized originals
p = run_cli("propose", "--source", SRC, "--log", e2e_log, "--out",
            os.path.join(TMP, "Organized_t2"), "--exclude-manifest",
            os.path.join(OUT, "rename_manifest.csv"))
check("exclude-manifest: nothing left to match -> die/no files",
      p.returncode == 1 and "no matchable" in (p.stdout + p.stderr))

# --------------------------------------------------------------------------- #
print("\n[E2E: ambiguity gates]")
SRC2 = os.path.join(TMP, "RECORDS2")
OUT2 = os.path.join(TMP, "Organized_amb")
os.makedirs(SRC2)
make_clip(os.path.join(SRC2, "2026-07-09 15-00-00.mp4"), 5)
make_clip(os.path.join(SRC2, "2026-07-09 15-01-00.mp4"), 6)   # near-tie with #1
amb_log = os.path.join(TMP, "amb_log.csv")
make_log(amb_log, [take("4.1a", "1", "1", "5", "x"),
                   take("4.1a", "2", "2", "6", "x")])
p = run_cli("propose", "--source", SRC2, "--log", amb_log, "--out", OUT2)
check("near-tie propose exits 2 (needs review)", p.returncode == 2)
check("ACTION REQUIRED printed", "ACTION REQUIRED" in p.stdout)
prop2 = os.path.join(OUT2, "match_proposal.csv")
p = run_cli("apply", "--proposal", prop2)
check("apply refuses unresolved (exit 3)", p.returncode == 3)
check("nothing copied on refusal",
      not os.path.isdir(os.path.join(OUT2, "4.1a")))

rows2 = list(csv.DictReader(io.open(prop2, encoding="utf-8-sig", newline="")))
for r in rows2:
    r["resolution"] = "confirm"
with io.open(prop2, "w", encoding="utf-8", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows2[0].keys()))
    w.writeheader()
    w.writerows(rows2)
p = run_cli("validate-proposal", "--proposal", prop2)
check("validate-proposal accepts confirms", p.returncode == 0)
p = run_cli("apply", "--proposal", prop2, "--md5", "all")
check("apply proceeds after confirm", p.returncode == 0)
check("confirmed-despite caveat in README",
      "confirmed despite" in io.open(os.path.join(OUT2, "README.md"),
                                     encoding="utf-8").read())

# bad resolution value
rows2[0]["resolution"] = "yolo"
with io.open(prop2, "w", encoding="utf-8", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows2[0].keys()))
    w.writeheader()
    w.writerows(rows2)
p = run_cli("validate-proposal", "--proposal", prop2)
check("invalid resolution rejected", p.returncode == 2)

# --------------------------------------------------------------------------- #
print("\n[R1 regressions: parsing + validation gates]")
check("MM:SS parsed positionally: 1:17 -> 77", sm.parse_log_duration("1:17") == 77)
check("01:20 -> 80 (not 1h20s)", sm.parse_log_duration("01:20") == 80)
check("1:02:03 -> 3723", sm.parse_log_duration("1:02:03") == 3723)

# skip-log on a MATCH row must be rejected (it silently dropped media pre-R1)
rows3 = list(csv.DictReader(io.open(prop2, encoding="utf-8-sig", newline="")))
for r in rows3:
    r["resolution"] = "skip-log"
with io.open(prop2, "w", encoding="utf-8", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows3[0].keys()))
    w.writeheader()
    w.writerows(rows3)
p = run_cli("validate-proposal", "--proposal", prop2)
check("skip-log on MATCH row rejected", p.returncode == 2 and "not allowed" in p.stdout)

# path traversal via resolution must be refused before any write
rows3[0]["resolution"] = "reassign:../evil:T1"
rows3[1]["resolution"] = "confirm"
with io.open(prop2, "w", encoding="utf-8", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows3[0].keys()))
    w.writeheader()
    w.writerows(rows3)
p = run_cli("apply", "--proposal", prop2)
check("traversal reassign refused pre-write",
      p.returncode == 1 and "unsafe path component" in (p.stdout + p.stderr))
check("traversal wrote nothing outside", not os.path.isdir(os.path.join(TMP, "evil")))

# untimed FIRST take in clean neighborhood -> HIGH (boundary fix)
t, e = fake_takes([None, 8, 13]), fake_events([3.0, 8.1, 12.9])
ops = sm.align(t, e)
sm.judge_confidence(ops, t, e, 2.5)
check("untimed FIRST take, clean neighborhood -> HIGH",
      ops[0]["confidence"] == "HIGH")

# duplicate channel files are preserved in the event (not dropped)
F2 = lambda name, sec, ch="MAIN": {"name": name, "path": "/x/" + name,  # noqa: E731
                                   "time": f"{sec//3600:02d}-{(sec//60)%60:02d}-{sec%60:02d}",
                                   "sec": sec, "channel": ch, "size_mb": 1.0}
evs = sm.group_events([F2("a.mp4", 100), F2("CH1_x.mp4", 101, "CH1"),
                       F2("CH1_y.mp4", 102, "CH1")], 3.0)
check("duplicate channel file kept in ev.files", len(evs[0]["files"]) == 3)

# orphan chain does not merge into an hour-long event
evs = sm.group_events([F2(f"CH2_{i}.mp4", 100 + i * 2, "CH2") for i in range(6)], 3.0)
check("orphan chaining anchored to cluster start", len(evs) >= 3)

print("\n[R1 regressions: apply hardening]")
# missing source + existing dest must refuse cleanly (was a crash)
SRC3 = os.path.join(TMP, "RECORDS3")
OUT3 = os.path.join(TMP, "Organized_h")
os.makedirs(SRC3)
make_clip(os.path.join(SRC3, "2026-07-09 16-00-00.mp4"), 3)
h_log = os.path.join(TMP, "h_log.csv")
make_log(h_log, [take("6.1a", "1", "1", "3", "x")])
p = run_cli("propose", "--source", SRC3, "--log", h_log, "--out", OUT3)
check("hardening propose ok", p.returncode == 0)
prop3 = os.path.join(OUT3, "match_proposal.csv")
p = run_cli("apply", "--proposal", prop3, "--md5", "off")
check("hardening apply ok", p.returncode == 0)
# now: source vanishes but dest exists -> pre-check reports, no crash
os.rename(os.path.join(SRC3, "2026-07-09 16-00-00.mp4"),
          os.path.join(SRC3, "gone.bak"))
p = run_cli("apply", "--proposal", prop3, "--md5", "off")
check("missing source + existing dest: clean refusal (no traceback)",
      p.returncode == 1 and "missing source" in (p.stdout + p.stderr)
      and "Traceback" not in p.stderr)
os.rename(os.path.join(SRC3, "gone.bak"),
          os.path.join(SRC3, "2026-07-09 16-00-00.mp4"))

# apply reuses the AUDITED output names verbatim (propose/apply parity)
rows4 = list(csv.DictReader(io.open(prop3, encoding="utf-8-sig", newline="")))
rows4[0]["output_names"] = "6.1a_T1_good_CUSTOM-label_16-00-00.mp4"
with io.open(prop3, "w", encoding="utf-8", newline="") as f:
    w = csv.DictWriter(f, fieldnames=list(rows4[0].keys()))
    w.writeheader()
    w.writerows(rows4)
p = run_cli("apply", "--proposal", prop3, "--md5", "off")
check("apply honors proposal output_names verbatim",
      p.returncode == 0 and
      os.path.isfile(os.path.join(OUT3, "6.1a",
                                  "6.1a_T1_good_CUSTOM-label_16-00-00.mp4")))

# mid-apply failure rolls back everything created this run
SRC4 = os.path.join(TMP, "RECORDS4")
OUT4 = os.path.join(TMP, "Organized_rb")
os.makedirs(SRC4)
make_clip(os.path.join(SRC4, "2026-07-09 17-00-00.mp4"), 3)
make_clip(os.path.join(SRC4, "2026-07-09 17-10-00.mp4"), 8)
rb_log = os.path.join(TMP, "rb_log.csv")
make_log(rb_log, [take("7.1a", "1", "1", "3", "x"),
                  take("7.2a", "1", "2", "8", "x")])
p = run_cli("propose", "--source", SRC4, "--log", rb_log, "--out", OUT4)
check("rollback propose ok", p.returncode == 0)
os.makedirs(OUT4, exist_ok=True)
with io.open(os.path.join(OUT4, "7.2a"), "w") as f:
    f.write("blocker")            # folder path occupied by a FILE -> copy #2 fails
p = run_cli("apply", "--proposal", os.path.join(OUT4, "match_proposal.csv"),
            "--md5", "off")
check("mid-apply failure exits nonzero with rollback message",
      p.returncode == 1 and "rolled back" in (p.stdout + p.stderr))
check("rollback removed the file copied before the failure",
      not os.path.isfile(os.path.join(OUT4, "7.1a",
                                      "7.1a_T1_good_MAIN-sceneext_17-00-00.mp4")))

print("\n[R2 regressions]")
# same-channel duplicates at the same second -> deterministic _dupN names
dup_take = {"shot_id": "9.1a", "take": "T1", "quality": "good"}
dup_ev = {"files": [
    {"name": "a.mp4", "channel": "MAIN", "time": "14-00-00"},
    {"name": "CH1_x.mp4", "channel": "CH1", "time": "14-00-00"},
    {"name": "CH1_y.mp4", "channel": "CH1", "time": "14-00-00"},
]}
_, names = sm.canonical_names(dup_take, dup_ev, sm.DEFAULT_CHANNEL_LABELS)
check("same-second duplicate channel names are unique",
      len(set(names)) == 3 and any("_dup2" in n for n in names))

# pre-existing .part beside a destination refuses apply (never ours to delete)
part_block = os.path.join(OUT3, "6.1a",
                          "6.1a_T1_good_CUSTOM-label_16-00-00.mp4.part")
os.remove(os.path.join(OUT3, "6.1a", "6.1a_T1_good_CUSTOM-label_16-00-00.mp4"))
with io.open(part_block, "w") as f:
    f.write("stale")
p = run_cli("apply", "--proposal", prop3, "--md5", "off")
check("stale .part beside dest refuses apply",
      p.returncode == 1 and "stale .part" in (p.stdout + p.stderr))
check("stale .part untouched", os.path.isfile(part_block))
os.remove(part_block)

# _is_within: drive-root parent + cross-drive
drive_root = os.path.splitdrive(os.path.abspath(TMP))[0] + os.sep
check("_is_within handles drive-root parent", sm._is_within(TMP, drive_root))
other = "Q:\\nowhere" if not drive_root.lower().startswith("q") else "R:\\nowhere"
check("_is_within cross-drive = not within", not sm._is_within(other, drive_root))

print("\n[atomicity / guards]")
p = run_cli("propose", "--source", SRC2, "--log", amb_log, "--out", OUT2)
check("re-propose leaves a .bak of the prior proposal",
      p.returncode == 2 and os.path.isfile(prop2 + ".bak"))
p = run_cli("propose", "--source", SRC2, "--log", amb_log, "--out", SRC2)
check("--out inside --source refused", p.returncode == 1)

shutil.rmtree(TMP, ignore_errors=True)
print(f"\n==== {_PASS} passed, {_FAIL} failed ====")
sys.exit(1 if _FAIL else 0)
