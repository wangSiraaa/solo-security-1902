"""离线验色复验 / offline colour re-verification.

The publication flow in this repo already proves *attribution* (which edition a
loose piece came from) and *localisation* (where it was cut).  This module adds
the missing step in the brief: proof that the mixed clay itself meets a colour
tolerance, done entirely offline from trial photographs.

Vocabulary (brief -> code)
--------------------------
    版次 version          : a signed edition with an approved finite set of
                            base materials and a calibration book
    方向 orientation      : mirror/rotation of the reading window
    小窗 window           : small sampling window left in the named original
                            cell ("验色小窗")
    校准册 calibration    : black/white reference readings under THIS lamp that
                            turn a grey value into an integer intensity
    试拍图 trial photo    : grey value read from an aligned window
    试灯 trial lamp       : coefficient vector over spectral bands
    测量区间 interval     : inclusive integer intensity range for one lamp
    基料 material         : non-negative integer vector over spectral bands
    配方 recipe           : non-negative integer part counts c_i, sum = total
    总向量 total          : sum_i c_i * material_i
    读数 reading          : dot(light, total)
    展灯 exhibit lamp     : a second lamp + tolerance the exhibitor supplies
                            only after the trial shots are complete

The point of the exercise is the *honesty* structure, so the verdicts are kept
apart rather than collapsed into pass/fail:

    APPROVED      every compatible recipe meets the exhibit tolerance
    PROVEN_FAIL   every compatible recipe is out of tolerance on some band
    MIXED         some compatible recipes pass, some fail -> list two recipes
                  and send back for another trial shot
    CONFLICT      no compatible recipe exists although the trial set is complete
                  -> the readings contradict the approved book
    WAIT_PHOTO    a needed second-lamp trial photo is missing -> wait, and no
                  substitution from another batch is allowed
    INVALID       lamp / sample id / calibration do not line up, or a
                  substituted batch

Two internal routes are provided, matching the brief's "either route":

    enumerate(...)        -> materialise the whole compatible recipe set once,
                             save a reusable "内底单" for many cabinet lamps
    range_query(...) /
    verify(...)           -> branch-and-bound; keep the measurement/recipe
                             relation, answer a queried band's range plus
                             witnesses without storing the full table

Both routes return the same verdict and the same traceability back to the
window (which named cell) and the lamp (which calibration) that produced it.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

NEG_INF = -10 ** 18
POS_INF = 10 ** 18

APPROVED = "APPROVED"
PROVEN_FAIL = "PROVEN_FAIL"
MIXED = "MIXED"
CONFLICT = "CONFLICT"
WAIT_PHOTO = "WAIT_PHOTO"
INVALID = "INVALID"


class ConfigError(ValueError):
    """The edition book / calibration / lamp list is malformed."""


class VerificationError(ValueError):
    """Trial lamp, sample id, calibration or batch do not line up."""


class SearchLimitExceeded(RuntimeError):
    """Branch-and-bound exceeded its node budget."""


class _Stop(Exception):
    """Internal: stop iteration early but cleanly."""


# ---------------------------------------------------------------------------
# Orientation and window alignment
# ---------------------------------------------------------------------------
_ORIENTATIONS = ("normal", "mirror_x", "mirror_y", "rot180")


def _orient_rect(rect, orientation, plate):
    """Map an original window rect through a declared orientation.

    The archive print is the same plate seen flipped/rotated, so a window left
    at ``rect`` on the named plate appears at the correspondingly mirrored
    position.  Coordinates stay inside the plate.
    """
    if orientation not in _ORIENTATIONS:
        raise ConfigError("unknown orientation: %r" % (orientation,))
    pw, ph = plate
    x0, y0, x1, y1 = rect
    if orientation == "normal":
        return x0, y0, x1, y1
    if orientation == "mirror_x":
        return pw - x1, y0, pw - x0, y1
    if orientation == "mirror_y":
        return x0, ph - y1, x1, ph - y0
    return pw - x1, ph - y1, pw - x0, ph - y0   # rot180


def _plate_size(book):
    return tuple(book.raw.get("plate_size") or (10 ** 9, 10 ** 9))


def window_transform(window: Dict[str, Any], plate) -> Tuple[int, int, int, int]:
    """Return the actual (x0, y0, x1, y1) of a declared window."""
    return _orient_rect(window["rect"], window.get("orientation", "normal"),
                        plate)


def resolve_window(book, window: Dict[str, Any]) -> Tuple[int, int, int, int]:
    """Find the actual window position from the sample and check it matches.

    The sample carries a window *name* (the named original cell), an
    orientation and the observed rect.  We recover the book's window for that
    name, apply the orientation, and require the observed rect to agree -- so
    "version, orientation and actual window position" are all cross-checked.
    """
    name = (window or {}).get("name")
    if not name:
        raise VerificationError("trial window has no named cell")
    try:
        nominal = book.window(name)["rect"]
    except ConfigError:
        raise VerificationError(
            "window %r is not a named cell of version %r"
            % (name, book.version))
    orientation = window.get("orientation", "normal")
    expected = _orient_rect(nominal, orientation, _plate_size(book))
    observed = window.get("rect")
    if observed is not None and tuple(int(v) for v in observed) != expected:
        raise VerificationError(
            "window %r orientation %r should appear at %r, but the sample "
            "shows %r" % (name, orientation, list(expected), observed))
    return expected


def _inside_plate(rect, plate):
    x0, y0, x1, y1 = rect
    pw, ph = plate
    return 0 <= x0 and 0 <= y0 and x1 <= pw and y1 <= ph


def _mean_grey(img, rect, step=2):
    """Mean luminance over a rectangle, sampling every `step` px."""
    x0, y0, x1, y1 = rect
    total = 0
    n = 0
    for y in range(y0, y1, step):
        row = img.pixels[y]
        for x in range(x0, x1, step):
            r, g, b = row[x]
            total += (299 * r + 587 * g + 114 * b) // 1000
            n += 1
    return (total / n) if n else 0.0


def _check_photo_meta(book, photo, lamp_cal_id, expected_sample):
    """Every trial shot must name a real sample, a real window cell and the
    calibration id it was signed under; all three must agree."""
    if photo.get("sample_id") != expected_sample:
        raise VerificationError(
            "photo %r is for sample %r, not %r"
            % (photo.get("id"), photo.get("sample_id"), expected_sample))
    window = photo.get("window") or {}
    rect = resolve_window(book, window)
    lamp = photo.get("lamp")
    if "lamps" in window and lamp not in window["lamps"]:
        raise VerificationError(
            "window %r is not read under lamp %r"
            % (window.get("name"), lamp))
    if photo.get("calibration") != lamp_cal_id:
        raise VerificationError(
            "photo %r used calibration %r but lamp %r is signed under %r"
            % (photo.get("id"), photo.get("calibration"), lamp, lamp_cal_id))
    return window, rect


# ---------------------------------------------------------------------------
# Calibration: grey value -> integer intensity under one lamp
# ---------------------------------------------------------------------------
def calibrated_intensity(grey: float, calib: Dict[str, Any]) -> int:
    """Map a grey value to an integer intensity via a signed linear reference.

    `calib` holds black/white grey anchors (``black_grey``, ``white_grey``) and
    the integer intensity they span (``black_intensity``, ``white_intensity``).
    """
    black_g = calib["black_grey"]
    white_g = calib["white_grey"]
    black_i = calib["black_intensity"]
    white_i = calib["white_intensity"]
    if white_g == black_g:
        raise ConfigError("calibration has a zero grey span")
    frac = (grey - black_g) / (white_g - black_g)
    val = black_i + frac * (white_i - black_i)
    return int(round(val))


# ---------------------------------------------------------------------------
# Edition book: materials, calibration, sample windows
# ---------------------------------------------------------------------------
def _as_ints(vec, what):
    out = [int(v) for v in vec]
    if any(v < 0 for v in out):
        raise ConfigError("%s has a negative entry: %r" % (what, vec))
    return out


class EditionBook:
    """A version's approved finite material set, calibration and windows.

    ``book`` shape::

        {
          "version": "v1",
          "bands": 2,
          "total_parts": 3,
          "materials": {"P": [8, 2], "Q": [2, 8]},
          "calibration": {
             "LW": {"bands": 2, "black_grey": 0.0, "white_grey": 100.0,
                    "black_intensity": 0, "white_intensity": 10},
             "LN": {...}
          },
          "windows": [
             {"name": "cell_A1", "rect": [10, 20, 30, 40],
              "orientation": "normal", "sample_id": "S1",
              "lamps": ["LW", "LN"]}
          ],
          "lamps": {"LW": [1, 1], "LN": [1, 0]}
        }
    """

    def __init__(self, book: Dict[str, Any]):
        self.raw = book
        self.version = str(book.get("version", "unnamed"))
        self.bands = int(book["bands"])
        self.total_parts = int(book["total_parts"])
        mats = book.get("materials") or {}
        if not mats:
            raise ConfigError("edition book lists no materials")
        self.materials: Dict[str, List[int]] = {}
        for name, vec in mats.items():
            v = _as_ints(vec, "material %r" % name)
            if len(v) != self.bands:
                raise ConfigError(
                    "material %r has %d bands, book declares %d"
                    % (name, len(v), self.bands))
            self.materials[name] = v
        self.calibration = dict(book.get("calibration") or {})
        if not self.calibration:
            raise ConfigError("edition book has no calibration")
        for cid, cal in self.calibration.items():
            if int(cal.get("bands", self.bands)) != self.bands:
                raise ConfigError("calibration %r band count mismatch" % cid)
        self.windows = list(book.get("windows") or [])
        self.lamps = dict(book.get("lamps") or {})
        for lid, vec in self.lamps.items():
            v = _as_ints(vec, "lamp %r" % lid)
            if len(v) != self.bands:
                raise ConfigError("lamp %r band count mismatch" % lid)
            self.lamps[lid] = v
        self._names = list(self.materials)
        self._vecs = [self.materials[n] for n in self._names]

    # -- material / recipe helpers -----------------------------------------
    def total_vector(self, counts: Sequence[int]) -> List[int]:
        vec = [0] * self.bands
        for c, m in zip(counts, self._vecs):
            for b in range(self.bands):
                vec[b] += c * m[b]
        return vec

    def reading(self, lamp_vec: Sequence[int], counts: Sequence[int]) -> int:
        total = self.total_vector(counts)
        return sum(lamp_vec[b] * total[b] for b in range(self.bands))

    def recipes(self, limit: Optional[int] = None) -> Iterable[Tuple[int, ...]]:
        """All non-negative integer part-counts summing to total_parts."""
        n = self.total_parts
        k = len(self._names)
        counts = [0] * k

        def rec(i, left):
            if i == k - 1:
                counts[i] = left
                yield tuple(counts)
                return
            for v in range(left + 1):
                counts[i] = v
                yield from rec(i + 1, left - v)

        return rec(0, n)

    def recipe_named(self, counts) -> Dict[str, int]:
        return {name: int(c) for name, c in zip(self._names, counts)}

    # -- windows -----------------------------------------------------------
    def window(self, name: str) -> Dict[str, Any]:
        for w in self.windows:
            if w.get("name") == name:
                return w
        raise ConfigError("no window named %r in book %r" % (name, self.version))


# ---------------------------------------------------------------------------
# Filters on recipes
# ---------------------------------------------------------------------------
class _Constraints:
    """A compact set of integer-vector constraints for branch-and-bound.

    Two kinds:
      * band bounds:   L <= total[b] <= U
      * lamp ranges:   lo <= dot(lamp, total) <= hi   (measured intervals)
    """

    __slots__ = ("band_lo", "band_hi", "lamp_terms")

    def __init__(self, bands, band_lo=None, band_hi=None, lamp_terms=None):
        self.band_lo = list(band_lo) if band_lo else [0] * bands
        self.band_hi = list(band_hi) if band_hi else [POS_INF] * bands
        self.lamp_terms = list(lamp_terms or [])   # (vec, lo, hi, tag)

    def partial_sum(self, book, choices, bands):
        """Sum vectors over chosen counts so far."""
        acc = [0] * bands
        for c, name in zip(choices, book._names):
            m = book.materials[name]
            for b in range(bands):
                acc[b] += c * m[b]
        return acc

    def partial_reading(self, lamp_vec, book, choices):
        acc = 0
        for c, name in zip(choices, book._names):
            m = book.materials[name]
            acc += c * sum(lamp_vec[b] * m[b] for b in range(len(lamp_vec)))
        return acc

    def feasible_prefix(self, book, choices, remaining):
        """Prune a prefix using per-band min/max achievable, ignoring ordering.

        Returns True if some completion of this prefix could still satisfy all
        band and lamp constraints; False if it provably cannot.
        """
        bands = book.bands
        acc = self.partial_sum(book, choices, bands)
        # Each remaining part can pick any material; per band the min/max
        # contribution is `remaining * min/max material band`.
        for b in range(bands):
            lo = acc[b] + remaining * min(m[b] for m in book._vecs)
            hi = acc[b] + remaining * max(m[b] for m in book._vecs)
            if hi < self.band_lo[b] or lo > self.band_hi[b]:
                return False
        for (lamp_vec, lo, hi, _tag) in self.lamp_terms:
            base_lo = base_hi = self.partial_reading(lamp_vec, book, choices)
            per = [sum(lamp_vec[b] * m[b] for b in range(bands))
                   for m in book._vecs]
            base_lo += remaining * min(per)
            base_hi += remaining * max(per)
            if base_hi < lo or base_lo > hi:
                return False
        return True


def _enumerate_constrained(book, constraints, limit=None):
    """Yield every recipe satisfying constraints; branch-and-bound on prefix."""
    k = len(book._names)
    n = book.total_parts
    counts = [0] * k
    emitted = 0

    def rec(i, left):
        nonlocal emitted
        if i == k - 1:
            counts[i] = left
            if constraints is None or _satisfies(book, constraints, counts):
                yield tuple(counts)
                emitted += 1
                if limit is not None and emitted >= limit:
                    raise _Stop
            return
        for v in range(left + 1):
            counts[i] = v
            if constraints is not None and not constraints.feasible_prefix(
                    book, counts[:i + 1], left - v):
                continue
            yield from rec(i + 1, left - v)

    try:
        yield from rec(0, n)
    except _Stop:
        return


def _satisfies(book, constraints, counts):
    total = book.total_vector(counts)
    for b in range(book.bands):
        if total[b] < constraints.band_lo[b] or total[b] > constraints.band_hi[b]:
            return False
    for (lamp_vec, lo, hi, _tag) in constraints.lamp_terms:
        r = sum(lamp_vec[b] * total[b] for b in range(book.bands))
        if r < lo or r > hi:
            return False
    return True


# ---------------------------------------------------------------------------
# Trial photographs -> measured intervals
# ---------------------------------------------------------------------------
def read_trial_photo(photo: Dict[str, Any], img, book: EditionBook,
                     expected_sample: Optional[str] = None) -> Dict[str, Any]:
    """Read one trial shot into a calibrated integer interval.

    `photo` declares: id, sample_id, lamp, calibration, window{name,rect,
    orientation}, interval (the acceptance band the studio noted) and
    optional `step` for the mean.  The returned record carries the grey value,
    the integer reading and the full provenance (which window cell, which
    lamp/calibration) so a rejection can cite the source square.
    """
    sample = expected_sample if expected_sample is not None \
        else photo.get("sample_id")
    lamp = photo["lamp"]
    if lamp not in book.lamps:
        raise VerificationError("photo uses unknown lamp %r" % (lamp,))
    cal_id = photo.get("calibration")
    if cal_id not in book.calibration:
        raise VerificationError(
            "photo names calibration %r not in book" % (cal_id,))
    window, rect = _check_photo_meta(book, photo, cal_id, sample)
    if not _inside_plate(rect, _plate_size(book)):
        raise VerificationError(
            "photo %r window %r (orientation %r) leaves the plate"
            % (photo.get("id"), window.get("rect"),
               window.get("orientation", "normal")))
    grey = _mean_grey(img, rect, int(photo.get("step", 2)))
    value = calibrated_intensity(grey, book.calibration[cal_id])
    lo, hi = photo["interval"]
    ok = lo <= value <= hi
    return {
        "photo_id": photo.get("id"),
        "sample_id": sample,
        "lamp": lamp,
        "light_vector": list(book.lamps[lamp]),
        "calibration": cal_id,
        "window": {"name": window.get("name"),
                   "cell_rect": list(rect),
                   "orientation": window.get("orientation", "normal")},
        "grey": round(grey, 3),
        "integer_intensity": value,
        "interval": [int(lo), int(hi)],
        "interval_satisfied": ok,
        # provenance: exactly which source square produced this reading
        "source": "%s@%s/%s" % (window.get("name"), lamp, cal_id),
    }


def intervals_from_photos(photos: Iterable[Dict[str, Any]]) -> List[Dict]:
    """Group already-read trial photos into per-lamp inclusive intervals.

    A lamp measured twice must agree; disagreement is a verification error.
    """
    by_lamp: Dict[str, Dict[str, Any]] = {}
    for p in photos:
        lamp = p["lamp"]
        lo, hi = p["interval"]
        rec = by_lamp.get(lamp)
        if rec is None:
            by_lamp[lamp] = {"lamp": lamp, "lo": lo, "hi": hi,
                             "photo_ids": [p["photo_id"]],
                             "intensities": [p["integer_intensity"]],
                             "sample_id": p.get("sample_id"),
                             "sources": [p.get("source")]}
        else:
            if (lo, hi) != (rec["lo"], rec["hi"]):
                raise VerificationError(
                    "lamp %r measured with conflicting intervals %r vs %r"
                    % (lamp, (rec["lo"], rec["hi"]), (lo, hi)))
            if p.get("sample_id") is not None and \
                    rec.get("sample_id") is not None and \
                    p["sample_id"] != rec["sample_id"]:
                raise VerificationError(
                    "lamp %r measured on two samples %r and %r"
                    % (lamp, rec["sample_id"], p["sample_id"]))
            rec["photo_ids"].append(p["photo_id"])
            rec["intensities"].append(p["integer_intensity"])
            rec["sources"].append(p.get("source"))
    return list(by_lamp.values())


def build_constraints(book: EditionBook, measured: Iterable[Dict[str, Any]]):
    """Turn measured per-lamp intervals into constraint terms."""
    terms = []
    for m in measured:
        lamp = m["lamp"]
        if lamp not in book.lamps:
            raise VerificationError("measured lamp %r unknown" % (lamp,))
        terms.append((list(book.lamps[lamp]), int(m["lo"]), int(m["hi"]),
                      lamp))
    return _Constraints(book.bands, lamp_terms=terms)


# ---------------------------------------------------------------------------
# Compatibility checks
# ---------------------------------------------------------------------------
def coherent(book: EditionBook, measured: Iterable[Dict[str, Any]],
             limit: int = 1) -> List[Tuple[int, ...]]:
    """Compatible recipes for the measured intervals (up to `limit`)."""
    cons = build_constraints(book, measured)
    return list(_enumerate_constrained(book, cons, limit=limit))


def diagnose_conflict(book: EditionBook, measured: Iterable[Dict[str, Any]]):
    """Explain an empty compatible set: which measured lamp cannot be met.

    Returns a list of per-lamp diagnostics with the reachable integer range
    across all recipes, so a CONFLICT is never reported as a bare failure.
    """
    measured = list(measured)
    cons = build_constraints(book, measured)
    records = []
    for m in measured:
        lamp_vec = list(book.lamps[m["lamp"]])
        vals = [book.reading(lamp_vec, r) for r in book.recipes()]
        records.append({
            "lamp": m["lamp"],
            "measured_interval": [m["lo"], m["hi"]],
            "reachable_range": [min(vals), max(vals)],
            "can_meet": min(vals) <= m["hi"] and max(vals) >= m["lo"],
        })
    any_meet = any(r["can_meet"] for r in records)
    return {"coherent": bool(coherent(book, measured, limit=1)),
            "per_lamp": records,
            "note": ("no recipe meets even one measured lamp"
                     if not any_meet else
                     "each lamp is reachable alone; the combination conflicts")}


# ---------------------------------------------------------------------------
# Exhibit lamp verdict
# ---------------------------------------------------------------------------
def _allowed_bounds(bound):
    """Normalise an allowed band bound.

    ``None`` or ``[None, None]`` -> uncounted (no constraint).
    A single number -> exact equality.
    A pair -> inclusive ``(lo, hi)``, either side may be ``None`` for open.
    """
    if bound is None:
        return None
    if isinstance(bound, (int, float)):
        return (bound, bound)
    lo, hi = bound
    if lo is None and hi is None:
        return None
    return (NEG_INF if lo is None else lo, POS_INF if hi is None else hi)


def exhibit_evaluate(book: EditionBook, counts, exhibit: Dict[str, Any]):
    """Evaluate one recipe's total under the exhibit lamp's tolerance.

    A band's tolerance may be ``None`` / ``[null, null]`` to mean the exhibit
    lamp does not count that band.
    """
    vec = exhibit.get("light")
    if vec is None:
        raise ConfigError("exhibit lamp has no 'light' vector")
    vec = _as_ints(vec, "exhibit light")
    if len(vec) != book.bands:
        raise ConfigError("exhibit light band count mismatch")
    allowed = exhibit.get("allowed") or []
    if len(allowed) != book.bands:
        raise ConfigError("exhibit allowed band count mismatch")
    total = book.total_vector(counts)
    read = [vec[b] * total[b] for b in range(book.bands)]
    failures = []
    for b in range(book.bands):
        bounds = _allowed_bounds(allowed[b])
        if bounds is None:
            continue
        lo, hi = bounds
        if not (lo <= read[b] <= hi):
            failures.append({"band": b, "value": read[b],
                             "allowed": [lo, hi]})

    return {"total": total, "band_readings": read,
            "pass": not failures, "failures": failures}


def _describe_recipe(book, counts):
    return {"parts": book.recipe_named(counts),
            "total_vector": book.total_vector(counts)}


def recheck_witness(book: EditionBook, counts, measured) -> Dict[str, Any]:
    """Re-verify one recipe instance against the original trial lamps.

    Every witness returned to the clerk is accompanied by this block, so an
    instance is never handed over without showing it still reproduces each
    measured interval (and from which lamp).
    """
    rows = []
    all_ok = True
    for m in measured:
        vec = list(book.lamps[m["lamp"]])
        value = sum(vec[b] * book.total_vector(counts)[b]
                    for b in range(book.bands))
        ok = int(m["lo"]) <= value <= int(m["hi"])
        all_ok = all_ok and ok
        rows.append({"lamp": m["lamp"], "reading": value,
                     "interval": [int(m["lo"]), int(m["hi"])], "ok": ok,
                     "source": m.get("sources")})
    return {"ok": all_ok, "per_lamp": rows}


def _witness(book, counts, measured, exhibit=None):
    w = _describe_recipe(book, counts)
    w["recheck_trials"] = recheck_witness(book, counts, measured)
    if exhibit is not None:
        w["exhibit"] = exhibit_evaluate(book, counts, exhibit)
    return w


def check_trial_batch(measured, expected_sample: Optional[str] = None,
                      exhibit: Optional[Dict[str, Any]] = None):
    """Reject a substituted batch / foreign sample before any verdict.

    * all measured lamps must come from one sample id;
    * that id must match the expected sample, if one is declared;
    * the exhibit order may name ``batch`` and it must match too.
    Returns the common sample id.
    """
    ids = {(m.get("sample_id") or "<unnamed>") for m in measured}
    if len(ids) > 1:
        raise VerificationError(
            "measured lamps mix samples %s; a missing shot must wait for "
            "its own piece, not borrow another batch" % sorted(ids))
    common = next(iter(ids)) if ids else None
    if expected_sample is not None and common != expected_sample:
        raise VerificationError(
            "trial photos are for sample %r, expected %r"
            % (common, expected_sample))
    if exhibit and exhibit.get("batch") is not None and common is not None \
            and exhibit["batch"] != common:
        raise VerificationError(
            "exhibit order names batch %r but trial photos are sample %r"
            % (exhibit["batch"], common))
    return common


def _trial_plan(trials, measured):
    """Distinguish "deliberately white-only" from "dual-lamp, one missing".

    ``trial_plan`` comes from the exhibit order; if it names only the white
    lamp then a white-only trial is complete by design.  If it names a second
    lamp and that photo is absent, it is a genuine missing shot.
    """
    seen = {m["lamp"] for m in measured}
    return {
        "planned": list(trials),
        "measured": sorted(seen),
        "missing": [l for l in trials if l not in seen],
        "white_only_by_design": list(trials) == ["LW"],
        "dual_incomplete": "LN" in trials and "LN" not in seen,
    }


def verify(book: EditionBook, measured, exhibit,
           limit_recipe_scan: Optional[int] = None,
           expected_sample: Optional[str] = None) -> Dict[str, Any]:
    """End-to-end verdict: trialled recipes vs the exhibit tolerance.

    * if the measured lamps mix samples, or do not match the expected sample
      and exhibit batch -> VerificationError (no substitution)
    * if trial set is incomplete (a declared lamp has no photo) -> WAIT_PHOTO
    * if no compatible recipe -> CONFLICT (with diagnostics)
    * else all pass -> APPROVED; all fail -> PROVEN_FAIL; mixed -> MIXED with
      two named recipes to send back.
    """
    measured = list(measured)
    sample = check_trial_batch(measured, expected_sample=expected_sample,
                               exhibit=exhibit)
    trials = list(exhibit.get("required_trials") or [])
    missing = [l for l in trials if l not in {m["lamp"] for m in measured}]
    if missing:
        return {"verdict": WAIT_PHOTO,
                "sample_id": sample,
                "trial_plan": _trial_plan(trials, measured),
                "missing_trials": missing,
                "measured_lamps": [m["lamp"] for m in measured],
                "note": "a needed trial shot is missing; wait for the piece "
                        "and do not substitute another batch"}

    cons = build_constraints(book, measured)
    compat = list(_enumerate_constrained(book, cons, limit=limit_recipe_scan))
    if not compat:
        diag = diagnose_conflict(book, measured)
        return {"verdict": CONFLICT,
                "sample_id": sample,
                "trial_plan": _trial_plan(trials, measured),
                "diagnostics": diag,
                "compatible_count": 0,
                "trial_solvable": False,
                "note": "trial set complete but no compatible recipe exists"}

    failures = []
    for counts in compat:
        ev = exhibit_evaluate(book, counts, exhibit)
        if not ev["pass"]:
            failures.append((counts, ev))
    n_pass = len(compat) - len(failures)

    base = {
        "verdict": None,
        "sample_id": sample,
        "trial_plan": _trial_plan(trials, measured),
        "compatible_count": len(compat),
        "compatible_pass": n_pass,
        "compatible_fail": len(failures),
        "exhibit": {"light": list(exhibit["light"]),
                    "allowed": [list(a) for a in exhibit["allowed"]]},
        "measured": measured,
        "recipe_scan_limit_hit": (limit_recipe_scan is not None
                                  and len(compat) == limit_recipe_scan),
    }
    if n_pass == len(compat):
        base["verdict"] = APPROVED
        witness = compat[0]
        base["witness"] = _witness(book, witness, measured,
                                   exhibit=exhibit)
        base["trial_solvable"] = True
        return base
    if n_pass == 0:
        base["verdict"] = PROVEN_FAIL
        witness, ev = failures[0]
        base["witness"] = _witness(book, witness, measured, exhibit=exhibit)
        base["trial_solvable"] = True
        return base
    base["verdict"] = MIXED
    good = next(c for c in compat
                if exhibit_evaluate(book, c, exhibit)["pass"])
    bad = failures[0][0]
    base["send_back"] = [
        _witness(book, good, measured, exhibit=exhibit),
        _witness(book, bad, measured, exhibit=exhibit),
    ]
    base["trial_solvable"] = True
    base["note"] = ("two compatible recipes disagree under the exhibit lamp; "
                    "send both back and request a re-trial")
    return base


# ---------------------------------------------------------------------------
# Integration with the existing mark-based attribution / localisation
# ---------------------------------------------------------------------------
def _rotation_label(A):
    """Describe A (piece->original) as a 90-degree rotation, plus mirror flag."""
    import math
    a00, a01 = A[0]
    a10, a11 = A[1]
    ang = math.degrees(math.atan2(a10, a00)) % 360.0
    k = int(round(ang / 90.0)) % 4
    det = a00 * a11 - a01 * a10
    mirrored = det < 0
    if mirrored:
        ang = math.degrees(math.atan2(-a10, a00)) % 360.0
        k = int(round(ang / 90.0)) % 4
    if mirrored and k == 0:
        label = "mirror_x"
    elif mirrored and k == 2:
        label = "mirror_y"
    elif not mirrored:
        label = "rot%d" % (k * 90) if k else "normal"
    else:
        label = "mirror_rot%d" % (k * 90)
    return {"rotation_deg": k * 90, "mirrored": mirrored, "orientation": label}


def recover_piece_alignment(img, manifest, min_marks=1):
    """From a trial image, recover (version/edition, direction, affine).

    Uses the same signed mark registry as the attribution verifier: decoded
    CRC-valid marks must be registered for their claimed edition, then the
    mark basis yields the piece->original affine.  Returns ``None`` when no
    registered mark can be read (the shot cannot be aligned, so no reading may
    be invented from it).
    """
    from . import detect, layout as layout_mod
    from .common import BLOCK

    findings = detect.detect_marks(img)
    valid = [f for f in findings if f["crc_ok"] and f["corner_ok"]]
    by_pair: Dict[Tuple[int, int], List[Dict]] = {}
    for f in valid:
        by_pair.setdefault((f["comp"], f["edition"]), []).append(f)
    best = None
    for (comp, edition), fs in by_pair.items():
        try:
            tiles = layout_mod.manifest_tiles(manifest, comp, edition)
        except KeyError:
            continue
        verified = [f for f in fs if f["tile"] in tiles]
        if len(verified) < min_marks:
            continue
        lay = {"cell": BLOCK,
               "marks": [{"tile": t, "block": b} for t, b in tiles.items()]}
        A, b, info = detect.solve_piece_to_original(verified, lay)
        if A is None:
            continue
        cand = {"comp": comp, "edition": edition, "affine": (A, b),
                "localisation": info, "n_marks": len(verified),
                "direction": _rotation_label(A)}
        if best is None or cand["n_marks"] > best["n_marks"]:
            best = cand
    return best


def _map_original_rect_to_piece(A, b, rect):
    """Map an original-space rect to a piece-space bbox via piece->orig A,b."""
    from . import detect
    inv = detect.invert_map(A, b)
    if inv is None:
        raise VerificationError("degenerate piece->original map")
    x0, y0, x1, y1 = rect
    xs, ys = [], []
    for (ox, oy) in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
        px = inv[0][0] * (ox - b[0]) + inv[0][1] * (oy - b[1])
        py = inv[1][0] * (ox - b[0]) + inv[1][1] * (oy - b[1])
        xs.append(px)
        ys.append(py)
    return (int(round(min(xs))), int(round(min(ys))),
            int(round(max(xs))), int(round(max(ys))))


def read_trial_from_piece(photo, img, book, alignment,
                          expected_sample=None):
    """Read a trial shot from the raw piece image, using a recovered alignment.

    The named window lives at a fixed original position; the recovered affine
    places it on the piece.  That mapped rect is the actual window position
    (小窗实位); its mean grey, passed through the lamp's signed black/white
    calibration, becomes the integer intensity.
    """
    sample = expected_sample if expected_sample is not None \
        else photo.get("sample_id")
    if photo.get("sample_id") != sample:
        raise VerificationError(
            "photo %r is for sample %r, not %r"
            % (photo.get("id"), photo.get("sample_id"), sample))
    lamp = photo["lamp"]
    if lamp not in book.lamps:
        raise VerificationError("photo uses unknown lamp %r" % (lamp,))
    cal_id = photo.get("calibration")
    if cal_id not in book.calibration:
        raise VerificationError("photo names unknown calibration %r" % (cal_id,))
    window = photo.get("window") or {}
    name = window.get("name")
    if not name:
        raise VerificationError("trial photo %r names no window cell"
                                % (photo.get("id"),))
    try:
        nominal = book.window(name)["rect"]
    except ConfigError:
        raise VerificationError("window %r is not a cell of version %r"
                                % (name, book.version))
    if "lamps" in window and lamp not in window["lamps"]:
        raise VerificationError("window %r is not read under lamp %r"
                                % (name, lamp))
    A, b = alignment["affine"]
    rect = _map_original_rect_to_piece(A, b, nominal)
    grey = _mean_grey(img, rect, int(photo.get("step", 2)))
    value = calibrated_intensity(grey, book.calibration[cal_id])
    lo, hi = photo["interval"]
    direction = alignment.get("direction") or {}
    return {
        "photo_id": photo.get("id"),
        "sample_id": sample,
        "lamp": lamp,
        "light_vector": list(book.lamps[lamp]),
        "calibration": cal_id,
        "version": book.version,
        "comp": alignment.get("comp"),
        "edition": alignment.get("edition"),
        "direction": direction,
        "window": {"name": name, "cell_rect_piece": list(rect),
                   "cell_rect_original": list(nominal)},
        "grey": round(grey, 3),
        "integer_intensity": value,
        "interval": [int(lo), int(hi)],
        "interval_satisfied": lo <= value <= hi,
        "source": "%s@%s/%s (%s)" % (
            name, lamp, cal_id, direction.get("orientation", "?")),
    }


# ---------------------------------------------------------------------------
# Band range + instance (for the "either route" requirement)
# ---------------------------------------------------------------------------
def range_query(book: EditionBook, measured, band: int,
                need_min=True, need_max=True,
                limit_recipe_scan: Optional[int] = None) -> Dict[str, Any]:
    """Range of a queried band over all compatible recipes, plus instances.

    Runs after the trial shots (no exhibit lamp needed).  With branch-and-bound
    this never materialises the full recipe table, so it stays usable when the
    total part count is large.
    """
    if not (0 <= band < book.bands):
        raise ConfigError("band %r out of range" % (band,))
    cons = build_constraints(book, measured)
    lo_val, lo_rec = POS_INF, None
    hi_val, hi_rec = NEG_INF, None
    count = 0
    scans = 0
    for counts in _enumerate_constrained(book, cons):
        scans += 1
        total = book.total_vector(counts)
        v = total[band]
        count += 1
        if need_min and v < lo_val:
            lo_val, lo_rec = v, counts
        if need_max and v > hi_val:
            hi_val, hi_rec = v, counts
        if limit_recipe_scan is not None and scans >= limit_recipe_scan:
            break
    if count == 0:
        return {"band": band, "compatible_count": 0, "range": None,
                "verdict": CONFLICT,
                "diagnostics": diagnose_conflict(book, measured)}
    truncated = (limit_recipe_scan is not None and scans >= limit_recipe_scan)
    return {
        "band": band,
        "range": [lo_val if need_min else None, hi_val if need_max else None],
        "compatible_count": count,
        "truncated": truncated,
        "min_witness": (dict(_describe_recipe(book, lo_rec), band_band=lo_val)
                        if lo_rec else None),
        "max_witness": (dict(_describe_recipe(book, hi_rec), band_band=hi_val)
                        if hi_rec else None),
        "note": ("scan capped at %d recipes; range may be wider"
                 % limit_recipe_scan) if truncated else None,
    }


# ---------------------------------------------------------------------------
# Route 1: materialise the compatible set once, reuse across cabinets
# ---------------------------------------------------------------------------
def materialise(book: EditionBook, measured) -> Dict[str, Any]:
    """Save the full compatible recipe set as a reusable "内底单"."""
    cons = build_constraints(book, measured)
    recipes = [tuple(r) for r in _enumerate_constrained(book, cons)]
    totals = [book.total_vector(r) for r in recipes]
    return {
        "version": book.version,
        "bands": book.bands,
        "total_parts": book.total_parts,
        "material_names": list(book._names),
        "measured": measured,
        "compatible_count": len(recipes),
        "recipes": [{"parts": list(r),
                     "total_vector": list(t)}
                    for r, t in zip(recipes, totals)],
    }


def verify_from_materialised(book: EditionBook, materialised, exhibit,
                             required_trials=None,
                             expected_sample=None):
    """Reuse a saved compatible set against a fresh exhibit lamp."""
    if materialised["version"] != book.version:
        raise VerificationError("materialised set is from another version")
    measured = list(materialised.get("measured", []))
    sample = check_trial_batch(measured, expected_sample=expected_sample,
                               exhibit=exhibit)
    if int(materialised["compatible_count"]) == 0:
        return {"verdict": CONFLICT, "sample_id": sample,
                "trial_plan": _trial_plan(
                    list(required_trials or exhibit.get("required_trials")
                         or []), measured),
                "diagnostics": diagnose_conflict(book, measured),
                "note": "saved set holds no compatible recipe"}
    trials = list(required_trials or exhibit.get("required_trials") or [])
    missing = [l for l in trials if l not in {m["lamp"] for m in measured}]
    if missing:
        return {"verdict": WAIT_PHOTO, "sample_id": sample,
                "trial_plan": _trial_plan(trials, measured),
                "missing_trials": missing,
                "note": "a needed trial shot is missing"}
    vec = _as_ints(exhibit["light"], "exhibit light")
    allowed = [list(a) if a is not None else None
               for a in exhibit["allowed"]]
    passes, fails = [], []
    for rec in materialised["recipes"]:
        counts = tuple(rec["parts"])
        total = rec["total_vector"]
        read = [vec[b] * total[b] for b in range(book.bands)]
        ok = True
        for b in range(book.bands):
            bounds = _allowed_bounds(allowed[b])
            if bounds is not None and not (bounds[0] <= read[b] <= bounds[1]):
                ok = False
                break
        payload = {"parts": dict(zip(book._names, counts)),
                   "total_vector": list(total),
                   "band_readings": read}
        (passes if ok else fails).append(payload)
    base = {"compatible_count": len(passes) + len(fails),
            "compatible_pass": len(passes),
            "compatible_fail": len(fails),
            "sample_id": sample,
            "trial_plan": _trial_plan(trials, measured),
            "measured": measured,
            "exhibit": {"light": vec, "allowed": allowed}}
    if not fails:
        base["verdict"] = APPROVED
        base["witness"] = passes[0]
        base["trial_solvable"] = True
    elif not passes:
        base["verdict"] = PROVEN_FAIL
        base["witness"] = fails[0]
        base["trial_solvable"] = True
    else:
        base["verdict"] = MIXED
        base["send_back"] = [passes[0], fails[0]]
        base["trial_solvable"] = True
        base["note"] = ("two compatible recipes disagree under the exhibit "
                        "lamp; send both back for a re-trial")
    return base
