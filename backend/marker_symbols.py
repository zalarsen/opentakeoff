"""Symbols counted from the estimator's own Count markers: demolition counts and the untagged-fixture audit.

Copyright (C) 2026 zalarsen (github.com/zalarsen). Part of OpenTakeoff, AGPL-3.0 (see LICENSE and NOTICE).

WHY. The symbol sweep (symbol_sweep / electrical_symbols) is seeded on ONE instance or on the sheet's legend. Two
electrical jobs have neither a clean seed nor a legend row:

- DEMOLITION. Demo plans draw every fixture and device being removed in dashed or full-tone linework, existing-to-
  remain in half-tone, with no tags and usually no demo legend. An estimator who already counted one demo sheet by
  hand in Bluebeam (Count markups "Demo Lights", "Demo Devices") has taught every shape on it. Each marker that lands
  on a clean glyph becomes a template, in all 8 rotations/mirrors; the templates are then searched on the other
  demo sheets. Dashed symbols are many short dashes: glyphs join items whose boxes are within GAP points.
- UNTAGGED FIXTURES. count_takeoff counts every fixture that carries its mark. A fixture drawn with no tag ("re-install
  existing fixture, see keynote") is invisible to it. ``fixture_audit`` learns each mark's symbol from the glyph
  beside its own tags, searches the sheet for those shapes and lists the ones with no tag on the same drawing, with
  the keynote numbers next to them. It reports; it never changes a count.

Matching is over the PDF's own vector items (pdfdoc.shared_drawings), never a picture, so it does not work on a
scanned sheet. On a hand-counted demo set, learning from one floor's markers found most of the next floor's, and
missed only shapes that never appear on the floor it learned from.

Pure geometry; no model, no network.
"""
from __future__ import annotations

import collections
import json
import math
import re
from dataclasses import dataclass, field

import pdfdoc

DIHEDRAL = ((1, 0, 0, 1), (0, -1, 1, 0), (-1, 0, 0, -1), (0, 1, -1, 0),
            (-1, 0, 0, 1), (0, 1, 1, 0), (1, 0, 0, -1), (0, -1, -1, 0))
DARK = (0.0, 0.35)        # tone band (max RGB channel) of demo / new-work linework
GREY = (0.4, 0.75)        # half-tone existing-to-remain
GAP = 2.5                 # pt: items this close join one glyph (dashes of one symbol)
MAX_ITEM = 60.0           # pt: longer items are walls / runs, never part of a symbol
MAX_SYMBOL = 48.0         # pt: bigger glyphs are not one symbol (thin linear fixtures may run 2.5x longer)
TOL = 0.8                 # pt: item position / size tolerance
MIN_SCORE = 0.8           # share of template items found (0.7 let half-matching look-alikes through)
MAX_EXTRA = 0.6           # share of ink inside the box the template does not explain -> flagged
NEAR_TAG = 42.0           # audit: a symbol this close to a tag is that tag's symbol
KEYNOTE_RADIUS = 70.0
TAGGED_SHARE = 0.5        # audit: share of a shape's copies that must be some tag's nearest symbol


# ── ink ───────────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(slots=True)
class Item:
    kind: str
    x0: float
    y0: float
    x1: float
    y1: float
    cx: float
    cy: float
    w: float
    h: float


def _tone(color):
    return max(color) if color else None


