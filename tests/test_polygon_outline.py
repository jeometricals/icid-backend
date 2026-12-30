"""A bundle's drawn outline (Phase 2b): its area, its checks, migration 068, and what marks one to be measured again."""

import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import pytest

from api.queries.pir_import import import_pir_drawings
from api.queries.pir_pages import update_page_scale
from api.services.corner_quadrant import COEF_TABLE
from api.services.polygon_outline import OutlineError, check_outline, outline_paths, outline_summary

ROOT = Path(__file__).resolve().parents[1]
# The frontend's src/lib/__tests__/polygonOutlines.json is the same file: both work the same outlines out
CASES = json.loads((ROOT / "tests" / "fixtures" / "polygon_outlines.json").read_text(encoding="utf-8"))
ID = UUID("e2000000-0000-4000-8000-000000000001")


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_each_outline_comes_to_its_area_or_its_refusal(case):
    outline = case["outline"]
    if "error" in case:
        with pytest.raises(OutlineError) as refused:
            check_outline(outline["vertices"], outline["segments"], case["scale"])
        assert str(refused.value) == case["error"]
    else:
        assert check_outline(outline["vertices"], outline["segments"], case["scale"])[1] == Decimal(str(case["area"]))


def square(**side):
    """A 10 ft square at 10 px/ft, its first side as given."""
    sides = [{"from": n, "to": (n + 1) % 4, "kind": "line"} for n in range(4)]
    sides[0].update(side)
    return [{"x": x, "y": y} for x, y in ((0, 0), (100, 0), (100, 100), (0, 100))], sides


@pytest.mark.parametrize("side, problem", [
    ({"from": 1}, "Side 1 must run from point 0 to point 1"),
    ({"to": 2}, "Side 1 must run from point 0 to point 1"),
    ({"kind": "arc"}, "Side 1 is an arc: give its bulge"),
    ({"bulge": 3}, "Side 1 is a line: it takes no bulge"),
])
def test_a_broken_chain_of_sides_is_refused(side, problem):
    with pytest.raises(OutlineError, match=problem):
        check_outline(*square(**side), 10)


def test_a_missing_side_and_a_point_that_isnt_a_number_are_refused():
    vertices, sides = square()
    with pytest.raises(OutlineError, match="An outline of 4 points has 4 sides, not 3"):
        check_outline(vertices, sides[:3], 10)
    with pytest.raises(OutlineError, match="must be numbers"):
        check_outline([{"x": float("nan"), "y": 0}, *vertices[1:]], sides, 10)


@pytest.mark.parametrize("bulge", [5, 10, 20, 50])
def test_an_arc_is_the_oe_sheets_coefficient_out_and_in(bulge):
    cap = COEF_TABLE[Decimal(bulge) / 100] * Decimal(bulge) / 10 * 10
    for sign in (1, -1):
        _, area = check_outline(*square(kind="arc", bulge=bulge * sign), 10)
        assert abs(area - (100 + sign * cap)) <= Decimal("0.005")


def test_an_arc_out_is_drawn_out_whichever_way_round():
    for order in (1, -1):
        vertices, _ = square()
        vertices = vertices[::order]
        sides = [{"from": n, "to": (n + 1) % 4, "kind": "arc", "bulge": 10} for n in range(4)]
        points = [point for path in outline_paths({"vertices": vertices, "segments": sides}) for point in path]
        assert (min(x for x, _ in points), max(y for _, y in points)) == (pytest.approx(-10), pytest.approx(110))


def test_the_summary_counts_vertices_and_arcs():
    vertices, sides = square()
    assert outline_summary({"vertices": vertices, "segments": sides}) == "Polygon (4 vertices, 0 arcs)"


def test_migration_068_and_the_schema_agree():
    migration = " ".join((ROOT / "migrations" / "068_polygon_outlines.sql").read_text(encoding="utf-8").split())
    schema = " ".join((ROOT / "schema.sql").read_text(encoding="utf-8").split())
    for text in ("'corner_quadrant', 'polygon_with_arcs'))",
                 "jsonb_array_length(outer_dimensions -> 'vertices') BETWEEN 3 AND 50",
                 '(@.kind == "line" || (@.kind == "arc" && @.bulge.type() == "number"))'):
        assert text in migration and text in schema
    assert "ALTER COLUMN area_share_fraction TYPE NUMERIC(9,8);" in migration
    # It checks itself: a share that changed stops it
    assert "IF changed <> 0 THEN RAISE EXCEPTION" in migration and migration.endswith("COMMIT;")


@pytest.mark.parametrize("run, pages", [
    (("pir_pages", lambda: update_page_scale(ID, Decimal("12"))), "pg"),
    (("pir_import", lambda: import_pir_drawings(ID, ID, [], [], [], [], [], [], [])), "page_settings"),
], ids=["set-scale", "import"])
def test_a_new_scale_marks_the_pages_polygons_to_be_measured_again(run, pages):
    """Their corners are page pixels, so their feet follow the scale; rectangles are in feet and stand."""
    module, call = run
    with patch(f"api.queries.{module}.run_query", return_value=[]) as query:
        call()
    sql = " ".join(query.call_args.args[0].split())
    assert f"SET needs_remeasure = true, updated_at = now() FROM {pages} written" in sql
    assert ("WHERE fm.outer_shape = 'polygon_with_arcs' AND fm.retired_at IS NULL AND NOT fm.needs_remeasure "
            "AND was.scale_px_per_ft IS DISTINCT FROM written.scale_px_per_ft") in sql
    assert "'page scale changed'" in sql
