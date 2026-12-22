"""Symbol sweep taught by count markers, count_takeoff's untagged-fixture check, the Bluebeam flavour of the marked-set
export and the PDF path of the Bluebeam import (marker_symbols.py, bluebeam_markups.py, marker_sweep.py,
bluebeam_import.read_pdf). Synthetic drawings of a fictional clinic."""
import io
import zipfile
from pathlib import Path

import pytest
from reportlab.pdfgen import canvas

import bluebeam_markups as bb
import bluebeam_import
import marker_sweep as mw
import marker_symbols as ms
import pdfdoc
import watermark

W, H = 1224, 792            # 17x11 sheet, points

# fixture F1: a 16 pt square with both diagonals; F2: a 16 pt triangle with a bar; both black
F1_AT = [(200, 200), (300, 200), (400, 200), (500, 200), (600, 320)]       # (600, 320) carries no tag
F2_AT = [(200, 450), (320, 450), (440, 450)]
TAGGED_F1 = F1_AT[:4]


def _square(c, x, y, s=16):
    # reportlab's y grows up; the drawing frame used by the tools grows down: convert once here
    yb = H - y
    c.line(x - s / 2, yb - s / 2, x + s / 2, yb - s / 2)
    c.line(x + s / 2, yb - s / 2, x + s / 2, yb + s / 2)
    c.line(x + s / 2, yb + s / 2, x - s / 2, yb + s / 2)
    c.line(x - s / 2, yb + s / 2, x - s / 2, yb - s / 2)
    c.line(x - s / 2, yb - s / 2, x + s / 2, yb + s / 2)
    c.line(x - s / 2, yb + s / 2, x + s / 2, yb - s / 2)


def _triangle(c, x, y, s=16):
    yb = H - y
    c.line(x - s / 2, yb - s / 2, x + s / 2, yb - s / 2)
    c.line(x + s / 2, yb - s / 2, x, yb + s / 2)
    c.line(x, yb + s / 2, x - s / 2, yb - s / 2)
    c.line(x - s / 3, yb - s / 6, x + s / 3, yb - s / 6)


def _text(c, x, y, s, size=8):
    c.setFont("Helvetica", size)
    c.drawString(x, H - y, s)


@pytest.fixture
def plan(tmp_path) -> Path:
    path = tmp_path / "sample-clinic-E1.pdf"
    c = canvas.Canvas(str(path), pagesize=(W, H), invariant=1)
    c.setStrokeColorRGB(0, 0, 0)
    c.setLineWidth(0.8)
    for x, y in F1_AT:
        _square(c, x, y)
    for x, y in TAGGED_F1:
        _text(c, x + 12, y - 10, "F1")
    for x, y in F2_AT:
        _triangle(c, x, y)
        _text(c, x + 12, y - 10, "F2")
    _text(c, 900, 760, "SAMPLE CLINIC  E1  LIGHTING PLAN", 14)
    c.showPage()
    # page 2: the fixture schedule
    _text(c, 100, 100, "LIGHT FIXTURE SCHEDULE", 12)
    for i, (mark, desc) in enumerate((("F1", "2x2 LED TROFFER"), ("F2", "LED DOWNLIGHT"), ("F3", "EXIT SIGN"))):
        _text(c, 100, 130 + 20 * i, mark, 10)
        _text(c, 140, 130 + 20 * i, desc, 10)
    c.line(320, H - 115, 320, H - 185)          # the table's right border
    c.showPage()
    c.save()
    return path


def test_learn_from_markers_then_count(plan):
    doc = pdfdoc.open_pdf(str(plan))
    try:
        page = doc[0]
        temps, rep = ms.learn(page, [("Fixture F1", F1_AT[0]), ("Fixture F2", F2_AT[0])], "E1")
        assert rep["used"] == 2 and not rep["no_glyph"]
        got = ms.count(ms.match(page, temps))
    finally:
        doc.close()
    assert got == {"Fixture F1": len(F1_AT), "Fixture F2": len(F2_AT)}


def test_audit_finds_the_untagged_fixture_only(plan):
    doc = pdfdoc.open_pdf(str(plan))
    try:
        a = ms.fixture_audit(doc[0], ["F1", "F2"])
    finally:
        doc.close()
    assert a["tags"] == 7
    assert [(u["looks_like"], u["x"], u["y"]) for u in a["untagged_symbols"]] == [("F1", 600, 320)]
    assert a["tags_without_symbol"] == []


def test_fixture_check_in_canvas_fractions(plan):
    got = mw.fixture_check(plan.parent, plan.name, ["F1", "F2"])
    assert [u["looks_like"] for u in got["untagged"]] == ["F1"]
    x, y = got["untagged"][0]["at_norm"]
    assert abs(x - 600 / W) < 0.002 and abs(y - 320 / H) < 0.002
    assert got["tags_without_symbol"] == []


