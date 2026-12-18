"""Bluebeam Revu Markups List / markup-summary export -> conditions with quantities.

A contractor switching from Bluebeam brings its Markups List (CSV, or the same table saved as Excel): one row per
markup, with Subject, Label, Page Label, Layer, Color, Status and the measurement columns Length, Area, Count,
Measurement (text such as ``1,245.50 sf``, ``125' 6 1/2"`` or ``2.345,67 m²``). Each Subject (the tool-set name, e.g.
"LVT - Room 101") and measure kind becomes one condition; its build-up gets one manual-quantity row holding the summed
quantity in the app's units (SF, LF, EA), rounded to 0.01 only at the end (every markup is summed exactly).

There is no geometry in a summary, so the quantity is a "measured outside the app" build-up row (basis manual,
``measured_outside: true``, the per-page-label split in its source) that prices into the estimate like any manual
quantity; no shape is drawn. A markup with status Rejected or Cancelled is left out and listed. Nothing is written until
``commit`` (the person has seen the preview), every import carries an ``import_id`` and ``undo`` removes exactly what it
added, and a condition the project already has (same tag) is never touched: it is listed, and added as a new "<tag>
(Bluebeam)" condition only when the person asks (``on_conflict="add"``).
PlanSwift and On-Screen Takeoff quantity reports with Name, Qty and Unit columns go through the same reader.

A marked-up PDF (the estimator's Revu set itself) is read too, for its Count markups (marker_sweep.pdf_count_markups):
one count condition per Subject. When the PDF is one of the project's own plan files (same SHA-256, or the same file
name and page count: the set uploaded before it was marked up), every marker is placed on the canvas where it sits in
Revu, as kept count markers under that condition, so the counts are the estimator's own and symbol_sweep can learn from
them (demolition). Otherwise its totals come in as manual quantities, as a Markups List's do. Revu areas and lengths in
a PDF are not read (export them as a Markups List).
"""
from __future__ import annotations

import hashlib
import re
from collections import OrderedDict
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction

MAX_BYTES = 10 * 1024 * 1024
MAX_PDF_BYTES = 300 * 1024 * 1024
MAX_ROWS = 20000
METHOD = "bluebeam_markups_import_v1"
PDF_METHOD = "bluebeam_pdf_counts_import_v1"

_NORM = lambda s: re.sub(r"[^a-z0-9]", "", str(s or "").lower())   # noqa: E731
COLUMNS = {
    "subject": ("subject", "tool", "markuptype"),
    "name": ("name", "condition", "conditionname", "item", "itemname", "description", "takeoffitem", "bidItem".lower()),
    "unit": ("unit", "units", "uom", "unitofmeasure"),
    "label": ("label", "name"),
    "page": ("pagelabel", "page", "pageindex"),
    "layer": ("layer",),
    "color": ("color", "colour"),
    "status": ("status",),
    "length": ("length",),
    "area": ("area",),
    "count": ("count",),
    "qty": ("quantity", "qty"),
    "measurement": ("measurement", "value"),
    "comments": ("comments", "comment", "contents"),
}
_IGNORED_MEASURES = {"perimeter": "perimeter", "wallarea": "wall area", "volume": "volume", "depth": "depth",
                     "width": "width", "height": "height"}
LEFT_OUT_STATUS = {"rejected", "cancelled", "canceled"}

# to square feet / feet
_AREA = {"sf": 1, "sqft": 1, "ft2": 1, "ft²": 1, "sqfeet": 1, "sy": 9, "sqyd": 9, "yd2": 9, "yd²": 9,
         "m2": Fraction(10000000000, 929030400), "m²": Fraction(10000000000, 929030400), "sm": Fraction(10000000000, 929030400),
         "sqm": Fraction(10000000000, 929030400), "in2": Fraction(1, 144), "in²": Fraction(1, 144), "sqin": Fraction(1, 144),
         "cm2": Fraction(1000000, 929030400), "cm²": Fraction(1000000, 929030400), "mm2": Fraction(10000, 929030400),
         "mm²": Fraction(10000, 929030400)}
