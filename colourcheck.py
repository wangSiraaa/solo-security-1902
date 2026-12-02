#!/usr/bin/env python3
"""colourcheck.py -- 离线验色复验入口 (offline colour re-verification).

This sits beside the attribution verifier (``verify.py``): that one proves
*which edition* a loose piece is; this one proves the *mixed clay* is within a
colour tolerance, entirely offline, from trial photographs.

    # 1) trial shots already read to calibrated intervals
    python3 colourcheck.py --book book.json --trials trials.json \
                           --exhibit exhibit.json --out out/colour

    # 2) trial shots as raw images: recover version/direction/window position
    #    from the piece itself, then calibrate (needs the signed manifest)
    python3 colourcheck.py --book book.json --trials trials.json \
                           --exhibit exhibit.json --issuance out/issuance

    # 3) reusable "内底单": materialise the compatible set once, then apply a
    #    fresh exhibit lamp without rescanning
    python3 colourcheck.py --book book.json --trials trials.json \
                           --materialise out/colour/ledger.json
    python3 colourcheck.py --book book.json \
                           --materialised out/colour/ledger.json \
                           --exhibit exhibit.json --out out/colour

Trials JSON::

    {"sample_id": "S1",
     "photos": [
       {"id": "p_lw", "sample_id": "S1", "lamp": "LW",
        "calibration": "LW", "window": {"name": "cell_A1"},
        "interval": [10, 10], "image": "out/trials/LW.png"},
       ...
     ]}

A photo with ``image`` is read via the edition marks (window grey -> signed
black/white calibration -> integer intensity).  Without ``image`` the stated
``interval`` is taken as the externally-calibrated measurement.
"""
import argparse
import os
import sys

from platedoc import colour
from platedoc.iohelp import load_json, save_json, ensure_dir
from platedoc.pngcodec import read_png
from platedoc import layout as layout_mod


def _load_manifest(issuance):
    if not issuance:
        return None
    man = load_json(os.path.join(issuance, "edition_manifest.json"))
    sig = open(os.path.join(issuance, "edition_manifest.sig")).read().strip()
    if not layout_mod.verify_manifest(man, sig):
        raise SystemExit("manifest signature did not verify")
    return man


def _read_photos(book, trials, manifest):
    measured = []
    traces = []
    sample = trials.get("sample_id")
    for photo in trials.get("photos", []):
        img_path = photo.get("image")
        if img_path:
            if manifest is None:
                raise SystemExit(
                    "photo %r asks to read an image but no --issuance given"
                    % (photo.get("id"),))
            img = read_png(img_path)
            align = colour.recover_piece_alignment(img, manifest)
            if align is None:
                raise SystemExit(
                    "photo %r: no registered edition mark -> cannot align the "
                    "window (do not invent a reading)" % (photo.get("id"),))
            rec = colour.read_trial_from_piece(photo, img, book, align,
                                               expected_sample=sample)
        else:
            # pre-calibrated measurement: still verify ids/calibration/window
            lamp = photo["lamp"]
            if lamp not in book.lamps:
                raise SystemExit("photo uses unknown lamp %r" % (lamp,))
            cal = photo.get("calibration")
            if cal not in book.calibration:
                raise SystemExit("photo names unknown calibration %r" % (cal,))
            if photo.get("sample_id") != sample:
                raise SystemExit("photo %r is from another sample"
                                 % (photo.get("id"),))
            window = photo.get("window") or {}
            rect = colour.resolve_window(book, window)
            lo, hi = photo["interval"]
            rec = {
                "photo_id": photo.get("id"), "sample_id": sample,
                "lamp": lamp, "light_vector": list(book.lamps[lamp]),
                "calibration": cal, "version": book.version,
                "window": {"name": window.get("name"),
                           "cell_rect_original": list(rect),
                           "orientation": window.get("orientation",
                                                     "normal")},
                "integer_intensity": None, "interval": [int(lo), int(hi)],
                "interval_satisfied": True,
                "source": "%s@%s/%s (pre-calibrated)"
                          % (window.get("name"), lamp, cal),
            }
        measured.append(rec)
        traces.append({"lamp": rec["lamp"], "window": rec["window"]["name"],
                       "calibration": rec["calibration"],
                       "source": rec["source"]})
    grouped = colour.intervals_from_photos(measured)
    return measured, grouped, traces


