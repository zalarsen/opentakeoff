# Copyright (C) 2026 zalarsen (github.com/zalarsen). Part of OpenTakeoff, AGPL-3.0-only; see LICENSE and NOTICE.
"""Symbol sweep taught by the estimator's own count markers, the untagged-fixture check behind count_takeoff, and the
Bluebeam Revu flavour of the marked-set export. main.py's routes stay thin and call these with plain paths and dicts.

- symbol_sweep / propose_symbol_count with seed.condition: every kept count marker of that condition (and of the other
  count conditions on the same sheets, so a symbol two conditions share is not learned twice) names the shape under it;
  those shapes are searched on the target sheets and answered in the sweep's own result shape (matches, withheld with a
  reason). This is how a demolition sheet is counted from one sheet already counted by hand.
- count_takeoff: fixtures drawn in a mark's own symbol with no tag beside them, and tags with no symbol near them.
- export_marked_set format "bluebeam": a copy of each plan file with the canvas's counts as Revu Count markups.

Frames: the canvas speaks page fractions (visual frame, origin top-left, y down); marker_symbols and bluebeam_markups
speak unrotated page points. PageFrame converts. Vector sheets only: a scanned sheet has no linework to match.
"""
from __future__ import annotations

import collections
import io
import math
import zipfile
from pathlib import Path

import bluebeam_markups as bb
import marker_symbols as ms
import pdfdoc

BANDS = {"dark": ms.DARK, "grey": ms.GREY}


def sheet_key(sheet_id: str) -> tuple[str, int]:
    """"plan.pdf#3" -> ("plan.pdf", 2) (0-based page); a bare name is page 1, as canvas_export._parse_key."""
    name, _, n = str(sheet_id).rpartition("#")
    if name and n.isdigit():
        return name, max(0, int(n) - 1)
    return str(sheet_id), 0


def same_sheet(a: str, b: str) -> bool:
    return sheet_key(a) == sheet_key(b)


class PageFrame:
    """Unrotated points <-> visual page fractions for one page."""

    def __init__(self, page):
        self.rot = page.rotation_matrix
        self.derot = ~self.rot
        self.w, self.h = float(page.rect.width), float(page.rect.height)

    def to_norm(self, x, y):
        p = pdfdoc.Point(x, y) * self.rot
        return [round(p.x / self.w, 6), round(p.y / self.h, 6)]

    def to_points(self, nx, ny):
        p = pdfdoc.Point(nx * self.w, ny * self.h) * self.derot
        return (p.x, p.y)


class _Sheet:
    """One open page of a project plan file (context manager)."""

    def __init__(self, source_dir: Path, sheet_id: str):
        name, self.page0 = sheet_key(sheet_id)
        self.path = Path(source_dir) / Path(name).name
        self.doc = None

    def __enter__(self):
        if not self.path.exists():
            raise FileNotFoundError(self.path.name)
        self.doc = pdfdoc.open_pdf(str(self.path))
        if self.page0 >= len(self.doc):
            self.doc.close()
            raise IndexError(f"{self.path.name} has {len(self.doc)} page(s)")
        self.page = self.doc[self.page0]
        self.frame = PageFrame(self.page)
        return self

    def __exit__(self, *exc):
        self.doc.close()


def _kept(s: dict) -> bool:
    return (s.get("origin") or {}).get("reviewed") is not False


def count_markers(ann: dict, sheet_id: str, frame: PageFrame, kept_only=True) -> list:
    """The canvas's count markers on one sheet: [(condition_id, (x, y))] in unrotated points."""
    out = []
    for s in ann.get("shapes") or []:
        if s.get("measure_role") != "count" or not s.get("verts_norm") or not same_sheet(s.get("sheet_id") or "", sheet_id):
            continue
        if kept_only and not _kept(s):
            continue
        out.append((s.get("condition_id"), frame.to_points(*s["verts_norm"][0])))
    return out