def test_bluebeam_round_trip_counts_and_callouts(plan, tmp_path):
    out = tmp_path / "marked.pdf"
    rep = bb.write_markups(plan, out, counts=[{"page": 1, "subject": "Claude F1", "points": F1_AT, "rgb": [1, 0.5, 0]}],
                           callouts={"page": 2, "qty": {"F1": 5, "F2": 3, "F9": 1}, "side": "right"})
    assert rep["counts"][0]["placed"] == 5
    assert rep["callouts"]["placed"] == {"F1": 5, "F2": 3} and rep["callouts"]["no_row_for"] == ["F9"]
    counts = bb.read_counts(out)
    assert {k: len(v) for k, v in counts[1].items()} == {"Claude F1": 5}
    pts = sorted((round(p["x"]), round(p["y"])) for p in counts[1]["Claude F1"])
    assert pts == sorted(F1_AT)
    assert bb.callout_quantities(out, 2, ["F1", "F2", "F3"]) == {"qty": {"F1": 5, "F2": 3}, "unmatched_callouts": []}
    # the callouts sit past the table's right border, clear of the schedule text
    tips = [c["tip"][0] for c in bb.read_callouts(out, 2)]
    assert tips and min(tips) > 320
    # the source is untouched and refused as a destination
    assert bb.read_counts(plan) == {}
    with pytest.raises(ValueError):
        bb.write_markups(plan, plan, counts=[])


def test_rewrite_replaces_only_its_own_group(plan, tmp_path):
    a, b = tmp_path / "a.pdf", tmp_path / "b.pdf"
    bb.write_markups(plan, a, counts=[{"page": 1, "subject": "Hand count", "points": F1_AT[:2]},
                                      {"page": 1, "subject": "Claude F1", "points": F1_AT}])
    bb.write_markups(a, b, counts=[{"page": 1, "subject": "Claude F1", "points": F1_AT[:3]}])
    assert {k: len(v) for k, v in bb.read_counts(b)[1].items()} == {"Hand count": 2, "Claude F1": 3}


def _marker(sheet, cid, x, y, reviewed=True):
    return {"sheet_id": sheet, "condition_id": cid, "measure_role": "count", "verts_norm": [[x / W, y / H]],
            "origin": {"reviewed": reviewed}}


def test_sweep_taught_by_markers(plan):
    sheet = plan.name
    # the estimator counted two F1 and one F2 by hand; the sweep finds the rest of F1, never an F2 as an F1
    ann = {"conditions": [{"id": "c1", "finish_tag": "F1"}, {"id": "c2", "finish_tag": "F2"}],
           "shapes": [_marker(sheet, "c1", *F1_AT[0]), _marker(sheet, "c1", *F1_AT[1]), _marker(sheet, "c2", *F2_AT[0]),
                      _marker(sheet, "c1", 900, 700, reviewed=False)]}     # a pencil marker teaches nothing
    assert mw.teaching_sheets(ann, "c1") == [sheet]
    out = mw.sweep(plan.parent, ann, "c1", [sheet], [sheet])
    assert out["seed"]["markers"] == 2 and out["seed"]["shapes"] == 1 and not out["seed"]["thin"]
    row = out["sheets"][0]
    assert row["already_marked"] == 2
    found = sorted((round(m["at_norm"][0] * W), round(m["at_norm"][1] * H)) for m in row["matches"])
    assert found == sorted(F1_AT[2:])
    assert out["totals"] == {"matches": 3, "withheld": 0, "dropped": 0, "with_seed": 3, "already_marked": 2}
    # a condition with no kept markers searches nothing, and says so
    none = mw.sweep(plan.parent, {"conditions": ann["conditions"], "shapes": []}, "c1", [], [sheet])
    assert none["totals"]["matches"] == 0 and "no kept count markers" in none["note"]