def main(argv=None):
    ap = argparse.ArgumentParser(description="离线验色复验 / colour re-check")
    ap.add_argument("--book", required=True)
    ap.add_argument("--trials")
    ap.add_argument("--exhibit")
    ap.add_argument("--issuance", default=None)
    ap.add_argument("--out", default="out/colour")
    ap.add_argument("--materialise", default=None,
                    help="write the compatible set as a reusable ledger")
    ap.add_argument("--materialised", default=None,
                    help="reuse a previously materialised ledger")
    ap.add_argument("--sample", default=None,
                    help="expected sample/batch id (guards substitution)")
    args = ap.parse_args(argv)

    book = colour.EditionBook(load_json(args.book))
    report = {"version": book.version,
              "materials": book.materials,
              "lamps": book.lamps}
    measured = None

    if args.materialise or args.materialised:
        if args.materialised and not args.exhibit:
            raise SystemExit("--materialised needs --exhibit to evaluate")
        if args.materialised:
            ledger = load_json(args.materialised)
            report["ledger"] = args.materialised
            report["ledger_compatible"] = ledger.get("compatible_count")
            exhibit = load_json(args.exhibit)
            try:
                res = colour.verify_from_materialised(
                    book, ledger, exhibit, expected_sample=args.sample)
            except colour.VerificationError as e:
                raise SystemExit("rejected: %s" % e)
            report["result"] = res
        else:
            if not args.trials:
                raise SystemExit("--materialise needs --trials")
            trials = load_json(args.trials)
            manifest = _load_manifest(args.issuance)
            measured, grouped, traces = _read_photos(book, trials, manifest)
            ledger = colour.materialise(book, grouped)
            out = ensure_dir(os.path.dirname(os.path.abspath(args.materialise))
                             or ".")
            save_json(args.materialise, ledger)
            report["measured"] = measured
            report["trace"] = traces
            report["ledger"] = args.materialise
            report["ledger_compatible"] = ledger["compatible_count"]
            # optional immediate exhibit evaluation
            if args.exhibit:
                exhibit = load_json(args.exhibit)
                report["result"] = colour.verify_from_materialised(
                    book, ledger, exhibit, expected_sample=args.sample)
    else:
        if not args.trials or not args.exhibit:
            raise SystemExit("need --trials and --exhibit (or --materialise)")
        trials = load_json(args.trials)
        manifest = _load_manifest(args.issuance)
        measured, grouped, traces = _read_photos(book, trials, manifest)
        exhibit = load_json(args.exhibit)
        # range query for a queried band (before the exhibit lamp is used)
        band = exhibit.get("query_band")
        if band is not None:
            report["range_query"] = colour.range_query(book, grouped, band)
        try:
            report["result"] = colour.verify(
                book, grouped, exhibit,
                expected_sample=args.sample)
        except colour.VerificationError as e:
            raise SystemExit("rejected: %s" % e)
        report["measured"] = measured
        report["trace"] = traces

    out = ensure_dir(args.out)
    save_json(os.path.join(out, "colour_report.json"), report)

    res = report.get("result") or {}
    print("验色复验完成 / colour re-verification complete")
    print("  version:", book.version,
          "| compatible:", res.get("compatible_count"),
          "| pass/fail:", res.get("compatible_pass"),
          "/", res.get("compatible_fail"))
    print("  verdict:", res.get("verdict"))
    if res.get("trial_plan"):
        tp = res["trial_plan"]
        print("  trials:", tp["planned"], "measured:", tp["measured"],
              "| white-only-by-design:", tp["white_only_by_design"],
              "| dual-incomplete:", tp["dual_incomplete"])
    for t in report.get("trace", []):
        print("  source: %-28s <- %s" % (t["source"], t["lamp"]))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    raise SystemExit(main())