def teaching_sheets(ann: dict, condition_id: str) -> list:
    """Sheets where the condition has kept count markers, most markers first."""
    n = collections.Counter(s.get("sheet_id") for s in ann.get("shapes") or []
                            if s.get("condition_id") == condition_id and s.get("measure_role") == "count"
                            and s.get("verts_norm") and _kept(s))
    return [k for k, _ in n.most_common()]


def _near(d, x, y, radius=9.0):
    return math.hypot(d.x - x, d.y - y) <= radius or (abs(d.x - x) <= d.size[0] / 2 + 2 and abs(d.y - y) <= d.size[1] / 2 + 2)


def sweep(source_dir: Path, ann: dict, condition_id: str, teach: list, targets: list, ink="dark") -> dict:
    """The symbol sweep's result for a sweep taught by markers. Matches flagged extra_ink (more linework in the box
    than the symbol explains) or another condition's shape are withheld with a reason, never counted; a match that a
    marker of this condition already sits on is counted in already_marked, not proposed again."""
    band = BANDS.get(ink, ms.DARK)
    temps, sigs, examples = [], set(), 0
    unlearned = {"no_symbol_under": [], "two_conditions_one_symbol": [], "too_big": []}
    taught = []
    for sid in teach:
        with _Sheet(source_dir, sid) as sh:
            markers = count_markers(ann, sid, sh.frame)
            if not any(c == condition_id for c, _ in markers):
                continue
            taught.append(sid)
            examples += sum(1 for c, _ in markers if c == condition_id)
            t, rep = ms.learn(sh.page, markers, sid, band=band)
            for row in rep["no_glyph"]:
                if row[1] == condition_id:
                    unlearned["no_symbol_under"].append({"sheet_id": sid, "at_norm": sh.frame.to_norm(row[2], row[3])})
            for row in rep["merged"]:
                if condition_id in row[1:]:
                    unlearned["two_conditions_one_symbol"].append({"sheet_id": sid, "conditions": row[1:]})
            for row in rep["too_big"]:
                if row[1] == condition_id:
                    unlearned["too_big"].append({"sheet_id": sid, "size_pt": row[2:]})
        for x in t:
            s = x.signature()
            if s not in sigs:
                sigs.add(s)
                temps.append(x)
    own = [t for t in temps if t.subject == condition_id]
    seed = {"sheet_id": taught[0] if taught else None, "condition_id": condition_id, "taught_by_sheets": taught,
            "markers": examples, "shapes": len(own), "segments": sum(len(t.parts) for t in own), "length_px": 0,
            "center_norm": None, "thin": False, "measurement_available": True,
            **({"unlearned": {k: v[:40] for k, v in unlearned.items() if v}} if any(unlearned.values()) else {})}
    rows, tot = [], collections.Counter()
    for sid in targets:
        try:
            with _Sheet(source_dir, sid) as sh:
                dets = ms.match(sh.page, temps, band) if own else []
                marks = count_markers(ann, sid, sh.frame, kept_only=False)
                row = {"sheet_id": sid, "source": False, "matches": [], "withheld": [], "already_marked": 0}
                for d in dets:
                    if d.subject != condition_id:
                        continue
                    if any(c == condition_id and _near(d, x, y) for c, (x, y) in marks):
                        row["already_marked"] += 1
                        continue
                    at = sh.frame.to_norm(d.x, d.y)
                    other = next((c for c, (x, y) in marks if c != condition_id and _near(d, x, y)), None)
                    if other or d.flags:
                        row["withheld"].append({"at_norm": at, "score": round(d.score, 2), "reason": (
                            f"a marker of condition {other} already sits here" if other else
                            "more linework in the box than the taught symbol explains: look before counting")})
                    else:
                        row["matches"].append({"at_norm": at, "score": round(d.score, 2), "rotation": 0, "mirrored": False})
        except (FileNotFoundError, IndexError) as e:
            row = {"sheet_id": sid, "source": False, "matches": [], "withheld": [], "already_marked": 0,
                   "not_searched": str(e)}
        rows.append(row)
        tot["matches"] += len(row["matches"])
        tot["withheld"] += len(row["withheld"])
        tot["already_marked"] += row["already_marked"]
    totals = {"matches": tot["matches"], "withheld": tot["withheld"], "dropped": 0, "with_seed": tot["matches"],
              "already_marked": tot["already_marked"]}
    note = ("taught by the estimator's kept count markers: " + (
        f"{examples} marker(s) on {len(taught)} sheet(s) gave {len(own)} distinct shape(s)" if own else
        "none of this condition's kept markers sits on a vector symbol, so nothing was searched (a scanned sheet has no "
        "linework; markers off the symbol teach nothing)"))
    if not taught:
        note = ("this condition has no kept count markers on the teaching sheets: count one sheet by hand (or Keep the "
                "proposals) and sweep again")
    return {"seed": seed, "sheets": rows, "totals": totals, "note": note, "engine": "marker_taught"}


