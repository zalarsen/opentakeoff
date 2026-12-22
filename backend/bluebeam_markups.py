# Copyright (C) 2026 zalarsen (github.com/zalarsen). Part of OpenTakeoff, AGPL-3.0-only; see LICENSE and NOTICE.
"""Bluebeam Revu markups inside the PDF itself: read an estimator's hand Count markups and quantity callouts, and
write new ones into a COPY of the drawing set so the result opens in Revu as ordinary, editable markups.

bluebeam_import.py reads a Markups List CSV summary. This module reads and writes the markups in the PDF, which is
what a finished hand takeoff actually is when the estimator sends the marked-up set.

How Revu stores them (from Revu 20/21 sets):
- a Count is one /Polygon annotation per marker with /IT /PolygonCount and /CountStyle; every marker of one subject
  on a page is tied together by /GroupNesting [(subject) /NM1 /NM2 ...] and /NumCounts (the group's total).
- a quantity callout is a /FreeText annotation with /IT /FreeTextCallout and a leader line /CL [tip knee end].

Coordinates in and out are the page's unrotated top-left points, the frame pdfdoc.words and pdfdoc.drawings use.
pypdf only (no PyMuPDF): the source file is never written; every write goes to a new file.
"""
from __future__ import annotations

import collections
import datetime as dt
import os
import random
import re
import string
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import (ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject,
                           NumberObject, TextStringObject)

import pdfdoc

AUTHOR = "OpenTakeoff"
COUNT_SIDE = 12.6          # Revu's default square count marker, points
COUNT_PAD = 4.5
# copied from an existing Count markup when the set has one, so the scale and depth units match the user's own
_MEASURE_KEYS = ("/BBMeasure", "/MeasurementTypes", "/Depth", "/DepthUnit", "/CountScale", "/DS")


def _nm() -> str:
    return "".join(random.choice(string.ascii_uppercase) for _ in range(16))


def _pdf_date() -> str:
    n = dt.datetime.now().astimezone()
    off = n.strftime("%z") or "+0000"
    return n.strftime("D:%Y%m%d%H%M%S") + off[:3] + "'" + off[3:] + "'"


def _f(v) -> FloatObject:
    return FloatObject(round(float(v), 4))


def _arr(vals) -> ArrayObject:
    return ArrayObject([_f(v) for v in vals])


