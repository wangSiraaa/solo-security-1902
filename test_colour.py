#!/usr/bin/env python3
"""Tests for the offline colour re-verification (platedoc.colour).

    python3 test_colour.py

Covers every verdict in the brief and both internal routes, plus the honesty
guards (no substitution, white-only vs missing, return-ticket type survives a
change of exhibit lamp, source traceability, trial-solvability flag).
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from platedoc import colour
from platedoc.iohelp import load_json, save_json

FAILED = []


def check(name, cond, detail=""):
    print("[%s] %s %s" % ("ok" if cond else "FAIL", name, detail))
    if not cond:
        FAILED.append(name)


HERE = os.path.dirname(os.path.abspath(__file__))


def _book():
    return colour.EditionBook(load_json(os.path.join(
        HERE, "colour_book_demo.json")))


def _m(lamp, lo, hi, sample="S1", pid=None):
    return {"lamp": lamp, "lo": lo, "hi": hi, "sample_id": sample,
            "photo_ids": [pid or (lamp + "_p")], "sources": [lamp]}


def _ex(required, light, allowed, batch="S1", band=None):
    e = {"required_trials": required, "light": light, "allowed": allowed,
         "batch": batch}
    if band is not None:
        e["query_band"] = band
    return e


# ---------------------------------------------------------------------------
def test_white_only_vs_dual():
    b = _book()
    white = [_m("LW", 10, 10)]
    dual = white + [_m("LN", 8, 8)]

    r_white = colour.verify(b, white, _ex(["LW"], [0, 1], [[0, 0], [0, 3]]))
    check("white-only is a complete trial (not missing a photo)",
          r_white["verdict"] == colour.MIXED
          and r_white["trial_plan"]["white_only_by_design"]
          and not r_white["trial_plan"]["dual_incomplete"],
          r_white["verdict"])
    # both P and Q satisfy the white reading; their band-2 differs -> mixed
    check("white-only: two recipes disagree -> MIXED with two witnesses",
          r_white["verdict"] == colour.MIXED and len(r_white["send_back"]) == 2)
    totals = sorted(tuple(w["total_vector"]) for w in r_white["send_back"])
    check("white-only witnesses are exactly P=(8,2) and Q=(2,8)",
          totals == [(2, 8), (8, 2)], str(totals))

    r_dual = colour.verify(b, dual, _ex(["LW", "LN"], [0, 1], [[0, 0], [0, 3]]))
    check("dual trial pins P -> APPROVED", r_dual["verdict"] == colour.APPROVED)
    check("APPROVED witness is P=(8,2)",
          r_dual["witness"]["total_vector"] == [8, 2],
          str(r_dual["witness"]["total_vector"]))
    check("same signed work but different conclusion under gallery",
          r_white["verdict"] != r_dual["verdict"])


def test_missing_dual_photo():
    b = _book()
    r = colour.verify(b, [_m("LW", 10, 10)],
                      _ex(["LW", "LN"], [0, 1], [[0, 0], [0, 3]]))
    check("dual plan with only white shot -> WAIT_PHOTO",
          r["verdict"] == colour.WAIT_PHOTO)
    check("WAIT_PHOTO records the exact missing lamp",
          r["missing_trials"] == ["LN"])
    check("WAIT_PHOTO flags dual_incomplete, not white-only-by-design",
          r["trial_plan"]["dual_incomplete"]
          and not r["trial_plan"]["white_only_by_design"])
    check("WAIT_PHOTO names no compatible set (nothing adjudicated)",
          "compatible_count" not in r or r.get("compatible_count") is None)


def test_band1_only_from_dual_plate():
    b = _book()
    dual = [_m("LW", 10, 10), _m("LN", 8, 8)]
    r = colour.verify(b, dual, _ex(["LW", "LN"], [1, 0], [[0, 3], [0, 3]]))
    check("dual plate, exhibit counts band 1 only -> PROVEN_FAIL",
          r["verdict"] == colour.PROVEN_FAIL)
    check("PROVEN_FAIL witness shows band-1 value 8 > 3",
          r["witness"]["exhibit"]["band_readings"][0] == 8
          and r["witness"]["exhibit"]["failures"][0]["band"] == 0)


def test_conflict():
    b = _book()
    r = colour.verify(b, [_m("LN", 0, 0)], _ex(["LN"], [0, 1], [[0, 0], [0, 3]]))
    check("no compatible recipe despite complete trial -> CONFLICT",
          r["verdict"] == colour.CONFLICT)
    check("CONFLICT says the trial itself has no solution",
          r["trial_solvable"] is False)
    check("CONFLICT includes per-lamp reachable range diagnostics",
          r["diagnostics"]["per_lamp"]
          and r["diagnostics"]["per_lamp"][0]["reachable_range"] == [2, 8])


def test_no_substitution():
    b = _book()
    try:
        colour.verify(b, [_m("LW", 10, 10, "S1"), _m("LN", 8, 8, "S2")],
                      _ex(["LW", "LN"], [0, 1], [[0, 0], [0, 3]]))
        check("mixing samples is rejected", False)
    except colour.VerificationError as e:
        check("mixing samples is rejected", True, str(e))
    try:
        colour.verify(b, [_m("LW", 10, 10, "S1")],
                      _ex(["LW"], [0, 1], [[0, 0], [0, 3]], batch="S9"))
        check("exhibit batch mismatch is rejected", False)
    except colour.VerificationError as e:
        check("exhibit batch mismatch is rejected", True, str(e))


def test_traceability_and_recheck():
    b = _book()
    dual = [_m("LW", 10, 10), _m("LN", 8, 8)]
    r = colour.verify(b, dual, _ex(["LW", "LN"], [0, 1], [[0, 0], [0, 3]]))
    w = r["witness"]
    check("witness re-checks against every original trial lamp",
          w["recheck_trials"]["ok"]
          and {row["lamp"] for row in w["recheck_trials"]["per_lamp"]}
          == {"LW", "LN"})
    # each measured record carries the source window/lamp/calibration
    check("measured intervals keep their source window + lamp",
          all(m.get("sources") for m in r["measured"]))


def test_range_query_large_total():
    """Range query must answer without materialising the whole table."""
    b = colour.EditionBook({
        "version": "big", "bands": 2, "total_parts": 40,
        "plate_size": [1248, 992],
        "materials": {"P": [8, 2], "Q": [2, 8]},
        "lamps": {"LW": [1, 1], "LN": [1, 0]},
        "calibration": {"LW": {k: v for k, v in [("black_grey", 0),
                                                 ("white_grey", 255),
                                                 ("black_intensity", 0),
                                                 ("white_intensity", 10)]},
                        "LN": {k: v for k, v in [("black_grey", 0),
                                                 ("white_grey", 255),
                                                 ("black_intensity", 0),
                                                 ("white_intensity", 10)]}},
        "windows": [{"name": "cell_A1", "rect": [500, 480, 560, 520],
                     "orientation": "normal", "lamps": ["LW", "LN"]}],
    })
    # LW sums both bands -> always 10*40=400; LN band 0 = 80+6cP
    measured = [_m("LW", 400, 400), _m("LN", 200, 200)]
    rq = colour.range_query(b, measured, 1)
    check("range query finds a band range with no full table",
          rq["range"] == [200, 200] and rq["compatible_count"] == 1,
          str(rq["range"]))
    check("range query returns recheckable instances",
          rq["min_witness"] is not None and rq["max_witness"] is not None)


def test_two_routes_agree():
    b = _book()
    dual = [_m("LW", 10, 10), _m("LN", 8, 8)]
    ex = _ex(["LW", "LN"], [0, 1], [[0, 0], [0, 3]])
    direct = colour.verify(b, dual, ex)
    led = colour.materialise(b, dual)
    reused = colour.verify_from_materialised(b, led, ex)
    check("materialise route agrees with direct route on verdict",
          direct["verdict"] == reused["verdict"] == colour.APPROVED)
    # change exhibit lamp -> return-ticket type must still be discernible
    ex2 = _ex(["LW", "LN"], [1, 0], [[0, 3], [0, 3]])
    reused2 = colour.verify_from_materialised(b, led, ex2)
    check("after changing exhibit lamp, route still distinguishes the type",
          reused2["verdict"] == colour.PROVEN_FAIL
          and reused2["compatible_count"] == 1)


def test_image_path_recovery():
    """Recover version/direction/window position from a real rotated crop."""
    from platedoc import layout, issue
    from platedoc.transforms import crop, transform_piece
    from platedoc.pngcodec import Image

    built = layout.build_manifest(
        [{"comp": 0, "edition": e, "title": ""} for e in range(2)], b"\x77" * 32)
    man = built["manifest"]
    img, placed, _ = issue.render_edition(0, 0)
    rect = (448, 464, 736, 720)
    croprect = rect
    wx0, wy0, wx1, wy1 = 500, 480, 560, 520

    book = colour.EditionBook({
        "version": "v1", "bands": 2, "total_parts": 1,
        "plate_size": [1248, 992],
        "materials": {"P": [8, 2], "Q": [2, 8]},
        "lamps": {"LW": [1, 1], "LN": [1, 0]},
        "calibration": {k: {"black_grey": 20, "white_grey": 235,
                            "black_intensity": 0, "white_intensity": 20}
                        for k in ("LW", "LN")},
        "windows": [{"name": "cell_A1", "rect": [wx0, wy0, wx1, wy1],
                     "orientation": "normal", "lamps": ["LW", "LN"]}],
    })

    all_ok = True
    seen_dirs = set()
    for rot in range(4):
        for lamp, target in (("LW", 10), ("LN", 8)):
            g = round(20 + target / 20 * (235 - 20))
            im = Image(img.width, img.height, [row[:] for row in img.pixels])
            for y in range(wy0, wy1):
                for x in range(wx0, wx1):
                    im.pixels[y][x] = (g, g, g)
            piece = transform_piece(crop(im, *croprect), rotation=rot,
                                    factor=2, quant_bits=8)
            align = colour.recover_piece_alignment(piece, man)
            if align is None:
                all_ok = False
                continue
            seen_dirs.add(align["direction"]["orientation"])
            rec = colour.read_trial_from_piece(
                {"id": "p_" + lamp, "sample_id": "S1", "lamp": lamp,
                 "calibration": lamp, "window": {"name": "cell_A1"},
                 "interval": [target, target]},
                piece, book, align, expected_sample="S1")
            if rec["integer_intensity"] != target or rec["edition"] != 0:
                all_ok = False
    check("version/direction/window recovered for all 4 rotations", all_ok)
    check("all four directions are exercised",
          len(seen_dirs) == 4, str(sorted(seen_dirs)))


def test_entrypoint():
    import subprocess
    here = HERE
    with tempfile.TemporaryDirectory() as d:
        subprocess.check_call(
            [sys.executable, "colourcheck.py",
             "--book", "colour_book_demo.json",
             "--trials", "colour_trials_dual.json",
             "--exhibit", "colour_exhibit_band2.json",
             "--out", d], cwd=here, stdout=subprocess.DEVNULL)
        rep = load_json(os.path.join(d, "colour_report.json"))
        check("CLI: dual trial APPROVED through the entry point",
              rep["result"]["verdict"] == colour.APPROVED)
        check("CLI: trace names the source window + lamp",
              all("cell_A1" in t["source"] for t in rep["trace"]))


def main():
    test_white_only_vs_dual()
    test_missing_dual_photo()
    test_band1_only_from_dual_plate()
    test_conflict()
    test_no_substitution()
    test_traceability_and_recheck()
    test_range_query_large_total()
    test_two_routes_agree()
    test_image_path_recovery()
    test_entrypoint()
    print("\n" + ("ALL COLOUR TESTS PASSED" if not FAILED
                  else "FAILURES: %s" % FAILED))
    return 0 if not FAILED else 1


if __name__ == "__main__":
    raise SystemExit(main())
