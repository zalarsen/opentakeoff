"""trade_takeoff's options: marks given with the call, marks skipped, options saved per project, the brief answer. The tag scan
itself is pinned in test_count_takeoff; here each sheet's count is a stub that records the marks it was asked for."""
import pytest

from test_agent_shapes import HDR, ws  # noqa: F401 - ws is a fixture

URL = "/api/projects/p1/canvas/trade-takeoff"
TAGS = {"L2": 3, "C1": 2, "X1": 2}          # a fictional clinic's lighting plan, plan.pdf#2


@pytest.fixture
def plan(ws, monkeypatch):  # noqa: F811
    import main
    import plan_index
    client, root = ws
    (root / "p1" / "source").mkdir()
    monkeypatch.setattr(plan_index, "graph", lambda d: {"rooms": [], "tables": []})
    monkeypatch.setattr(main, "_tagged_sheets", lambda pid, marks, trade="": [
        {"sheet_id": "plan.pdf#2", "tags": sum(TAGS[m] for m in marks if m in TAGS), "marks": 2, "areas": [],
         "demolition": False, "by_mark": {m: TAGS[m] for m in marks if m in TAGS}, "at": {}}])
    asked = []

    async def count(project_id, body, request, u, operation_id=None):
        asked.append([m.mark for m in body.marks])
        return {"proposed_count": 0, "conditions_created": [], "counts": [
            {"mark": m.mark, "tags": TAGS.get(m.mark, 0)} for m in body.marks]}

    async def opened(project_id, body, request):
        return {}
    monkeypatch.setattr(main, "_count_takeoff_sheet", count)
    monkeypatch.setattr(main, "agent_open_sheet", opened)
    return client, asked


def test_marks_given_with_the_call_are_counted_skipped_and_kept_for_the_next_run(plan):
    client, asked = plan
    out = client.post(URL, json={"trade": "electrical", "marks": [{"mark": "l2", "description": "2x2 troffer"},
                                                                  {"mark": "C1"}, {"mark": "X1"}],
                                 "skip_marks": ["X1"], "save_options": True}, headers=HDR)
    assert out.status_code == 200, out.text
    out = out.json()
    assert asked == [["L2", "C1"]]
    assert out["totals"] == {"L2": 3, "C1": 2} and out["by_sheet"] == {"plan.pdf#2": "L2 3, C1 2"}
    assert out["descriptions"] == {"L2": "2x2 troffer"} and out["options_in_use"]["skip_marks"] == ["X1"]
    assert "sheets" not in out and "marks" not in out, "the brief answer leaves out what totals and by_sheet say"
    # saved: the next run with no options counts the same marks
    again = client.post(URL, json={"trade": "electrical"}, headers=HDR).json()
    assert again["totals"] == {"L2": 3, "C1": 2}
    full = client.post(URL, json={"trade": "electrical", "skip_marks": [], "detail": "full"}, headers=HDR).json()
    assert full["totals"] == {"L2": 3, "C1": 2, "X1": 2} and full["marks"] == ["L2", "C1", "X1"]
    cleared = client.post(URL, json={"trade": "electrical", "clear_options": True}, headers=HDR).json()
    assert cleared["status"] == "no_schedule" and "marks" in cleared["next"]


def test_options_out_of_range_are_refused(plan):
    client, _ = plan
    assert client.post(URL, json={"trade": "electrical", "max_sheets": 40}, headers=HDR).status_code == 422
    assert client.post(URL, json={"trade": "electrical", "sweep_sheets": "nearby"}, headers=HDR).status_code == 422