def sweep_set(source_dir: Path, ann: dict, plan: dict, ink="dark", max_teach=12) -> dict:
    """Several conditions at once (trade_takeoff): plan maps condition id -> the sheets to search for it. Every kept
    count marker on the conditions' teaching sheets teaches the shape under it, each target sheet is matched once
    against all of them, and where two conditions' shapes fit one symbol the matcher keeps the closer fit, so a duplex
    receptacle is not also counted as the double duplex drawn around it. A shape taught under two conditions (the same
    symbol counted as GFCI on one sheet and duplex on another) teaches neither and is reported. Returns condition id ->
    {taught_by, markers, shapes, sheets: {sheet: {matches, withheld, already_marked}}, unlearned?}."""
    band = BANDS.get(ink, ms.DARK)
    teach = []
    for cid in plan:
        for sid in teaching_sheets(ann, cid)[:max_teach]:
            if sid not in teach:
                teach.append(sid)
    by_sig, subjects = {}, collections.defaultdict(set)
    out = {cid: {"taught_by": [], "markers": 0, "shapes": 0, "sheets": {}, "unlearned": collections.Counter()}
           for cid in plan}
    for sid in teach:
        with _Sheet(source_dir, sid) as sh:
            markers = count_markers(ann, sid, sh.frame)
            temps, rep = ms.learn(sh.page, markers, sid, band=band)
        for cid, _ in markers:
            if cid in out:
                if sid not in out[cid]["taught_by"]:
                    out[cid]["taught_by"].append(sid)
                out[cid]["markers"] += 1
        for row in rep["no_glyph"]:
            if row[1] in out:
                out[row[1]]["unlearned"]["no_symbol_under"] += 1
        for row in rep["merged"]:
            for cid in set(row[1:]) & set(out):
                out[cid]["unlearned"]["two_conditions_one_symbol"] += 1
        for row in rep["too_big"]:
            if row[1] in out:
                out[row[1]]["unlearned"]["too_big"] += 1
        for t in temps:
            sig = t.signature()
            subjects[sig].add(t.subject)
            by_sig.setdefault(sig, t)
        for _, _, second, sig in rep.get("same_shape") or []:
            subjects[sig].add(second)
    temps = []
    for sig, t in by_sig.items():
        if len(subjects[sig]) > 1:
            for cid in subjects[sig] & set(out):
                out[cid]["unlearned"]["same_symbol_as_another_condition"] += 1
            continue
        temps.append(t)
        if t.subject in out:
            out[t.subject]["shapes"] += 1
    targets = list(dict.fromkeys(sid for lst in plan.values() for sid in lst))
    for sid in targets:
        wanted = {cid for cid, lst in plan.items() if sid in lst and out[cid]["shapes"]}
        if not wanted:
            continue
        try:
            with _Sheet(source_dir, sid) as sh:
                dets = ms.match(sh.page, temps, band)
                marks = count_markers(ann, sid, sh.frame, kept_only=False)
                rows = {cid: {"matches": [], "withheld": [], "already_marked": 0} for cid in wanted}
                for d in dets:
                    row = rows.get(d.subject)
                    if row is None:
                        continue
                    if any(c == d.subject and _near(d, x, y) for c, (x, y) in marks):
                        row["already_marked"] += 1
                        continue
                    at = sh.frame.to_norm(d.x, d.y)
                    other = next((c for c, (x, y) in marks if c != d.subject and _near(d, x, y)), None)
                    if other or d.flags:
                        row["withheld"].append({"at_norm": at, "score": round(d.score, 2), "reason": (
                            f"a marker of condition {other} already sits here" if other else
                            "more linework in the box than the taught symbol explains: look before counting")})
                    else:
                        row["matches"].append({"at_norm": at, "score": round(d.score, 2)})
        except (FileNotFoundError, IndexError) as e:
            rows = {cid: {"matches": [], "withheld": [], "already_marked": 0, "not_searched": str(e)} for cid in wanted}
        for cid, row in rows.items():
            out[cid]["sheets"][sid] = row
    for v in out.values():
        v["unlearned"] = dict(v["unlearned"])
        if not v["unlearned"]:
            del v["unlearned"]
    return out