def test_bluebeam_export_kept_counts_and_schedule(plan, tmp_path):
    sheet = plan.name
    ann = {"conditions": [{"id": "c1", "finish_tag": "F1", "color": "#00ff00"}],
           "shapes": [_marker(sheet, "c1", x, y) for x, y in F1_AT] + [_marker(sheet, "c1", 900, 700, reviewed=False)]}
    data, ext, rep = mw.bluebeam_export(plan.parent, ann, schedule_sheet=f"{sheet}#2")
    assert ext == ".pdf" and rep["files"][0]["markers"] == 5          # the pencil marker is left out
    out = tmp_path / "export.pdf"
    out.write_bytes(data)
    counts = bb.read_counts(out)[1]["F1"]
    assert sorted((round(p["x"]), round(p["y"])) for p in counts) == sorted(F1_AT)
    assert bb.callout_quantities(out, 2, ["F1", "F2"])["qty"] == {"F1": 5}
    # with pencil, and with a second plan file: a zip of copies
    other = tmp_path / "second.pdf"
    other.write_bytes(plan.read_bytes())
    ann["shapes"].append(_marker("second.pdf", "c1", *F1_AT[0]))
    data, ext, rep = mw.bluebeam_export(plan.parent, ann, include_pencil=True)
    assert ext == ".zip" and sorted(zipfile.ZipFile(io.BytesIO(data)).namelist()) == [
        "sample-clinic-E1 - Bluebeam.pdf", "second - Bluebeam.pdf"]
    assert sum(f["markers"] for f in rep["files"]) == 7
    # nothing kept: nothing written
    assert mw.bluebeam_export(plan.parent, {"conditions": [], "shapes": []})[0] is None


def test_import_reads_count_markups_from_a_pdf(plan, tmp_path):
    marked = tmp_path / "marked.pdf"
    bb.write_markups(plan, marked, counts=[{"page": 1, "subject": "Demo Lights", "points": F1_AT},
                                           {"page": 1, "subject": "Demo Devices", "points": F2_AT}])
    staged = bluebeam_import.read(marked.read_bytes(), "marked.pdf")
    got = {c["subject"]: (c["measure_kind"], c["quantity"], len(c["markers"])) for c in staged["conditions"]}
    assert got == {"Demo Lights": ("count", 5.0, 5), "Demo Devices": ("count", 3.0, 3)}
    assert staged["pdf"]["pages"] == 2
    x, y = next(c for c in staged["conditions"] if c["subject"] == "Demo Devices")["markers"][0]["at_norm"]
    assert (round(x * W), round(y * H)) in F2_AT
    with pytest.raises(bluebeam_import.BluebeamError):
        bluebeam_import.read(plan.read_bytes(), "plan.pdf")           # no Count markups


def test_pdf_import_places_markers_and_joins_a_condition_the_project_already_counts(plan, tmp_path, monkeypatch):
    import json
    import shutil
    from fastapi.testclient import TestClient
    import main
    import store
    monkeypatch.setattr(store, "PROJECTS_DIR", tmp_path / "projects")
    src = tmp_path / "projects" / "p1" / "source"
    src.mkdir(parents=True)
    shutil.copy(plan, src / plan.name)
    (src.parent / "project.json").write_text(json.dumps({
        "id": "p1", "name": "Fictional Sample Clinic",
        "source_files": [{"name": plan.name, "pages": 2, "sha256": "not-this-copy"}]}))
    ann_path = src.parent / "takeoff_canvas" / "annotations.json"
    ann_path.parent.mkdir()
    mine = {"id": "mine", "finish_tag": "Demo Devices", "trade": "electrical", "measure_kind": "count"}
    ann_path.write_text(json.dumps({"schema": "spline.takeoff_canvas.v1", "project_id": "p1", "sheets": [],
                                    "shapes": [], "conditions": [mine]}))
    marked = tmp_path / plan.name            # the plan as it came back from Revu: same name, same pages
    bb.write_markups(plan, tmp_path / "m.pdf", counts=[{"page": 1, "subject": "Demo Lights", "points": F1_AT},
                                                       {"page": 1, "subject": "Demo Devices", "points": F2_AT[:2]},
                                                       {"page": 1, "subject": "demo devices", "points": F2_AT[2:]}])
    shutil.move(tmp_path / "m.pdf", marked)
    client = TestClient(main.app)

    def post():
        r = client.post("/api/projects/p1/import/bluebeam-markups", files={"file": (plan.name, marked.read_bytes())},
                        data={"commit": "true"})
        assert r.status_code == 200, r.text
        return r.json()

    done = post()
    assert done["plan"]["by"] == "same file name and page count"
    c = done["committed"]
    assert c["placed_markers"] == 8 and [a["subject"] for a in c["added"]] == ["Demo Lights"]
    assert sorted(j["placed"] for j in c["joined"]) == [1, 2] and {j["id"] for j in c["joined"]} == {"mine"}
    ann = json.loads(ann_path.read_text())
    assert next(x for x in ann["conditions"] if x["id"] == "mine") == mine          # the condition itself untouched
    assert sum(1 for s in ann["shapes"] if s["condition_id"] == "mine" and s["origin"]["reviewed"]) == 3
    again = post()["committed"]                                                        # the same file twice adds nothing
    assert again["import_id"] is None and again["placed_markers"] == 0
    r = client.delete(f"/api/projects/p1/import/bluebeam-markups/{c['import_id']}")
    assert r.status_code == 200 and r.json()["markers_removed"] == 8
    ann = json.loads(ann_path.read_text())
    assert ann["conditions"] == [mine] and ann["shapes"] == []