def ink_items(page, band=DARK, maxlen=MAX_ITEM) -> list[Item]:
    """Stroked/filled vector items whose colour is in the tone band and that are short enough to belong to a symbol.
    Annotation appearances (the markers themselves) are coloured and fall outside a grey/black band."""
    lo, hi = band
    out = []
    for d in pdfdoc.shared_drawings(page, styles=True):
        t = _tone(d.get("color")) if d.get("color") else _tone(d.get("fill"))
        if t is None or not (lo <= t <= hi):
            continue
        for it in d["items"]:
            k = it[0]
            if k == "l":
                xs, ys = (it[1][0], it[2][0]), (it[1][1], it[2][1])
            elif k == "c":
                xs, ys = (it[1][0], it[2][0], it[3][0], it[4][0]), (it[1][1], it[2][1], it[3][1], it[4][1])
            elif k == "re":
                r = it[1]
                xs, ys = (r[0], r[2]), (r[1], r[3])
            elif k == "qu":
                q = it[1]
                pts = [q[i] for i in range(4)]
                xs, ys = [p[0] for p in pts], [p[1] for p in pts]
                k = "re"
            else:
                continue
            x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
            if max(x1 - x0, y1 - y0) > maxlen:
                continue
            out.append(Item(k, x0, y0, x1, y1, (x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0))
    return out


class Grid:
    def __init__(self, items, cell=12.0):
        self.cell, self.items, self.g = cell, items, collections.defaultdict(list)
        for i, it in enumerate(items):
            self.g[(int(it.cx // cell), int(it.cy // cell))].append(i)

    def near(self, x, y, r):
        c, g, items, out = self.cell, self.g, self.items, []
        for gx in range(int((x - r) // c), int((x + r) // c) + 1):
            for gy in range(int((y - r) // c), int((y + r) // c) + 1):
                for i in g.get((gx, gy), ()):
                    it = items[i]
                    if -r <= it.cx - x <= r and -r <= it.cy - y <= r:
                        out.append(i)
        return out


@dataclass
class Glyph:
    idx: list
    bbox: tuple

    @property
    def cx(self):
        return (self.bbox[0] + self.bbox[2]) / 2

    @property
    def cy(self):
        return (self.bbox[1] + self.bbox[3]) / 2

    @property
    def w(self):
        return self.bbox[2] - self.bbox[0]

    @property
    def h(self):
        return self.bbox[3] - self.bbox[1]


def glyphs(items: list[Item], gap=GAP) -> list[Glyph]:
    """Connected groups of items (union-find over boxes within ``gap``)."""
    par = list(range(len(items)))

    def find(i):
        while par[i] != i:
            par[i] = par[par[i]]
            i = par[i]
        return i

    cell, grid = 20, collections.defaultdict(list)
    for i, it in enumerate(items):
        for gx in range(int((it.x0 - gap) // cell), int((it.x1 + gap) // cell) + 1):
            for gy in range(int((it.y0 - gap) // cell), int((it.y1 + gap) // cell) + 1):
                grid[(gx, gy)].append(i)
    for lst in grid.values():
        for a in range(len(lst)):
            A = items[lst[a]]
            for b in range(a + 1, len(lst)):
                B = items[lst[b]]
                if A.x0 - gap <= B.x1 and B.x0 - gap <= A.x1 and A.y0 - gap <= B.y1 and B.y0 - gap <= A.y1:
                    ra, rb = find(lst[a]), find(lst[b])
                    if ra != rb:
                        par[ra] = rb
    groups = collections.defaultdict(list)
    for i in range(len(items)):
        groups[find(i)].append(i)
    out = []
    for g in groups.values():
        out.append(Glyph(g, (min(items[i].x0 for i in g), min(items[i].y0 for i in g),
                             max(items[i].x1 for i in g), max(items[i].y1 for i in g))))
    return out


# ── templates ─────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Template:
    subject: str
    parts: list                  # [(kind, dx, dy, w, h)] about the centre
    size: tuple
    source: str = ""
    variants: list = field(default_factory=list)

    def build(self):
        seen, self.variants = set(), []
        for a, b, c, d in DIHEDRAL:
            v = []
            for k, dx, dy, w, h in self.parts:
                nw, nh = (w, h) if b == 0 else (h, w)
                v.append((k, round(a * dx + b * dy, 1), round(c * dx + d * dy, 1), round(nw, 1), round(nh, 1)))
            key = tuple(sorted(v))
            if key not in seen:
                seen.add(key)
                self.variants.append(v)
        return self

    def signature(self):
        return min(tuple(sorted((k, round(dx), round(dy), round(w), round(h)) for k, dx, dy, w, h in v))
                   for v in self.variants)

    def to_json(self):
        return {"subject": self.subject, "size": [round(v, 1) for v in self.size], "source": self.source,
                "parts": [[k, round(a, 2), round(b, 2), round(c, 2), round(d, 2)] for k, a, b, c, d in self.parts]}

    @classmethod
    def from_json(cls, j):
        return cls(j["subject"], [tuple(p) for p in j["parts"]], tuple(j["size"]), j.get("source", "")).build()


def template_from_glyph(items, g: Glyph, subject, source="") -> Template:
    return Template(subject, [(items[i].kind, items[i].cx - g.cx, items[i].cy - g.cy, items[i].w, items[i].h)
                              for i in g.idx], (g.w, g.h), source).build()


def canonical_subjects(names) -> dict:
    """Hand-typed subjects drift ('GFCi' / 'GFCI'): each spelling -> the most used one."""
    groups = collections.defaultdict(collections.Counter)
    for n in names:
        groups[n.strip().lower()][n] += 1
    return {n: groups[n.strip().lower()].most_common(1)[0][0] for n in names}


def learn(page, markers, sheet="", band=DARK, max_size=MAX_SYMBOL, min_items=3):
    """markers: [(subject, (x, y))] in page points (top-left origin). Returns (templates, report)."""
    items = ink_items(page, band)
    gl = [g for g in glyphs(items) if len(g.idx) >= min_items]
    owner = collections.defaultdict(list)
    rep = {"used": 0, "no_glyph": [], "merged": [], "too_big": []}
    for subj, (x, y) in markers:
        inside = [g for g in gl if g.bbox[0] - 2 <= x <= g.bbox[2] + 2 and g.bbox[1] - 2 <= y <= g.bbox[3] + 2]
        if not inside:
            rep["no_glyph"].append([sheet, subj, round(x), round(y)])
            continue
        g = min(inside, key=lambda g: g.w * g.h)
        owner[id(g)].append((subj, g))
    temps, sigs = [], {}
    rep["same_shape"] = []        # one shape under two conditions' markers on this sheet: [sheet, first, second, signature]
    for lst in owner.values():
        g = lst[0][1]
        if len(lst) > 1:
            rep["merged"].append([sheet] + [s for s, _ in lst])
            continue
        thin = min(g.w, g.h) <= 12 and max(g.w, g.h) <= 2.5 * max_size      # a linear fixture
        if max(g.w, g.h) > max_size and not thin:
            rep["too_big"].append([sheet, lst[0][0], round(g.w), round(g.h)])
            continue
        t = template_from_glyph(items, g, lst[0][0], f"{sheet}@{round(g.cx)},{round(g.cy)}")
        s = t.signature()
        if s not in sigs:
            sigs[s] = t.subject
            temps.append(t)
            rep["used"] += 1
        elif sigs[s] != t.subject:
            rep["same_shape"].append([sheet, sigs[s], t.subject, s])
    return temps, rep


# ── matching ──────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class Detection:
    subject: str
    x: float
    y: float
    score: float
    template: str
    size: tuple
    extra_ink: float = 0.0
    flags: list = field(default_factory=list)

    def to_json(self):
        return {"subject": self.subject, "x": round(self.x, 1), "y": round(self.y, 1), "score": round(self.score, 2),
                "size": [round(v, 1) for v in self.size], **({"flags": self.flags} if self.flags else {})}


def _key(k, w, h):
    return (k, round(w), round(h))


def match(page, templates: list[Template], band=DARK, tol=TOL, min_score=MIN_SCORE, max_extra=MAX_EXTRA):
    items = ink_items(page, band)
    if not items or not templates:
        return []
    grid = Grid(items)
    by_key = collections.defaultdict(list)
    for i, it in enumerate(items):
        for dw in (-1, 0, 1):
            for dh in (-1, 0, 1):
                by_key[(it.kind, round(it.w) + dw, round(it.h) + dh)].append(i)
    raw = []
    for t in templates:
        for var in t.variants:
            n = len(var)
            # anchor on the template items whose size is RAREST on the sheet: a dashed symbol's dashes match
            # thousands of other dashes, its one circle only a few hundred (5x faster on demo sheets, same matches)
            anchors = sorted(var, key=lambda p: len(by_key.get(_key(p[0], p[3], p[4]), ())))[:3]
            need = math.ceil(min_score * n)
            vw = max(abs(dx) + w / 2 for _, dx, _, w, _ in var) * 2
            vh = max(abs(dy) + h / 2 for _, _, dy, _, h in var) * 2
            tried = set()
            for ak, adx, ady, aw, ah in anchors:
                for i in by_key.get(_key(ak, aw, ah), ()):
                    it = items[i]
                    if abs(it.w - aw) > tol or abs(it.h - ah) > tol:
                        continue
                    cx, cy = it.cx - adx, it.cy - ady
                    kk = (round(cx), round(cy))
                    if kk in tried:
                        continue
                    tried.add(kk)
                    used, miss = set(), 0
                    for k, dx, dy, w, h in var:
                        px, py = cx + dx, cy + dy
                        hit = False
                        for j in grid.near(px, py, tol + 0.5):
                            o = items[j]
                            if j in used or o.kind != k:
                                continue
                            if abs(o.cx - px) <= tol and abs(o.cy - py) <= tol and abs(o.w - w) <= tol + 0.4 \
                                    and abs(o.h - h) <= tol + 0.4:
                                used.add(j)
                                hit = True
                                break
                        if not hit:
                            miss += 1
                            if n - miss < need:
                                break
                    if n - miss < need:
                        continue
                    inside = [j for j in grid.near(cx, cy, max(vw, vh) / 2)
                              if abs(items[j].cx - cx) <= vw / 2 - 0.5 and abs(items[j].cy - cy) <= vh / 2 - 0.5]
                    extra = len(set(inside) - used) / max(len(inside), 1) if inside else 0.0
                    raw.append(Detection(t.subject, cx, cy, len(used) / n, t.source, (vw, vh), extra))
    raw.sort(key=lambda d: (-(d.score - 0.5 * d.extra_ink), -d.size[0] * d.size[1]))
    kept: list[Detection] = []
    for d in raw:
        r = max(3.0, 0.45 * min(d.size))
        if any(abs(k.x - d.x) <= r and abs(k.y - d.y) <= r for k in kept):
            continue
        # a smaller template inside an already-kept bigger symbol is part of that symbol
        if any(abs(k.x - d.x) <= k.size[0] / 2 and abs(k.y - d.y) <= k.size[1] / 2
               and k.size[0] * k.size[1] > 1.5 * d.size[0] * d.size[1] for k in kept):
            continue
        if d.extra_ink > max_extra:
            d.flags.append("extra_ink(%.0f%%)" % (100 * d.extra_ink))
        kept.append(d)
    return kept


def count(dets) -> dict:
    return dict(sorted(collections.Counter(d.subject for d in dets).items()))


def compare(dets, markers, radius=9.0) -> dict:
    """Pair detections with the estimator's markers (same subject, nearest; a marker anywhere on a linear fixture
    counts). matched / missed (marker, no detection) / extra (detection, no marker)."""
    left = list(range(len(dets)))
    matched, missed = 0, []
    for subj, (x, y) in markers:
        best, bd = None, 1e9
        for i in left:
            d = dets[i]
            if d.subject != subj:
                continue
            dd = math.hypot(d.x - x, d.y - y)
            inbox = abs(d.x - x) <= d.size[0] / 2 + 2 and abs(d.y - y) <= d.size[1] / 2 + 2
            if (dd <= radius or inbox) and dd < bd:
                best, bd = i, dd
        if best is None:
            missed.append([subj, round(x), round(y)])
        else:
            left.remove(best)
            matched += 1
    return {"markers": len(markers), "matched": matched, "missed": missed,
            "extra": [[dets[i].subject, round(dets[i].x), round(dets[i].y), round(dets[i].score, 2)] for i in left]}


def save_library(path, templates, band=DARK, note=""):
    with open(path, "w") as f:
        json.dump({"version": 1, "band": list(band), "note": note, "templates": [t.to_json() for t in templates]}, f)


def load_library(path):
    with open(path) as f:
        j = json.load(f)
    return [Template.from_json(t) for t in j["templates"]], tuple(j.get("band", DARK))


# ── untagged-fixture audit ────────────────────────────────────────────────────────────────────────────────────────
def _edge_dist(b, x, y):
    return math.hypot(max(b[0] - x, 0, x - b[2]), max(b[1] - y, 0, y - b[3]))


def tag_words(page, marks):
    """Whole-word fixture tags of ``marks`` on the sheet, at the modal tag text height (title-block and view-title
    text of the same letters is a size outlier)."""
    ws = [w for w in pdfdoc.words(page) if w[4] in marks]
    if not ws:
        return []
    modal = collections.Counter(round(w[3] - w[1], 1) for w in ws).most_common(1)[0][0]
    return [w for w in ws if modal and abs((w[3] - w[1]) - modal) / modal <= 0.25]


def fixture_audit(page, marks, band=DARK) -> dict:
    """Symbols of the marks' own shapes with no tag on the same drawing, and tags with no symbol beside them."""
    marks = set(marks)
    tags = tag_words(page, marks)
    if not tags:
        return {"tags": 0, "symbol_shapes": 0, "untagged_symbols": [], "tags_without_symbol": []}
    words = pdfdoc.words(page)
    items = ink_items(page, band)
    gl = [g for g in glyphs(items) if len(g.idx) >= 3 and 5 <= max(g.w, g.h) <= MAX_SYMBOL]
    # a shape with text inside is a keynote hexagon, tag box or room tag, not a fixture
    centres = [((w[0] + w[2]) / 2, (w[1] + w[3]) / 2) for w in words]
    cell = collections.defaultdict(list)
    for x, y in centres:
        cell[(int(x // 50), int(y // 50))].append((x, y))

    def has_text(b):
        for gx in range(int(b[0] // 50), int(b[2] // 50) + 1):
            for gy in range(int(b[1] // 50), int(b[3] // 50) + 1):
                if any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for x, y in cell.get((gx, gy), ())):
                    return True
        return False

    gl = [g for g in gl if not has_text(g.bbox)]
    ggrid = collections.defaultdict(list)
    for g in gl:
        ggrid[(int(g.cx // 50), int(g.cy // 50))].append(g)

    def near(x, y, r):
        return [g for gx in range(int((x - r) // 50), int((x + r) // 50) + 1)
                for gy in range(int((y - r) // 50), int((y + r) // 50) + 1) for g in ggrid.get((gx, gy), ())]

    tag_glyph, by_mark = {}, collections.defaultdict(list)
    for n, w in enumerate(tags):
        cx, cy = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
        c = [(_edge_dist(g.bbox, cx, cy), g) for g in near(cx, cy, NEAR_TAG)
             if not (g.bbox[0] <= w[2] and w[0] <= g.bbox[2] and g.bbox[1] <= w[3] and w[1] <= g.bbox[3])]
        c = [p for p in c if p[0] <= NEAR_TAG]
        if c:
            g = min(c, key=lambda p: p[0])[1]
            tag_glyph[n] = g
            by_mark[w[4]].append(g)
    sig_marks, sig_t = collections.defaultdict(collections.Counter), {}
    for m, gs in by_mark.items():
        for g in gs:
            t = template_from_glyph(items, g, m)
            s = t.signature()
            sig_marks[s][m] += 1
            sig_t.setdefault(s, t)
    temps = []
    for s, c in sig_marks.items():
        if sum(c.values()) < 2:           # a one-off glyph beside a tag is clutter
            continue
        t = sig_t[s]
        t.subject = "/".join(m for m, _ in c.most_common())
        temps.append(t)
    dets = match(page, temps, band, min_score=0.95)
    # a symbol may be one end of a long linear fixture whose tag sits mid-length: judge "has a tag" on the whole
    # connected drawing the symbol belongs to
    loose = [g for g in glyphs(ink_items(page, band, maxlen=700)) if max(g.w, g.h) <= 700]
    nums = [w for w in words if re.fullmatch(r"\d{1,2}", w[4])]
    tc = [((w[0] + w[2]) / 2, (w[1] + w[3]) / 2) for w in tags]
    def tagged(d):
        if any(math.hypot(x - d.x, y - d.y) <= NEAR_TAG + max(d.size) / 2 for x, y in tc):
            return True
        body = [g for g in loose if g.bbox[0] <= d.x <= g.bbox[2] and g.bbox[1] <= d.y <= g.bbox[3]]
        return bool(body) and any(_edge_dist(min(body, key=lambda g: g.w * g.h).bbox, x, y) <= NEAR_TAG
                                  for x, y in tc)

    # a shape that the tags seldom point at (an occupancy sensor that sat closest to a fixture tag twice) is not a
    # fixture shape: keep a shape only if at least TAGGED_SHARE of its copies are the nearest symbol of some tag
    owned = [(g.cx, g.cy) for g in tag_glyph.values()]
    share = collections.defaultdict(lambda: [0, 0])
    for d in dets:
        share[d.subject][0] += any(math.hypot(x - d.x, y - d.y) <= max(d.size) / 2 for x, y in owned)
        share[d.subject][1] += 1
    dropped = {s for s, (k, n) in share.items() if k < TAGGED_SHARE * n}
    flags = [(d, tagged(d)) for d in dets]
    untagged = []
    for d, t in flags:
        if t or d.subject in dropped:
            continue
        kn = sorted((math.hypot((w[0] + w[2]) / 2 - d.x, (w[1] + w[3]) / 2 - d.y), w[4]) for w in nums)
        ms = d.subject.split("/")
        untagged.append({"looks_like": ms[0], "same_symbol_as": ms[1:], "x": round(d.x), "y": round(d.y),
                         "score": round(d.score, 2), "extra_ink": round(d.extra_ink, 2), "nearby_numbers": [k for dd, k in kn if dd <= KEYNOTE_RADIUS][:3]})
    # a tag with no small symbol beside it may still label a linear fixture or a track (a long line); only a tag with
    # no fixture linework near it at all is reported
    def bare(w):
        return not any(_edge_dist(g.bbox, (w[0] + w[2]) / 2, (w[1] + w[3]) / 2) <= NEAR_TAG and len(g.idx) >= 1
                       and not (g.bbox[0] <= w[2] and w[0] <= g.bbox[2] and g.bbox[1] <= w[3] and w[1] <= g.bbox[3])
                       for g in loose)
    no_symbol = [{"mark": w[4], "x": round((w[0] + w[2]) / 2), "y": round((w[1] + w[3]) / 2)}
                 for n, w in enumerate(tags) if n not in tag_glyph and bare(w)]
    return {"tags": len(tags), "symbol_shapes": len(temps) - len(dropped), "untagged_symbols": untagged,
            "tags_without_symbol": no_symbol}