def _esc_xml(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _frames(path):
    """Per page: (to_top_left, to_pdf) as callables on points, using pdfdoc's own page frame."""
    doc = pdfdoc.open_pdf(str(path))
    try:
        out = []
        for page in doc:
            m = page.to_unrotated
            inv = ~m
            out.append((lambda x, y, m=m: tuple(pdfdoc.Point(x, y) * m),
                        lambda x, y, m=inv: tuple(pdfdoc.Point(x, y) * m)))
        return out
    finally:
        doc.close()


# ---------------------------------------------------------------------------------------------------------- reading

def _is_count(o) -> bool:
    return o.get("/Subtype") == "/Polygon" and "/CountStyle" in o


def read_counts(path, pages=None) -> dict:
    """Hand Count markups: {page_number: {subject: [{"x", "y", "author"}]}} (page numbers from 1)."""
    reader = PdfReader(str(path))
    frames = _frames(path)
    out = {}
    for i, page in enumerate(reader.pages):
        if pages and i + 1 not in pages:
            continue
        subj = collections.defaultdict(list)
        for ref in pdfdoc.annot_list(page):
            o = ref.get_object()
            if not _is_count(o):
                continue
            v = [float(x) for x in o.get("/Vertices") or o["/Rect"]]
            xs, ys = v[0::2], v[1::2]
            x, y = frames[i][0]((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
            subj[str(o.get("/Subj", ""))].append({"x": round(x, 1), "y": round(y, 1), "author": str(o.get("/T", ""))})
        if subj:
            out[i + 1] = dict(subj)
    return out


def read_callouts(path, page: int) -> list[dict]:
    """Callouts on one page (from 1): [{"text", "tip": [x, y], "author", "subject"}]; the tip is where the arrow
    points (the first /CL point)."""
    reader = PdfReader(str(path))
    to_tl = _frames(path)[page - 1][0]
    out = []
    for ref in pdfdoc.annot_list(reader.pages[page - 1]):
        o = ref.get_object()
        if o.get("/Subtype") != "/FreeText":
            continue
        cl = o.get("/CL")
        tip = to_tl(float(cl[0]), float(cl[1])) if cl and len(cl) >= 2 else None
        out.append({"text": str(o.get("/Contents", "")).strip(), "tip": [round(tip[0], 1), round(tip[1], 1)]
                    if tip else None, "author": str(o.get("/T", "")), "subject": str(o.get("/Subj", ""))})
    return out


def schedule_rows(path, page: int, marks) -> dict:
    """Where each fixture type's own tag sits in its schedule on ``page``: {mark: {"x0","x1","y"}}. Finds the tags'
    column (the x most of the marks share) and keeps one row per mark. This locates rows for callouts; it does not
    read the schedule's columns."""
    doc = pdfdoc.open_pdf(str(path))
    try:
        words = [w for w in pdfdoc.words(doc[page - 1]) if w[4] in set(marks)]
    finally:
        doc.close()
    if not words:
        return {}
    # count different marks per column, not words: one mark repeated down a notes column must not outvote the tag column
    col = collections.Counter(c for _, c in {(w[4], round(w[0] / 6)) for w in words}).most_common(1)[0][0]
    rows = {}
    for w in sorted(words, key=lambda w: w[1]):
        if abs(round(w[0] / 6) - col) <= 1 and w[4] not in rows:
            rows[w[4]] = {"x0": w[0], "x1": w[2], "y": (w[1] + w[3]) / 2}
    return rows


def callout_quantities(path, page: int, marks, author=None) -> dict:
    """Numbers written in callouts pointing at schedule rows: {mark: qty} plus callouts that point at no row."""
    rows = schedule_rows(path, page, marks)
    qty, loose = collections.Counter(), []
    for c in read_callouts(path, page):
        if author and c["author"] != author or not re.fullmatch(r"\d+", c["text"]) or not c["tip"]:
            continue
        tx, ty = c["tip"]
        best = min(rows.items(), key=lambda kv: abs(kv[1]["y"] - ty)
                   + (0 if kv[1]["x0"] - 60 <= tx <= kv[1]["x1"] + 900 else 1000), default=None)
        if best and abs(best[1]["y"] - ty) <= 22:
            qty[best[0]] += int(c["text"])
        else:
            loose.append(c["text"])
    return {"qty": dict(qty), "unmatched_callouts": loose}


# ---------------------------------------------------------------------------------------------------------- writing

def _template(reader, subject=None):
    for page in reader.pages:
        for ref in pdfdoc.annot_list(page):
            o = ref.get_object()
            if _is_count(o) and (subject is None or str(o.get("/Subj", "")) == subject):
                return o
    return None


def _gs(writer, opacity):
    gs = DictionaryObject({NameObject("/Type"): NameObject("/ExtGState"), NameObject("/ca"): _f(opacity),
                           NameObject("/CA"): _f(opacity)})
    return writer._add_object(gs)


def _form(writer, bbox, content: str, resources: DictionaryObject):
    s = DecodedStreamObject()
    s.set_data(content.encode("latin-1"))
    s.update({NameObject("/Type"): NameObject("/XObject"), NameObject("/Subtype"): NameObject("/Form"),
              NameObject("/FormType"): NumberObject(1), NameObject("/BBox"): _arr(bbox),
              NameObject("/Matrix"): _arr([1, 0, 0, 1, -bbox[0], -bbox[1]]), NameObject("/Resources"): resources})
    return writer._add_object(s)


def _annots(page, writer):
    a = page["/Annots"].get_object() if "/Annots" in page else None
    if not isinstance(a, ArrayObject):
        a = page[NameObject("/Annots")] = ArrayObject()
    return a


def _own_annots(writer) -> None:
    """Give every page its own /Annots array. Optimised PDFs can point several pages at ONE array object (all empty
    ones merged): a markup added to one page would then show on all of them."""
    seen = set()
    for page in writer.pages:
        a = page.get("/Annots")
        ref = getattr(a, "idnum", None)
        if ref is None:
            continue
        if ref in seen and isinstance(a.get_object(), ArrayObject):
            page[NameObject("/Annots")] = ArrayObject(list(a.get_object()))
        seen.add(ref)


def _remove(page, test) -> int:
    annots = page.get("/Annots")
    arr = annots.get_object() if annots is not None else None
    if not isinstance(arr, ArrayObject):
        return 0
    keep = [r for r in arr if not test(r.get_object())]
    n = len(arr) - len(keep)
    arr.clear()
    arr.extend(keep)
    return n


def _add_counts(writer, reader, pi, frames, subject, points, rgb, author, template, opacity=0.6):
    page = writer.pages[pi]
    removed = _remove(page, lambda o: _is_count(o) and str(o.get("/Subj", "")) == subject)
    to_pdf = frames[pi][1]
    n = len(points)
    ids = [_nm() for _ in points]
    group = ArrayObject([TextStringObject(subject)] + [NameObject("/" + i) for i in ids])
    now = _pdf_date()
    gs = _gs(writer, opacity)
    col = " ".join(f"{c:.7g}" for c in rgb)
    css = "font:Helvetica 12pt; text-align:left; line-height:13.8pt; color:#000000"
    annots = _annots(page, writer)
    for (x, y), nm in zip(points, ids):
        px, py = to_pdf(x, y)
        h = COUNT_SIDE / 2
        x0, y0, x1, y1 = px - h, py - h, px + h, py + h
        bbox = [x0 - COUNT_PAD, y0 - COUNT_PAD, x1 + COUNT_PAD, y1 + COUNT_PAD]
        res = DictionaryObject({NameObject("/ProcSet"): ArrayObject([NameObject("/PDF")]),
                                NameObject("/ExtGState"): DictionaryObject({NameObject("/BBGS"): gs})})
        ap = _form(writer, bbox, "/BBGS gs %s RG 0 w %s rg %.4f %.4f m %.4f %.4f l %.4f %.4f l %.4f %.4f l h f "
                   % (col, col, x0, y0, x1, y0, x1, y1, x0, y1), res)
        d = DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/Polygon"),
            NameObject("/Subj"): TextStringObject(subject), NameObject("/F"): NumberObject(4),
            NameObject("/C"): _arr(rgb), NameObject("/IC"): _arr(rgb), NameObject("/CA"): _f(opacity),
            NameObject("/T"): TextStringObject(author), NameObject("/CreationDate"): TextStringObject(now),
            NameObject("/M"): TextStringObject(now), NameObject("/NM"): TextStringObject(nm),
            NameObject("/Vertices"): _arr([x0, y0, x1, y0, x1, y1, x0, y1]), NameObject("/Rect"): _arr(bbox),
            NameObject("/BS"): DictionaryObject({NameObject("/W"): NumberObject(0), NameObject("/S"): NameObject("/S"),
                                                NameObject("/Type"): NameObject("/Border")}),
            NameObject("/CountStyle"): NameObject("/Square"), NameObject("/IT"): NameObject("/PolygonCount"),
            NameObject("/Version"): NumberObject(1), NameObject("/GroupNesting"): group,
            NameObject("/NumCounts"): NumberObject(n), NameObject("/Label"): TextStringObject(""),
            NameObject("/Contents"): TextStringObject(str(n)),
            NameObject("/RC"): TextStringObject('<?xml version="1.0"?><body xmlns="http://www.w3.org/1999/xhtml" '
                                                'style="%s"><p>%d</p></body>' % (css, n)),
            NameObject("/DS"): TextStringObject(css), NameObject("/P"): page.indirect_reference,
            NameObject("/AP"): DictionaryObject({NameObject("/N"): ap}),
        })
        for k in _MEASURE_KEYS:
            if template is not None and k in template:
                d[NameObject(k)] = template[k].clone(writer) if hasattr(template[k], "clone") else template[k]
        annots.append(writer._add_object(d))
    return {"placed": n, "replaced": removed}


def _text_width(text: str, size: float) -> float:
    return 0.56 * size * len(text)        # Helvetica digits are 0.556 em


def _add_callout(writer, pi, frames, text, tip, knee, box, rgb, subject, author, size=12.0):
    """One Revu-style callout: box (x0,y0,x1,y1 top-left frame), leader tip <- knee <- box edge."""
    page = writer.pages[pi]
    to_pdf = frames[pi][1]
    bx = [to_pdf(box[0], box[1]), to_pdf(box[2], box[3])]
    bx0, bx1 = min(bx[0][0], bx[1][0]), max(bx[0][0], bx[1][0])
    by0, by1 = min(bx[0][1], bx[1][1]), max(bx[0][1], bx[1][1])
    t, k = to_pdf(*tip), to_pdf(*knee)
    end = (bx0 if t[0] < bx0 else bx1, (by0 + by1) / 2)
    pad = 4.625
    rx0 = min(bx0, t[0], k[0]) - pad
    rx1 = max(bx1, t[0], k[0]) + pad
    ry0, ry1 = min(by0, t[1]) - pad, max(by1, t[1]) + pad
    rect = [rx0, ry0, rx1, ry1]
    col = " ".join(f"{c:.7g}" for c in rgb)
    # open arrow at the tip, pointing from the knee towards the tip
    import math
    ang = math.atan2(t[1] - k[1], t[0] - k[0])
    a1 = (t[0] - 6 * math.cos(ang - 0.45), t[1] - 6 * math.sin(ang - 0.45))
    a2 = (t[0] - 6 * math.cos(ang + 0.45), t[1] - 6 * math.sin(ang + 0.45))
    tw = _text_width(text, size)
    tx, ty = bx0 + max(3, ((bx1 - bx0) - tw) / 2), (by0 + by1) / 2 - size * 0.35
    lit = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = (f"{col} RG 0.5 w {bx0:.3f} {by0:.3f} {bx1 - bx0:.3f} {by1 - by0:.3f} re S "
              f"{end[0]:.3f} {end[1]:.3f} m {k[0]:.3f} {k[1]:.3f} l {t[0]:.3f} {t[1]:.3f} l S "
              f"{a1[0]:.3f} {a1[1]:.3f} m {t[0]:.3f} {t[1]:.3f} l {a2[0]:.3f} {a2[1]:.3f} l S "
              f"BT /Helv {size:g} Tf {col} rg {tx:.3f} {ty:.3f} Td ({lit}) Tj ET")
    font = writer._add_object(DictionaryObject({
        NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"), NameObject("/Encoding"): NameObject("/WinAnsiEncoding")}))
    res = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/Helv"): font})})
    ap = _form(writer, rect, stream, res)
    css = "font:Helvetica %gpt; text-align:center; margin:3pt; line-height:%.1fpt; color:#%02X%02X%02X" % (
        size, size * 1.15, *(round(c * 255) for c in rgb))
    now = _pdf_date()
    d = DictionaryObject({
        NameObject("/Type"): NameObject("/Annot"), NameObject("/Subtype"): NameObject("/FreeText"),
        NameObject("/IT"): NameObject("/FreeTextCallout"), NameObject("/Subj"): TextStringObject(subject),
        NameObject("/T"): TextStringObject(author), NameObject("/F"): NumberObject(4),
        NameObject("/Contents"): TextStringObject(text), NameObject("/NM"): TextStringObject(_nm()),
        NameObject("/CreationDate"): TextStringObject(now), NameObject("/M"): TextStringObject(now),
        NameObject("/Rect"): _arr(rect), NameObject("/CL"): _arr([*t, *k, *end]),
        NameObject("/RD"): _arr([bx0 - rx0, by0 - ry0, rx1 - bx1, ry1 - by1]),
        NameObject("/LE"): NameObject("/OpenArrow"), NameObject("/C"): _arr(rgb),
        NameObject("/BS"): DictionaryObject({NameObject("/W"): _f(0.5), NameObject("/S"): NameObject("/S"),
                                            NameObject("/Type"): NameObject("/Border")}),
        NameObject("/DA"): TextStringObject("%s rg /Helv %g Tf" % (col, size)),
        NameObject("/DS"): TextStringObject(css),
        NameObject("/RC"): TextStringObject('<?xml version="1.0"?><body xmlns="http://www.w3.org/1999/xhtml" '
                                            'style="%s"><p>%s</p></body>' % (css, _esc_xml(text))),
        NameObject("/P"): page.indirect_reference,
        NameObject("/AP"): DictionaryObject({NameObject("/N"): ap}),
    })
    _annots(page, writer).append(writer._add_object(d))


def _row_right_edge(path, page: int, rows: dict) -> float:
    """Right border of the schedule table: walk each row's text right until an 80 pt gap, then snap to the
    nearest tall vertical line just past it, if one is drawn."""
    doc = pdfdoc.open_pdf(str(path))
    try:
        pg = doc[page - 1]
        words = pdfdoc.words(pg)
        right = 0.0
        for r in rows.values():
            row = sorted((w for w in words if abs((w[1] + w[3]) / 2 - r["y"]) <= 4 and w[0] >= r["x0"] - 2),
                         key=lambda w: w[0])
            edge = r["x1"]
            for w in row:
                if w[0] - edge > 80:
                    break
                edge = max(edge, w[2])
            right = max(right, edge)
        ys = [r["y"] for r in rows.values()]
        span = max(ys) - min(ys) if ys else 0
        borders = []
        for d in pdfdoc.shared_drawings(pg, styles=True):
            for it in d["items"]:
                if it[0] == "l":
                    (ax, ay), (bx, by) = tuple(it[1]), tuple(it[2])
                    if abs(ax - bx) < 0.5 and abs(ay - by) > 0.6 * span and right - 1 <= ax <= right + 150:
                        borders.append(ax)
                elif it[0] == "re":
                    x0, y0, x1, y1 = tuple(it[1])
                    if abs(y1 - y0) > 0.6 * span and right - 1 <= x1 <= right + 150:
                        borders.append(x1)
        return min(borders) if borders else right
    finally:
        doc.close()


def write_markups(src, dst, counts=None, callouts=None, author: str = AUTHOR) -> dict:
    """Write a NEW PDF at ``dst`` (a path, or a binary file object) with the source's pages plus:

    counts:   [{"page": n, "subject": str, "points": [[x, y], ...], "rgb": [r, g, b]}] - one Revu Count group per
              entry; an existing group of the same subject on that page is replaced, others are kept.
    callouts: {"page": n, "qty": {mark: number}, "side": "right"|"left", "subject": str, "rgb": [r, g, b]} - one
              callout per schedule row of ``qty``; earlier callouts of the same subject on that page are replaced.
    """
    src = Path(src)
    stream = hasattr(dst, "write")          # a file object (the export route writes in memory)
    if not stream:
        dst = Path(dst)
    if not stream and src.resolve() == dst.resolve():
        raise ValueError("write to a new file; the source drawing set is never changed")
    reader = PdfReader(str(src))
    writer = PdfWriter(clone_from=reader)
    _own_annots(writer)
    frames = _frames(src)
    report = {"output": None if stream else str(dst), "counts": [], "callouts": None}
    for c in counts or []:
        pi = int(c["page"]) - 1
        tmpl = _template(reader, c["subject"]) or _template(reader)
        r = _add_counts(writer, reader, pi, frames, c["subject"], [tuple(p) for p in c["points"]],
                        tuple(c.get("rgb") or (1, 0, 0)), author, tmpl)
        report["counts"].append({"page": pi + 1, "subject": c["subject"], **r})
    if callouts:
        pg = int(callouts["page"])
        subject = callouts.get("subject") or "Takeoff Qty"
        qty = callouts["qty"]
        rows = schedule_rows(src, pg, list(qty))
        _remove(writer.pages[pg - 1], lambda o: o.get("/Subtype") == "/FreeText" and str(o.get("/Subj", "")) == subject)
        side = callouts.get("side", "right")
        right = _row_right_edge(src, pg, rows) if side == "right" else 0
        rgb = tuple(callouts.get("rgb") or (1, 0, 0))
        placed = {}
        for mark, n in qty.items():
            r = rows.get(mark)
            if not r:
                continue
            text, y, h = str(n), r["y"], 12 + 9
            w = max(28, 9 + 7.5 * len(text))
            if side == "right":
                tip, knee, box = (right + 4, y), (right + 22, y), (right + 40, y - h / 2, right + 40 + w, y + h / 2)
            else:
                tip, knee, box = (r["x0"] - 3, y), (r["x0"] - 22, y), (r["x0"] - 40 - w, y - h / 2, r["x0"] - 40, y + h / 2)
            _add_callout(writer, pg - 1, frames, text, tip, knee, box, rgb, subject, author)
            placed[mark] = n
        report["callouts"] = {"page": pg, "placed": placed, "no_row_for": sorted(set(qty) - set(placed)),
                              "side": side}
    if stream:
        writer.write(dst)
        return report
    tmp = dst.with_name(dst.name + ".tmp")
    with open(tmp, "wb") as fh:
        writer.write(fh)
    os.replace(tmp, dst)
    return report