def test_pages_sharing_one_annots_array_each_get_only_their_own_markers(plan, tmp_path):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, NameObject
    w = PdfWriter(clone_from=PdfReader(str(plan)))
    shared = w._add_object(ArrayObject())
    for page in w.pages:                      # as an optimiser leaves it: one empty array for every page
        page[NameObject("/Annots")] = shared
    merged = tmp_path / "merged.pdf"
    with open(merged, "wb") as f:
        w.write(f)
    out = tmp_path / "out.pdf"
    bb.write_markups(merged, out, counts=[{"page": 1, "subject": "F1", "points": F1_AT}])
    got = {(m["page"], m["subject"]): len(m["at_norm"]) for m in mw.pdf_count_markups(out)}
    assert got == {(1, "F1"): 5}


def test_one_pass_sweeps_several_conditions_and_drops_a_symbol_taught_twice(plan):
    sheet = plan.name
    ann = {"conditions": [{"id": "a"}, {"id": "b"}], "shapes": [_marker(sheet, "a", *F1_AT[0]), _marker(sheet, "b", *F2_AT[0])]}
    got = mw.sweep_set(plan.parent, ann, {"a": [sheet], "b": [sheet]})
    assert (got["a"]["shapes"], got["b"]["shapes"]) == (1, 1)
    assert len(got["a"]["sheets"][sheet]["matches"]) == len(F1_AT) - 1 and got["a"]["sheets"][sheet]["already_marked"] == 1
    assert len(got["b"]["sheets"][sheet]["matches"]) == len(F2_AT) - 1
    # the same square counted as "a" here and as "c" there teaches neither: a guess between them is not a count
    ann["conditions"].append({"id": "c"})
    ann["shapes"].append(_marker(sheet, "c", *F1_AT[1]))
    got = mw.sweep_set(plan.parent, ann, {"a": [sheet], "c": [sheet]})
    assert got["a"]["shapes"] == 0 and got["a"]["unlearned"] == {"same_symbol_as_another_condition": 1}
    assert got["a"]["sheets"] == {} and got["c"]["sheets"] == {}


def test_a_schedule_read_as_whole_lines_gives_its_marks_not_its_wrapped_words():
    import main

    def row(text, x):
        return {"key": text, "cells": {"ROOM": {"text": text, "bbox": [x, 0.1, 0.6, 0.11]}}}
    table = {"source": "text_layer", "rows": [
        row("TYPE FIXTURE TYPE SOURCE MOUNTING", 0.0948), row("L1 2X4 LED TROFFER", 0.0948),
        row("DIMMING", 0.0948), row("L2-4 4' LINEAR SLOT", 0.0948), row("D 6\" DOWNLIGHT", 0.0948),
        row("AT 3000K", 0.11), row("1. ALL FIXTURES BY OWNER", 0.0942)]}
    assert main._line_schedule_marks(table) == [("L1", "2X4 LED TROFFER"), ("L2-4", "4' LINEAR SLOT"),
                                                ("D", "6\" DOWNLIGHT")]
    assert main._line_schedule_marks({**table, "source": "plan_index"}) is None


def test_a_page_with_an_explicit_null_annots_is_read_swept_and_written(plan, tmp_path):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, NullObject
    w = PdfWriter(clone_from=PdfReader(plan))
    for page in w.pages:
        page[NameObject("/Annots")] = NullObject()
    src = tmp_path / "null-annots.pdf"
    w.write(src)
    assert bb.read_counts(src) == {}
    doc = pdfdoc.open_pdf(str(src))
    try:
        assert doc[0].annots() == [] and pdfdoc.drawings(doc[0])
    finally:
        doc.close()
    rep = bb.write_markups(src, tmp_path / "out.pdf", counts=[{"page": 1, "subject": "F1", "points": F1_AT}])
    assert rep["counts"][0]["placed"] == 5
    data = (tmp_path / "out.pdf").read_bytes()
    assert watermark.stamp_pdf(data) != data      # stamp_pdf hands back the input when it fails


def test_a_mark_repeated_in_the_notes_does_not_outvote_the_schedule_column(tmp_path):
    path = tmp_path / "schedule.pdf"
    c = canvas.Canvas(str(path), pagesize=(W, H), invariant=1)
    for y, mark in ((100, "F1"), (120, "F2"), (140, "F3")):
        _text(c, 100, y, mark)
    for y in range(300, 400, 20):
        _text(c, 500, y, "F1")
    c.save()
    assert {m: round(r["x0"]) for m, r in bb.schedule_rows(path, 1, ["F1", "F2", "F3"]).items()} == {
        "F1": 100, "F2": 100, "F3": 100}