def fixture_check(source_dir: Path, sheet_id: str, marks: list) -> dict:
    """Fixtures drawn in a mark's own symbol with no tag on the same drawing (with the keynote numbers next to them),
    and tags with no fixture linework near them. A check that changes no count."""
    with _Sheet(source_dir, sheet_id) as sh:
        a = ms.fixture_audit(sh.page, list(marks))
        f = sh.frame
    return {"untagged": [{"looks_like": u["looks_like"], "same_symbol_as": u["same_symbol_as"],
                          "at_norm": f.to_norm(u["x"], u["y"]), "nearby_keynotes": u["nearby_numbers"]}
                         for u in a["untagged_symbols"]],
            "tags_without_symbol": [{"mark": t["mark"], "at_norm": f.to_norm(t["x"], t["y"])}
                                    for t in a["tags_without_symbol"]]}


def tag_size_check(source_dir: Path, sheet_id: str, hits: dict) -> tuple[dict, dict]:
    """Tags are lettered in capitals at one size on a sheet. A mark's letters at another size (a title, a detail
    callout) or in lower case (switch legs a b c d beside the switches) are not tags: one-letter marks D, E and H read
    as fixtures from those on a real lighting plan. -> (hits without that text, {mark: n left out}). A hit with
    no text-layer word under it (a label drawn as linework) is kept."""
    marks = set(hits)
    with _Sheet(source_dir, sheet_id) as sh:
        tags = ms.tag_words(sh.page, marks)
        upper = {m.upper(): m for m in marks}
        allw = [w for w in pdfdoc.words(sh.page) if w[4].upper() in upper]
        f = sh.frame
    # the size test needs enough tags to know the size; on a sheet with a handful the case test still holds
    sized = len(tags) >= 5
    keep = {tuple(w[:5]) for w in tags}
    words = [(upper[w[4].upper()], f.to_norm((w[0] + w[2]) / 2, (w[1] + w[3]) / 2),
              w[4] in marks and (not sized or tuple(w[:5]) in keep)) for w in allw]
    out, dropped = {}, collections.Counter()
    for mark, rows in hits.items():
        out[mark] = []
        for h in rows:
            c = h.get("center_norm") or [0, 0]
            near = [(abs(p[0] - c[0]) + abs(p[1] - c[1]), ok) for t, p, ok in words if t == mark]
            near = [n for n in near if n[0] <= 0.004]
            if near and not min(near)[1]:
                dropped[mark] += 1
                continue
            out[mark].append(h)
    return out, dict(dropped)


# ── Bluebeam Revu: the marked set as Count markups in a copy of each plan file ───────────────────────────────────
def _hex(h, default=(1.0, 0.0, 0.0)):
    h = str(h or "").lstrip("#")
    if len(h) == 6 and all(c in "0123456789abcdefABCDEF" for c in h):
        return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return default