_LENGTH = {"ft": 1, "feet": 1, "foot": 1, "lf": 1, "'": 1, "in": Fraction(1, 12), "inch": Fraction(1, 12),
           "inches": Fraction(1, 12), '"': Fraction(1, 12), "yd": 3, "m": Fraction(10000, 3048), "meter": Fraction(10000, 3048),
           "metre": Fraction(10000, 3048), "cm": Fraction(100, 3048), "mm": Fraction(10, 3048)}
_COUNT = {"", "ea", "each", "count", "pc", "pcs", "no", "ct"}

_FTIN = re.compile(r"""^\s*(?:(\d+(?:[.,]\d+)?)\s*')?\s*-?\s*(?:(\d+)\s*(?:-|\s)?\s*(?:(\d+)\s*/\s*(\d+))?\s*"|(\d+)\s+(\d+)\s*/\s*(\d+)\s*")?\s*$""")
_UNIT_NUMBER = re.compile(r"^\s*([-+]?[\d.,\s]*\d)\s*([^\d\s].*?)?\s*$")


class BluebeamError(ValueError):
    pass


def number(text: str) -> Decimal:
    """A written number, exactly: ``1,245.50``, ``2.345,67``, ``12,50`` (a comma then one or two digits is a decimal
    comma), ``1,245`` (three digits after the only comma is thousands)."""
    s = str(text).strip().replace(" ", "").replace(" ", "")
    if not s:
        raise BluebeamError("empty number")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        s = parts[0] + "." + parts[1] if len(parts) == 2 and len(parts[1]) in (1, 2) else s.replace(",", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        return Decimal(s)
    except InvalidOperation:
        raise BluebeamError(f"not a number: {text!r}")


def _feet_inches(text: str) -> Decimal | None:
    m = _FTIN.match(text)
    if not m or not any(m.groups()) or ("'" not in text and '"' not in text):
        return None
    feet, whole, num, den, whole2, num2, den2 = m.groups()
    total = Fraction(number(feet)) if feet else Fraction(0)
    inches = Fraction(0)
    if whole is not None:
        inches += int(whole)
        if num and int(den):
            inches += Fraction(int(num), int(den))
    elif whole2 is not None and int(den2):
        inches += int(whole2) + Fraction(int(num2), int(den2))
    return _dec(total + inches / 12)


def _dec(fraction: Fraction) -> Decimal:
    return Decimal(fraction.numerator) / Decimal(fraction.denominator)


def measure(text: str, kind: str) -> Decimal:
    """``text`` as SF (kind "area"), LF (kind "linear") or EA (kind "count"). Raises BluebeamError."""
    t = str(text).strip()
    if kind == "linear":
        got = _feet_inches(t)
        if got is not None:
            return got
    m = _UNIT_NUMBER.match(t)
    if not m:
        raise BluebeamError(f"not a measurement: {text!r}")
    value, unit = number(m.group(1)), (m.group(2) or "").strip().lower().replace(" ", "").replace(".", "")
    table = {"area": _AREA, "linear": _LENGTH}.get(kind)
    if kind == "count":
        if unit not in _COUNT:
            raise BluebeamError(f"a count cannot carry the unit {unit!r}")
        return value
    if unit == "":
        raise BluebeamError(f"{text!r} has no unit")
    if unit not in table:
        raise BluebeamError(f"unknown {'area' if kind == 'area' else 'length'} unit {unit!r}")
    return value * _dec(Fraction(table[unit]))


def kind_of_unit(unit: str) -> str | None:
    u = str(unit or "").strip().lower().replace(" ", "").replace(".", "")
    if u in _AREA:
        return "area"
    if u in _LENGTH:
        return "linear"
    if u in _COUNT - {""}:
        return "count"
    return None


def _columns(headers: list) -> dict:
    found = {}
    for field, names in COLUMNS.items():
        for i, h in enumerate(headers):
            if _NORM(h) in names and field not in found:
                found[field] = i
                break
    return found


def read(data: bytes, filename: str) -> dict:
    """The staged import: {"conditions": [...], "left_out": [...], "warnings": [...], "rows": n}. Writes nothing."""
    import company_library as lib
    import costbook_imports as imports
    if data[:5] == b"%PDF-" or str(filename or "").lower().endswith(".pdf"):
        return read_pdf(data, filename)
    if len(data) > MAX_BYTES:
        raise BluebeamError("the Markups List is larger than 10 MB")
    try:
        table = imports.read(data, filename, kind="items", max_bytes=MAX_BYTES, max_rows=MAX_ROWS)
    except lib.LibraryError as err:
        raise BluebeamError(err.message)
    cols = _columns(table.headers)
    report = "subject" not in cols and "name" in cols and "qty" in cols and "unit" in cols   # PlanSwift / OST: Name, Qty, Unit
    if report:
        cols["subject"] = cols["name"]
    elif "subject" not in cols or not ({"length", "area", "count", "measurement"} & set(cols)):
        raise BluebeamError(
            "this is not a Bluebeam Markups List or a quantity report: it needs a Subject column and at least one of "
            "Length, Area, Count or Measurement (Revu: Markups List > Summary, as CSV or Excel), or Name, Qty and Unit "
            "columns (PlanSwift or On-Screen Takeoff report exported as CSV or Excel). A marked-up PDF is read for its "
            "Count markups; project files (.bax, .xfdf, .ost, .ptx) are not opened here: export a CSV from the product.")
    groups: "OrderedDict[tuple, dict]" = OrderedDict()
    left_out, warnings = [], list(table.warnings)
    ignored = sorted({_IGNORED_MEASURES[_NORM(h)] for h in table.headers if _NORM(h) in _IGNORED_MEASURES})
    if ignored:
        warnings.append("Columns not imported: " + ", ".join(ignored) + ".")
    for n, cells in table.rows:
        def cell(field):
            i = cols.get(field)
            v = cells[i] if i is not None and i < len(cells) else None
            return "" if v is None or v is imports.MISSING else str(v).strip()
        subject = cell("subject")
        if not subject and not any(cell(f) for f in ("length", "area", "count", "measurement", "qty")):
            continue                                    # a blank line
        if cell("status").lower() in LEFT_OUT_STATUS:
            left_out.append({"row": n, "subject": subject, "why": f"status {cell('status')}"})
            continue
        quantity = None
        try:
            if report:
                unit_text = cell("unit")
                kind = kind_of_unit(unit_text)
                if kind is None:
                    raise BluebeamError(f"unknown unit {unit_text!r}")
                quantity = (kind, measure(f"{cell('qty')} {unit_text}" if kind != "count" else cell("qty"), kind))
            for kind, field in (() if report else (("area", "area"), ("linear", "length"), ("count", "count"))):
                if cell(field):
                    quantity = (kind, measure(cell(field), kind))
                    break
            if quantity is None and not report and cell("measurement"):
                text = cell("measurement")
                for kind in ("area", "linear", "count"):
                    try:
                        quantity = (kind, measure(text, kind))
                        break
                    except BluebeamError:
                        continue
                if quantity is None:
                    raise BluebeamError(f"not a measurement: {text!r}")
        except BluebeamError as err:
            left_out.append({"row": n, "subject": subject, "why": str(err)})
            continue
        if quantity is None:
            left_out.append({"row": n, "subject": subject, "why": "no measurement"})
            continue
        kind, value = quantity
        key = (subject or "Unnamed markup", kind)
        g = groups.setdefault(key, {"subject": key[0], "measure_kind": kind, "total": Decimal(0), "rows": 0,
                                    "pages": [], "layers": [], "colors": [], "source_rows": [], "by_page": {}})
        g["total"] += value
        page_key = cell("page") or "(no page label)"
        g["by_page"][page_key] = g["by_page"].get(page_key, Decimal(0)) + value
        g["rows"] += 1
        g["source_rows"].append(n)
        for field, bucket in (("page", "pages"), ("layer", "layers"), ("color", "colors")):
            if cell(field) and cell(field) not in g[bucket]:
                g[bucket].append(cell(field))
    out = []
    for g in groups.values():
        unit = {"area": "sf", "linear": "lf", "count": "ea"}[g["measure_kind"]]
        qty = g["total"].quantize(Decimal("0.01"), ROUND_HALF_UP) if unit != "ea" else g["total"].quantize(Decimal("0.01"), ROUND_HALF_UP)
        by_page = [{"page": k, "quantity": float(v.quantize(Decimal("0.01"), ROUND_HALF_UP))} for k, v in g.pop("by_page").items()]
        out.append({**g, "unit": unit, "quantity": float(qty), "total": str(qty), "by_page": by_page})
    return {"conditions": out, "left_out": left_out, "warnings": warnings, "rows": len(table.rows),
            "sha256": hashlib.sha256(data).hexdigest()}


def read_pdf(data: bytes, filename: str) -> dict:
    """A marked-up PDF: its Revu Count markups as count conditions, each with its markers (page, at_norm) kept for
    placement. Writes nothing."""
    import os
    import tempfile
    import marker_sweep
    if len(data) > MAX_PDF_BYTES:
        raise BluebeamError("the PDF is larger than 300 MB")
    if data[:5] != b"%PDF-":
        raise BluebeamError("this file is not a PDF")
    fd, tmp = tempfile.mkstemp(suffix=".pdf")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        try:
            found = marker_sweep.pdf_count_markups(tmp)
            pages = _pdf_pages(tmp)
        except Exception as err:   # noqa: BLE001 - a damaged PDF is the person's file, said plainly
            raise BluebeamError(f"the PDF could not be read ({type(err).__name__})")
    finally:
        os.unlink(tmp)
    if not found:
        raise BluebeamError("this PDF has no Bluebeam Count markups (Revu areas and lengths in a PDF are not read: "
                            "export the Markups List as CSV for those)")
    groups: "OrderedDict[str, dict]" = OrderedDict()
    for row in found:
        g = groups.setdefault(row["subject"] or "Unnamed count", {
            "subject": row["subject"] or "Unnamed count", "measure_kind": "count", "rows": 0, "pages": [], "layers": [],
            "colors": [], "source_rows": [], "by_page": [], "markers": [], "authors": []})
        g["rows"] += len(row["at_norm"])
        g["pages"].append(f"p{row['page']}")
        g["by_page"].append({"page": f"p{row['page']}", "quantity": float(len(row["at_norm"]))})
        g["markers"] += [{"page": row["page"], "at_norm": p} for p in row["at_norm"]]
        g["authors"] = sorted(set(g["authors"]) | set(row["authors"]))
    out = [{**g, "unit": "ea", "quantity": float(g["rows"]), "total": f"{g['rows']:.2f}"} for g in groups.values()]
    return {"conditions": out, "left_out": [], "warnings": [], "rows": sum(g["rows"] for g in out),
            "sha256": hashlib.sha256(data).hexdigest(), "pdf": {"pages": pages, "filename": filename}}


def _pdf_pages(path) -> int:
    import pdfdoc
    doc = pdfdoc.open_pdf(str(path))
    try:
        return len(doc)
    finally:
        doc.close()


def plan_match(project_id: str, staged: dict) -> dict | None:
    """The project plan file a marked-up PDF is: same SHA-256, else the same file name and page count (the set uploaded
    before it was marked up). None when there is none or the import is not a PDF."""
    import store
    pdf = staged.get("pdf")
    if not pdf:
        return None
    files = [f for f in (store.get_project(project_id) or {}).get("source_files") or [] if isinstance(f, dict)]
    same = next((f for f in files if f.get("sha256") == staged["sha256"]), None)
    if same:
        return {"file": same["name"], "by": "identical file"}
    name = str(pdf.get("filename") or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    same = next((f for f in files if str(f.get("name") or "").lower() == name and int(f.get("pages") or 0) == pdf["pages"]),
                None)
    return {"file": same["name"], "by": "same file name and page count"} if same else None


def _hex(color: str) -> str | None:
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", (color or "").strip())
    return "#" + m.group(1).lower() if m else None


def mark_existing(project_id: str, staged: dict) -> None:
    """Flag each staged condition whose tag the project already has (the preview shows it; nothing is changed)."""
    import main
    tags = {str(c.get("finish_tag") or "").strip().lower() for c in main._read_annotations(project_id).get("conditions") or []
            if isinstance(c, dict)}
    for g in staged["conditions"]:
        g["exists"] = g["subject"].strip().lower() in tags
    if staged.get("pdf"):
        staged["plan"] = plan_match(project_id, staged)
        if staged["plan"] is None:
            staged["warnings"].append("This PDF is not one of the project's plan files, so its counts come in as quantities "
                                      "only, with no markers on the sheets. Upload it as a plan first to place them.")


def commit(project_id: str, staged: dict, filename: str = "", on_conflict: str = "skip") -> dict:
    """Write the staged conditions onto the project's takeoff canvas as one undoable import (``import_id``). A second
    import of the same file adds nothing; a tag the project already has is skipped unless ``on_conflict == "add"``, which
    adds it as "<tag> (Bluebeam)". Existing conditions are never edited. A marked-up PDF of one of the project's plans
    is the exception: its markers of a tag the project already counts join that condition as kept markers (the same
    item, counted by hand), with nothing else about the condition changed."""
    import uuid
    import main
    from project_lock import project_write_lock
    ts = datetime.now(timezone.utc).isoformat()
    import_id = "bbi-" + hashlib.sha1(f"{staged['sha256']}|{ts}".encode()).hexdigest()[:10]
    added, skipped = [], []
    plan = plan_match(project_id, staged) if staged.get("pdf") else None
    keys = {}
    if plan:
        # the sheets the markers sit on are put on the canvas first (unscaled, as opening them would)
        for g in staged["conditions"]:
            for m in g.get("markers") or []:
                keys[m["page"]] = plan["file"] if m["page"] == 1 else f"{plan['file']}#{m['page']}"
        main._register_source_sheets(project_id, sorted(set(keys.values())))
    placed = 0
    with project_write_lock(project_id), main._ANN_LOCK:
        ann = main._read_annotations(project_id)
        conditions = ann.setdefault("conditions", [])
        have = {c.get("id") for c in conditions if isinstance(c, dict)}
        tags = {str(c.get("finish_tag") or "").strip().lower() for c in conditions if isinstance(c, dict)}
        by_tag = {str(c.get("finish_tag") or "").strip().lower(): c for c in conditions
                  if isinstance(c, dict) and c.get("measure_kind") == "count"}
        from_file = {sh.get("condition_id") for sh in ann.get("shapes") or [] if isinstance(sh, dict)
                     and (sh.get("origin") or {}).get("file_sha256") == staged["sha256"]}
        joined = []

        def place(g, cid):
            n = 0
            for m in g["markers"]:
                ts36 = format(int(datetime.now(timezone.utc).timestamp() * 1000), "x")
                ann.setdefault("shapes", []).append({
                    "id": f"shp-{ts36}-{uuid.uuid4().hex}", "gid": str(uuid.uuid4()),
                    "sheet_id": keys[m["page"]], "condition_id": cid, "measure_role": "count",
                    "verts_norm": [list(m["at_norm"])], "computed": {"count": 1},
                    "origin": {"method": PDF_METHOD, "reviewed": True, "import_id": import_id, "ts": ts,
                               "file_sha256": staged["sha256"],
                               **({"author": g["authors"][0]} if len(g.get("authors") or []) == 1 else {})}})
                n += 1
            return n
        for g in staged["conditions"]:
            seed = f"{staged['sha256']}|{g['subject']}|{g['measure_kind']}"
            cid = "bb-" + hashlib.sha1(seed.encode()).hexdigest()[:10]
            if cid in have:
                skipped.append({"subject": g["subject"], "why": "already imported from this file"})
                continue
            tag = g["subject"][:60]
            same = by_tag.get(tag.strip().lower())
            if plan and g.get("markers") and same and on_conflict != "add":
                if same.get("id") in from_file:
                    skipped.append({"subject": g["subject"], "why": "already imported from this file"})
                    continue
                n = place(g, same["id"])
                placed += n
                joined.append({"id": same["id"], "subject": same.get("finish_tag") or tag, "placed": n})
                continue
            if tag.strip().lower() in tags:
                if on_conflict != "add":
                    skipped.append({"subject": g["subject"], "why": "the project already has a condition with this name; not changed"})
                    continue
                tag = f"{tag[:48]} (Bluebeam)"
            pages = ", ".join(f"{p['page']}: {p['quantity']:g} {g['unit']}" for p in g["by_page"])
            if plan and g.get("markers"):
                # the estimator's own markers, placed where they sit in Revu: the count is the canvas's, no manual row
                cond = {"id": cid, "finish_tag": tag, "name": tag[:80], "trade": "general", "measure_kind": "count",
                        "source": "bluebeam_markups", "import_id": import_id,
                        "notes": f"Counted in Bluebeam ({filename or plan['file']}): {g['rows']} marker(s) [{pages}], "
                                 f"placed on {plan['file']}."}
                placed += place(g, cid)
                conditions.append(cond)
                tags.add(tag.strip().lower())
                by_tag[tag.strip().lower()] = cond          # "Switch" and "switch" in one file are one count
                added.append({"id": cid, "subject": tag, "unit": "ea", "quantity": g["quantity"], "by_page": g["by_page"],
                              "placed": len(g["markers"])})
                continue
            cond = {"id": cid, "finish_tag": tag, "name": tag[:80], "trade": "general",
                    "measure_kind": g["measure_kind"], "source": "bluebeam_markups", "import_id": import_id,
                    "notes": f"Measured outside the app (Bluebeam Markups List {filename or ''}): {g['rows']} markup(s) "
                             f"[{pages}]" + (f", layer {', '.join(g['layers'][:4])}" if g["layers"] else "") + ".",
                    "buildup": [{"key": "bb-qty", "item": g["subject"][:80], "role": "finish", "unit": g["unit"],
                                 "basis": "manual", "manual_qty": g["quantity"], "waste_pct": 0.0,
                                 "measured_outside": True,
                                 "spec": f"Measured outside the app (Bluebeam), summed from {g['rows']} markup(s): {pages}"[:300],
                                 "source": {"import_id": import_id, "by_page": g["by_page"], "rows": g["source_rows"][:50]},
                                 "src": "import", "origin": {"method": METHOD, "reviewed": True, "ts": ts}}]}
            color = next((c for c in map(_hex, g["colors"]) if c), None)
            if color:
                cond["look"] = {"color": color}
            conditions.append(cond)
            tags.add(tag.strip().lower())
            added.append({"id": cid, "subject": tag, "unit": g["unit"], "quantity": g["quantity"], "by_page": g["by_page"]})
        rev = main._write_annotations(project_id, ann) if added or joined else ann.get("rev")
    return {"import_id": import_id if added or joined else None, "added": added, "skipped": skipped, "rev": rev,
            **({"placed_markers": placed, "plan_file": plan["file"], "joined": joined} if plan else {})}


def undo(project_id: str, import_id: str) -> dict:
    """Remove exactly the conditions this import added (none were edited by it). A condition a person has since given
    shapes is kept and listed."""
    import main
    from project_lock import project_write_lock
    with project_write_lock(project_id), main._ANN_LOCK:
        ann = main._read_annotations(project_id)
        ours = lambda sh: isinstance(sh, dict) and (sh.get("origin") or {}).get("import_id") == import_id   # noqa: E731
        markers = sum(1 for sh in ann.get("shapes") or [] if ours(sh))
        used = {sh.get("condition_id") for sh in ann.get("shapes") or [] if isinstance(sh, dict) and not ours(sh)}
        mine = [c for c in ann.get("conditions") or [] if isinstance(c, dict) and c.get("import_id") == import_id]
        if not mine and not markers:
            raise BluebeamError("no such import on this project")
        keep = [c for c in mine if c.get("id") in used]
        drop = {c["id"] for c in mine} - {c["id"] for c in keep}
        # the markers it placed go with it; markers a person added to its conditions since stay, with their condition
        gone = [sh for sh in ann.get("shapes") or [] if ours(sh)]
        ann["shapes"] = [sh for sh in ann.get("shapes") or [] if not ours(sh)]
        ann["conditions"] = [c for c in ann["conditions"] if not (isinstance(c, dict) and c.get("id") in drop)]
        rev = main._write_annotations(project_id, ann) if drop or gone else ann.get("rev")
    return {"removed": sorted(drop), "kept_in_use": [c["id"] for c in keep], "rev": rev,
            **({"markers_removed": len(gone)} if markers else {})}