def condition_label(c: dict, cid) -> str:
    return str(c.get("finish_tag") or c.get("name") or cid)


def condition_rgb(c: dict):
    return _hex(c.get("color") or (c.get("look") or {}).get("color"))


def bluebeam_export(source_dir: Path, ann: dict, include_pencil=False, sheet=None, schedule_sheet=None) -> tuple:
    """(bytes, filename suffix, report). One PDF (a single plan file) or a zip of PDFs: each plan file that carries
    count markers, copied with one Revu Count group per condition per page, and on schedule_sheet each condition's
    total in a callout beside the schedule row that carries its tag. The plan files themselves are never changed."""
    by_id = {c.get("id"): c for c in ann.get("conditions") or [] if isinstance(c, dict)}
    files = collections.defaultdict(lambda: collections.defaultdict(list))
    for s in ann.get("shapes") or []:
        if s.get("measure_role") != "count" or not s.get("verts_norm"):
            continue
        if not include_pencil and not _kept(s):
            continue
        if sheet and not same_sheet(s.get("sheet_id") or "", sheet):
            continue
        name, page0 = sheet_key(s.get("sheet_id") or "")
        files[Path(name).name][(page0, s.get("condition_id"))].append(s["verts_norm"][0])
    sched = sheet_key(schedule_sheet) if schedule_sheet else None
    if sched and sched[0] not in files:
        files[Path(sched[0]).name]  # the schedule's file is written even when its pages carry no markers
    outs, report = [], {"files": [], "not_found": []}
    totals = collections.Counter()
    for groups in files.values():
        for (_p, cid), pts in groups.items():
            totals[condition_label(by_id.get(cid) or {}, cid)] += len(pts)
    for fname, groups in sorted(files.items()):
        path = Path(source_dir) / fname
        if not path.exists():
            report["not_found"].append(fname)
            continue
        doc = pdfdoc.open_pdf(str(path))
        try:
            frames = {p: PageFrame(doc[p]) for p in {k[0] for k in groups} if p < len(doc)}
        finally:
            doc.close()
        counts = []
        for (page0, cid), pts in sorted(groups.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
            if page0 not in frames:
                continue
            c = by_id.get(cid) or {}
            counts.append({"page": page0 + 1, "subject": condition_label(c, cid)[:120], "rgb": condition_rgb(c),
                           "points": [frames[page0].to_points(*p) for p in pts]})
        callouts = None
        if sched and sched[0] == fname:
            callouts = {"page": sched[1] + 1, "qty": dict(totals), "side": "right", "subject": "Takeoff Qty"}
        buf = io.BytesIO()
        rep = bb.write_markups(path, buf, counts=counts, callouts=callouts, author="OpenTakeoff")
        outs.append((fname, buf.getvalue()))
        report["files"].append({"file": fname, "count_groups": len(counts),
                                "markers": sum(len(g["points"]) for g in counts),
                                **{k: v for k, v in rep.items() if k in ("callouts", "not_in_schedule")}})
    if not outs:
        return None, None, report
    if len(outs) == 1:
        return outs[0][1], ".pdf", report
    z = io.BytesIO()
    with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
        for fname, data in outs:
            zf.writestr(f"{Path(fname).stem} - Bluebeam.pdf", data)
    return z.getvalue(), ".zip", report


def pdf_count_markups(path: Path) -> list:
    """Revu Count markups in a PDF: [{page (1-based), subject, at_norm: [[x, y]...], author}] in visual page fractions."""
    got = bb.read_counts(path)
    if not got:
        return []
    doc = pdfdoc.open_pdf(str(path))
    try:
        out = []
        for pg, subjects in sorted(got.items()):
            if pg - 1 >= len(doc):
                continue
            f = PageFrame(doc[pg - 1])
            for subj, pts in subjects.items():
                out.append({"page": pg, "subject": subj, "at_norm": [f.to_norm(p["x"], p["y"]) for p in pts],
                            "authors": sorted({p.get("author") or "" for p in pts} - {""})})
        return out
    finally:
        doc.close()
