import math
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest

from api.services.construction_measure import (
    outline_lines,
    bundle_numbers,
    calc_groups,
    compute_measure,
    flag_areas,
    flag_ranges,
    shape_terms,
)
from api.services.construction_report import (
    CALC_WIDTH,
    CALC_WIDTH_TWO,
    CERT_H,
    CERT_Y,
    INSPECTED_X,
    LEFT,
    PRINT_CELL_WIDTH,
    RIGHT,
    calc_lines,
    caption_placement,
    ir_line,
    label_fits,
    SIGNATURE_MAX_WIDTH,
    key_entries,
    material_label,
    property_class,
    reason_text,
    report_layout,
    signature_box,
    tax_map_block,
)
from api.services.construction_sketch import (
    MIN_POINTS_PER_FOOT,
    MULTI_SHEET_MESSAGE,
    NO_SCALE_MESSAGE,
    SketchError,
    SketchItem,
    fit_to_pane,
    material,
    north_degrees,
    number_items,
    placed_outline,
    reading_order,
    shape_outline,
    sketch_items,
)

# ---------------------------------------------------------------------------
# The Construction Measure: per flag, then per thickness at the DOT rates
# ---------------------------------------------------------------------------

RATES = {"cost_per_sf_4in": Decimal("11.54"), "cost_per_sf_7in": Decimal("12.64")}


def flag(thickness: str, gross: str, quantity: str, assessable: bool = True) -> dict:
    """
    Build a flag as list_report_flags gives it, for the measure.
    Takes its thickness, its gross area, its quantity (override or net) and whether it was surveyed assessable.
    Returns the dict.
    """
    return {"surveyed_thickness": thickness, "computed_quantity": Decimal(gross), "quantity": Decimal(quantity),
            "surveyed_is_assessable": assessable}


def row(measure, thickness: str):
    """
    Find a thickness's row in a Measure.
    Takes the Measure and the thickness.
    Returns the row.
    """
    return next(r for r in measure.rows if r.thickness == thickness)


class TestFlagAreas:
    def test_an_assessable_flag_is_assessed_at_its_net_quantity(self):
        assert flag_areas(flag("4in", "25", "20")) == (Decimal(25), Decimal(20), Decimal(5))

    def test_a_flag_surveyed_non_assessable_is_all_non_assessable(self):
        assert flag_areas(flag("4in", "90.25", "90.25", assessable=False)) == (Decimal("90.25"), 0, Decimal("90.25"))

    def test_an_override_above_the_gross_area_never_makes_non_assessable_negative(self):
        assert flag_areas(flag("4in", "25", "30")) == (Decimal(25), Decimal(30), Decimal(0))

    def test_a_clip_at_the_property_line_comes_off_the_assessable_part(self):
        clipped = {**flag("4in", "25", "20"), "clipped_sf": Decimal("4.50")}
        assert flag_areas(clipped) == (Decimal(25), Decimal("15.50"), Decimal("9.50"))

    def test_a_clip_never_takes_the_assessable_part_below_zero(self):
        assert flag_areas({**flag("4in", "25", "20"), "clipped_sf": Decimal("30")}) == (Decimal(25), 0, Decimal(25))

    def test_a_clip_on_a_flag_surveyed_non_assessable_changes_nothing(self):
        clipped = {**flag("4in", "25", "25", assessable=False), "clipped_sf": Decimal("5")}
        assert flag_areas(clipped) == (Decimal(25), 0, Decimal(25))


class TestComputeMeasure:
    def test_every_row_is_listed_in_the_forms_order(self):
        measure = compute_measure([], RATES)
        assert [r.thickness for r in measure.rows] == ["4in", "7in_as_4in", "7in"]
        assert measure.estimated_sf == 0 and measure.estimated_cost == 0

    def test_the_138_22_227_street_walkthrough(self):
        # 4": the non-assessable flag (90.25) and one assessable flag, 160.69 gross of which 113.19 net; 7": 171.81 / 94.14
        flags = [flag("4in", "90.25", "90.25", assessable=False), flag("4in", "160.69", "113.19"),
                 flag("7in", "171.81", "94.14")]
        measure = compute_measure(flags, RATES)
        four = row(measure, "4in")
        assert (four.total_sf, four.non_assessable_sf, four.assessable_sf) == (
            Decimal("250.94"), Decimal("137.75"), Decimal("113.19"))
        assert four.cost == Decimal("113.19") * Decimal("11.54")
        assert row(measure, "7in").cost == Decimal("94.14") * Decimal("12.64")
        assert measure.estimated_sf == Decimal("207.33")  # the assessable total, as DOT's sheets print it
        assert round(measure.estimated_cost, 2) == Decimal("2496.14")

    def test_7in_assessed_as_4in_is_billed_at_the_4in_rate(self):
        measure = compute_measure([flag("7in_as_4in", "50", "50")], RATES)
        as_four = row(measure, "7in_as_4in")
        assert as_four.rate == Decimal("11.54") and as_four.cost == Decimal("577.00")
        assert row(measure, "7in").assessable_sf == 0

    def test_decimal_precision_is_kept_until_display(self):
        measure = compute_measure([flag("4in", "1.005", "1.005")] * 3, RATES)
        assert row(measure, "4in").assessable_sf == Decimal("3.015")
        assert row(measure, "4in").cost == Decimal("3.015") * Decimal("11.54")

    def test_without_rates_there_is_no_cost(self):
        measure = compute_measure([flag("4in", "10", "10")], {"cost_per_sf_4in": None, "cost_per_sf_7in": None})
        assert row(measure, "4in").cost is None and measure.estimated_cost is None
        assert measure.estimated_sf == 10

    def test_the_estimate_counts_only_what_is_assessed(self):
        measure = compute_measure([flag("4in", "90.25", "90.25", assessable=False), flag("7in", "60", "40")], RATES)
        assert measure.estimated_sf == Decimal("40")


# ---------------------------------------------------------------------------
# The sketch: outlines as lib/flagGeometry.js draws them, and the fit
# ---------------------------------------------------------------------------

PAGE = UUID("50000000-0000-4000-8000-000000000001")
OTHER_PAGE = UUID("50000000-0000-4000-8000-000000000002")


def sketch_flag(x=100.0, y=100.0, L=5, W=5, rotation=0, page=PAGE, scale=10, page_rotation=0, areas=()) -> dict:
    """
    Build a rectangle flag with what the sketch reads.
    Takes its place in page pixels, its size in feet, its rotation, its page, the page's scale and rotation, and its areas.
    Returns the dict.
    """
    return {"shape": "rectangle", "dimensions": {"L": L, "W": W}, "sketch_x": x, "sketch_y": y, "rotation": rotation,
            "pir_page_id": page, "scale_px_per_ft": scale, "rotation_deg": page_rotation, "areas": list(areas)}


NO_DRAWINGS = {"features": [], "segments": []}


class TestShapes:
    def test_a_rectangle_is_L_wide_and_W_tall(self):
        assert shape_outline("rectangle", {"L": 5, "W": 3}) == [(0, 0), (5, 0), (5, 3), (0, 3)]

    def test_a_trapezoids_parallel_sides_are_centred(self):
        assert shape_outline("trapezoid", {"a": 4, "b": 6, "w": 2}) == [(1, 0), (5, 0), (6, 2), (0, 2)]

    def test_a_triangles_right_angle_is_at_the_bottom_left(self):
        assert shape_outline("triangle", {"a": 3, "b": 4}) == [(0, 0), (3, 4), (0, 4)]

    def test_an_arc_has_its_chord_at_the_bottom(self):
        points = shape_outline("arc", {"r": 2, "theta": math.pi})
        assert len(points) == 33
        assert points[0] == pytest.approx((-2, 0), abs=1e-9) and points[-1] == pytest.approx((2, 0), abs=1e-9)
        assert points[16] == pytest.approx((0, -2), abs=1e-9)

    def test_an_unknown_shape_or_no_dimensions_has_no_outline(self):
        assert shape_outline("hexagon", {"r": 1}) == [] and shape_outline("rectangle", None) == []

    def test_a_flag_is_centred_on_its_place_and_scaled(self):
        points = placed_outline(sketch_flag(L=4, W=2, scale=10), 10)
        assert points == [(80, 90), (120, 90), (120, 110), (80, 110)]

    def test_a_rotation_turns_it_clockwise_about_its_place(self):
        points = placed_outline(sketch_flag(L=4, W=2, rotation=90), 10)
        assert points[0] == pytest.approx((110, 80)) and points[2] == pytest.approx((90, 120))


class TestSketchItems:
    def test_flags_and_their_areas_are_laid_out_in_feet(self):
        area = {"shape": "rectangle", "dimensions": {"L": 1, "W": 1}, "sketch_x": 100, "sketch_y": 100, "rotation": 0}
        items = sketch_items([sketch_flag(areas=[area])], NO_DRAWINGS)
        assert [item.kind for item in items] == ["flag", "area"]
        assert items[0].points[0] == pytest.approx((7.5, 7.5))

    def test_the_page_rotation_turns_the_whole_sketch(self):
        items = sketch_items([sketch_flag(x=100, y=0, L=2, W=2, page_rotation=90)], NO_DRAWINGS)
        # (90, -10) px is (9, -1) ft, which a quarter turn clockwise puts at (1, 9)
        assert items[0].points[0] == pytest.approx((1, 9))

    def test_a_match_line_is_placed_in_its_pages_feet_turned_as_the_page_is(self):
        line = {"label": "A", "x1": 200.0, "y1": 100.0, "x2": 200.0, "y2": 300.0}
        items = sketch_items([sketch_flag(page_rotation=90)], NO_DRAWINGS, [line])
        placed = [item for item in items if item.kind == "match_line"]
        assert len(placed) == 1 and placed[0].source is line
        # 10 px/ft: (20, 10) and (20, 30) ft, turned a quarter clockwise about the origin
        assert [tuple(round(v, 6) for v in point) for point in placed[0].points] == [(-10.0, 20.0), (-30.0, 20.0)]

    def test_a_page_without_a_scale_is_named_on_a_report_of_several_sheets(self):
        with pytest.raises(SketchError) as raised:
            sketch_items([sketch_flag(scale=None)], NO_DRAWINGS, [], 2)
        assert str(raised.value) == "Set the scale of PIR page 2 first"

    def test_numbering_runs_page_after_page(self):
        page_1 = [{**sketch_flag(x=500), "id": "b", "page_number": 1, "surveyed_is_assessable": True},
                  {**sketch_flag(x=100), "id": "a", "page_number": 1, "surveyed_is_assessable": True}]
        page_2 = [{**sketch_flag(x=50, page=OTHER_PAGE), "id": "c", "page_number": 2, "surveyed_is_assessable": True}]
        items = sketch_items(page_1, NO_DRAWINGS) + sketch_items(page_2, NO_DRAWINGS)
        labels = number_items(page_2 + page_1, items)
        assert (labels["flag:a"], labels["flag:b"], labels["flag:c"]) == ("1", "2", "3")

    def test_a_page_without_a_scale_is_refused(self):
        with pytest.raises(SketchError) as raised:
            sketch_items([sketch_flag(scale=None)], NO_DRAWINGS)
        assert str(raised.value) == NO_SCALE_MESSAGE

    def test_existing_flags_are_drawn_last_and_never_fitted(self):
        # Pilot sweep #3: context only, so a far one can't shrink the sheet
        far = {"pir_page_id": PAGE, "shape": "rectangle", "dimensions": {"L": 5, "W": 5}, "sketch_x": 50000,
               "sketch_y": 100, "rotation": 0}
        items = sketch_items([sketch_flag()], {**NO_DRAWINGS, "existing_flags": [far]})
        assert [item.kind for item in items] == ["flag", "existing"]
        assert fit_to_pane(items, (36.0, 98.0, 720.0, 288.0)).points_per_foot == \
            fit_to_pane(items[:1], (36.0, 98.0, 720.0, 288.0)).points_per_foot

    def test_features_and_segments_join_the_flags(self):
        drawings = {"features": [{"feature_type": "hydrant", "sketch_x": 150, "sketch_y": 100, "rotation": 0}],
                    "segments": [{"segment_type": "curb_concrete", "points": [{"x": 0, "y": 200}, {"x": 300, "y": 200}]}]}
        items = sketch_items([sketch_flag()], drawings)
        assert [item.kind for item in items] == ["flag", "feature", "segment"]
        assert items[2].points == [(0, 20), (30, 20)]


class TestFit:
    PANE = (36.0, 98.0, 720.0, 288.0)

    def test_a_sketch_is_fitted_to_the_pane_keeping_its_proportions(self):
        items = [SketchItem("flag", [(0, 0), (50, 0), (50, 10), (0, 10)], {})]
        fit = fit_to_pane(items, self.PANE)
        assert fit.points_per_foot == pytest.approx(720 / 54)  # 50 ft wide, 4% padding each side
        # centred: the drawing's middle is the pane's
        assert fit.place((25, 5)) == pytest.approx((36 + 360, 98 + 144))

    def test_a_sketch_too_big_to_read_is_for_multi_sheet(self):
        wide = 720 / MIN_POINTS_PER_FOOT  # 180 ft, before padding
        items = [SketchItem("flag", [(0, 0), (wide, 0), (wide, 1), (0, 1)], {})]
        with pytest.raises(SketchError) as raised:
            fit_to_pane(items, self.PANE)
        assert str(raised.value) == MULTI_SHEET_MESSAGE

    def test_a_dimension_wider_than_the_drawing_gets_room(self):
        items = [SketchItem("flag", [(0, 0), (10, 0), (10, 5), (0, 5)], {})]
        narrow, wide = fit_to_pane(items, self.PANE), fit_to_pane(items, self.PANE, min_width_ft=40)
        assert wide.points_per_foot < narrow.points_per_foot
        # The drawing stays centred in the pane
        middle = (wide.place((0, 0))[0] + wide.place((10, 0))[0]) / 2
        assert middle == pytest.approx(self.PANE[0] + self.PANE[2] / 2)

    def test_y_runs_up_on_the_sheet(self):
        items = [SketchItem("flag", [(0, 0), (10, 0), (10, 10), (0, 10)], {})]
        fit = fit_to_pane(items, self.PANE)
        assert fit.place((0, 0))[1] > fit.place((0, 10))[1]


class TestNorth:
    @pytest.mark.parametrize("bearing, expected", [("N", 0), ("NE", 45), ("E", 90), ("S", 180), ("W", 270),
                                                   ("NW", 315)])
    def test_the_arrow_follows_the_bearing(self, bearing, expected):
        assert north_degrees(bearing) == expected

    def test_no_bearing_no_arrow(self):
        assert north_degrees(None) is None


# ---------------------------------------------------------------------------
# R1h.3: numbering, materials and the calculations panel
# ---------------------------------------------------------------------------

def piece(n: int, thickness: str = "4in", assessable: bool = True, x: float = 0, y: float = 0, L: float = 5,
          W: float = 5, quantity=None, areas=(), shape: str = "rectangle", dimensions=None) -> dict:
    """
    Build a flag with what the numbering and the calculations read: an id, its place (feet, y down; drawn at 1 px/ft), shape, thickness and areas.
    Takes its index, thickness, whether surveyed assessable, its top-left corner, its size, its quantity (default: its area), its areas, and a shape and dimensions other than an L x W rectangle.
    Returns the dict.
    """
    gross = Decimal(str(L * W)) if dimensions is None else Decimal("73.67")
    return {"id": UUID(f"f0000000-0000-4000-8000-0000000000{n:02d}"), "surveyed_thickness": thickness,
            "surveyed_is_assessable": assessable, "surveyed_non_assessable_reason": None if assessable else "tree",
            "shape": shape, "dimensions": dimensions or {"L": L, "W": W}, "sketch_x": x + L / 2,
            "sketch_y": y + W / 2, "rotation": 0, "pir_page_id": PAGE, "scale_px_per_ft": 1, "rotation_deg": 0,
            "computed_quantity": gross, "quantity": gross if quantity is None else Decimal(quantity),
            "areas": list(areas)}


def area(n: int, x: float = 0, y: float = 0, L: float = 2, W: float = 2, reason: str = "grass") -> dict:
    """
    Build a non-assessable area as list_report_flags nests it.
    Takes its index, top-left corner, size and reason.
    Returns the dict.
    """
    return {"id": f"a0000000-0000-4000-8000-0000000000{n:02d}", "display_order": n, "reason": reason,
            "shape": "rectangle", "dimensions": {"L": L, "W": W}, "sketch_x": x + L / 2, "sketch_y": y + W / 2,
            "rotation": 0, "computed_quantity": L * W}


class TestReadingOrder:
    def test_rows_that_arent_level_read_as_rows_left_to_right(self):
        # Two hand-drawn rows: the top row's shapes sit a little higher or lower than each other
        boxes = {"a": (10, 0.5, 15, 5.5), "b": (0, 0, 5, 5), "c": (20, -0.4, 25, 4.6), "d": (0, 5.2, 5, 10),
                 "e": (10, 5.0, 15, 9.8)}
        assert reading_order(boxes) == ["b", "a", "c", "d", "e"]

    def test_one_shape_below_another_comes_after_it(self):
        assert reading_order({"low": (0, 10, 5, 15), "high": (8, 0, 13, 5)}) == ["high", "low"]


class TestNumbering:
    def test_flags_are_numbered_and_what_isnt_assessed_gets_A_numbers(self):
        flags = [piece(1, x=20), piece(2, x=0, assessable=False), piece(3, x=10, areas=[area(1, x=11, y=1)]),
                 piece(4, x=0, y=10)]
        labels = number_items(flags, sketch_items(flags, NO_DRAWINGS))
        ids = [str(flag["id"]) for flag in flags]
        assert [labels[f"flag:{i}"] for i in ids] == ["3", "1", "2", "4"]
        # The non-assessable flag (left) reads before the area (middle)
        assert labels[f"a:flag:{ids[1]}"] == "A1"
        assert labels[f"a:area:{flags[2]['areas'][0]['id']}"] == "A2"
        assert f"a:flag:{ids[0]}" not in labels

    def test_an_area_on_a_non_assessable_flag_gets_no_A_number(self):
        flags = [piece(1, assessable=False, areas=[area(1, x=1, y=1)])]
        labels = number_items(flags, sketch_items(flags, NO_DRAWINGS))
        assert labels == {f"flag:{flags[0]['id']}": "1", f"a:flag:{flags[0]['id']}": "A1"}

    def test_a_flag_not_drawn_comes_last(self):
        flags = [{**piece(1), "sketch_x": None}, piece(2, x=50)]
        labels = number_items(flags, sketch_items(flags, NO_DRAWINGS))
        assert labels[f"flag:{flags[0]['id']}"] == "2" and labels[f"flag:{flags[1]['id']}"] == "1"

    def test_a_sheet_whose_every_flag_has_its_pir_number_shows_those(self):
        """Slice Y3a: the signed PIR's own numbers; A-numbers are unchanged."""
        flags = [{**piece(1, x=20), "pir_flag_no": "14"}, {**piece(2, x=0, assessable=False), "pir_flag_no": "12"},
                 {**piece(3, x=10), "pir_flag_no": "13A"}]
        labels = number_items(flags, sketch_items(flags, NO_DRAWINGS))
        ids = [str(flag["id"]) for flag in flags]
        assert [labels[f"flag:{i}"] for i in ids] == ["14", "12", "13A"] and labels[f"a:flag:{ids[1]}"] == "A1"

    def test_a_sheet_with_a_flag_lacking_one_keeps_reading_order(self):
        """All or nothing per sheet: one flag without a PIR number numbers the whole sheet as before."""
        flags = [{**piece(1, x=20), "pir_flag_no": "14"}, {**piece(2, x=0), "pir_flag_no": None}, piece(3, x=10)]
        labels = number_items(flags, sketch_items(flags, NO_DRAWINGS))
        assert [labels[f"flag:{flag['id']}"] for flag in flags] == ["3", "1", "2"]

    def test_the_rule_is_per_sheet(self):
        """Sheet 1 fully numbered shows its PIR numbers; sheet 2 not, so its flags keep the running numbers."""
        page_1 = [{**sketch_flag(x=0), "id": "a", "page_number": 1, "surveyed_is_assessable": True, "pir_flag_no": "7"},
                  {**sketch_flag(x=100), "id": "b", "page_number": 1, "surveyed_is_assessable": True,
                   "pir_flag_no": "8"}]
        page_2 = [{**sketch_flag(x=50, page=OTHER_PAGE), "id": "c", "page_number": 2, "surveyed_is_assessable": True}]
        items = sketch_items(page_1, NO_DRAWINGS) + sketch_items(page_2, NO_DRAWINGS)
        labels = number_items(page_1 + page_2, items)
        assert (labels["flag:a"], labels["flag:b"], labels["flag:c"]) == ("7", "8", "3")


class TestMaterials:
    @pytest.mark.parametrize("thickness, assessable, expected, label", [
        ("4in", True, "4in", '4" Conc.'), ("7in", True, "7in", '7" Conc.'), ("7in_as_4in", True, "7in", '7" Conc.'),
        ("4in", False, "non_assessable", "Tree"), ("7in", False, "non_assessable", "Tree"),
    ])
    def test_a_flag_is_filled_and_labelled_by_what_it_is(self, thickness, assessable, expected, label):
        item = SketchItem("flag", [], piece(1, thickness=thickness, assessable=assessable))
        assert material(item) == expected and material_label(item) == label

    @pytest.mark.parametrize("reason, label", [("grass", "Grass"), ("dirt", "Dirt"), ("tree_pit", "Tree Pit"),
                                               ("other", "Non-Ass."), (None, "Non-Ass."),
                                               ("other_perm_obstruction", "Non-Ass.")])
    def test_an_area_is_non_assessable_and_labelled_by_its_reason(self, reason, label):
        item = SketchItem("area", [], area(1, reason=reason))
        assert material(item) == "non_assessable" and material_label(item) == label and reason_text(reason) == label

    def test_a_driveway_is_its_own_material_labelled_DW_with_its_width(self):
        driveway = SketchItem("area", [(0, 0), (17.16, 0), (17.16, 4.41), (0, 4.41)], area(1, reason="driveway"))
        assert material(driveway) == "driveway" and material_label(driveway) == "17.16' DW"
        flag = SketchItem("flag", [(0, 0), (5, 0), (5, 5), (0, 5)],
                          {**piece(1, assessable=False), "surveyed_non_assessable_reason": "driveway"})
        assert material(flag) == "driveway" and material_label(flag) == "5.00' DW"

    def test_a_corner_quadrant_is_unfilled_labelled_corner_qd_and_not_crossed(self):
        # Pilot sweep #3 (A6): no thickness hatch
        quadrant = {**piece(1, assessable=False), "shape": "corner_quadrant",
                    "surveyed_non_assessable_reason": "corner_quadrant"}
        item = SketchItem("flag", [], quadrant)
        assert material(item) == "corner_quadrant" and material_label(item) == "Corner Qd"

    def test_an_existing_flag_is_grey_and_labelled_existing(self):
        item = SketchItem("existing", [(0, 0), (5, 0), (5, 5), (0, 5)], {"shape": "rectangle"})
        assert material(item) == "existing" and material_label(item) == "Existing"

    def test_the_key_adds_their_entries_only_when_the_sheet_has_one(self):
        plain = [SketchItem("flag", [], piece(1)), SketchItem("flag", [], piece(2, assessable=False))]
        base = key_entries(plain)
        assert [kind for kind, _ in base][-2:] == ["non_assessable_flag", "north"]
        quadrant = SketchItem("flag", [], {**piece(3, assessable=False), "shape": "corner_quadrant"})
        existing = SketchItem("existing", [], {"shape": "rectangle"})
        assert key_entries(plain + [quadrant, existing])[len(base):] == (
            ("corner_quadrant", "Corner Quadrant (Non-Assessable)"), ("existing", "Existing"))
        assert key_entries(plain + [existing])[len(base):] == (("existing", "Existing"),)

    def test_a_label_prints_only_where_it_fits(self):
        assert label_fits('4" Conc.', [(0, 0), (80, 0), (80, 30), (0, 30)])
        assert not label_fits('4" Conc.', [(0, 0), (20, 0), (20, 30), (0, 30)])  # too narrow
        assert not label_fits('4" Conc.', [(0, 0), (80, 0), (80, 12), (0, 12)])  # too short
        assert not label_fits("", [(0, 0), (80, 0), (80, 30), (0, 30)])


class TestCalculations:
    @pytest.mark.parametrize("shape, dimensions, expected", [
        ("rectangle", {"L": 33.83, "W": 4.75}, ("33.83", "4.75")),
        ("rectangle", {"L": 19, "W": 4.75}, ("19.00", "4.75")),
        ("trapezoid", {"a": 16.25, "b": 17.16, "w": 4.41}, ("0.5(16.25+17.16)", "4.41")),
        ("triangle", {"a": 3, "b": 4}, ("0.5(3.00)", "4.00")),
        ("polygon", {"vertices": [{"x": 0, "y": 0}, {"x": 1, "y": 0}, {"x": 0, "y": 1}]}, ("", "")),
        ("arc", {"r": 2, "theta": 1}, ("", "")),
        ("rectangle", None, ("", "")),
    ])
    def test_length_and_width_come_from_the_stored_dimensions(self, shape, dimensions, expected):
        assert shape_terms(shape, dimensions) == expected

    def test_each_thickness_lists_its_flags_its_pieces_and_the_measures_figures(self):
        flags = [piece(1, x=0, L=10, W=5, areas=[area(1, x=1, y=1, L=2, W=2)], quantity="46"),
                 piece(2, x=12, assessable=False), piece(3, "7in", x=20, L=4, W=5)]
        labels = number_items(flags, sketch_items(flags, NO_DRAWINGS))
        measure = compute_measure(flags, RATES)
        groups = calc_groups(flags, measure, labels)
        assert [group.label for group in groups] == ['4" Sidewalk Sq.Ft', '7" Sidewalk Sq.Ft']  # 7" as 4" has none
        four = groups[0]
        assert [(row.label, row.length, row.width, row.sub_total) for row in four.rows] == [
            ("1", "10.00", "5.00", Decimal("50")), ("2", "5.00", "5.00", Decimal("25"))]
        assert [(row.label, row.sub_total) for row in four.non_assessable_rows] == [("A1", Decimal("4")),
                                                                                   ("A2", Decimal("25"))]
        assert (four.total, four.non_assessable, four.assessable, four.adjustment) == (
            Decimal("75"), Decimal("29"), Decimal("46"), Decimal("0"))
        assert groups[1].non_assessable_rows == [] and groups[1].assessable == Decimal("20")

    def test_an_override_shows_as_an_adjustment_so_the_panel_agrees_with_box_2(self):
        flags = [piece(1, L=10, W=5, quantity="40")]  # 50 SF, nothing marked, 40 assessed
        groups = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        assert groups[0].non_assessable_rows == [] and groups[0].adjustment == Decimal("10")
        assert groups[0].non_assessable == Decimal("10")

    def test_a_clip_at_the_property_line_is_a_non_assessable_piece_so_the_panel_agrees_with_box_2(self):
        flags = [{**piece(1, L=10, W=5, areas=[area(1, x=1, y=1)], quantity="46"), "clipped_sf": Decimal("12.25")}]
        groups = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        assert [(row.label, row.length, row.width, row.sub_total) for row in groups[0].non_assessable_rows] == [
            ("1", "clipped at PL", "", Decimal("12.25")), ("A1", "2.00", "2.00", Decimal("4"))]
        assert (groups[0].non_assessable, groups[0].assessable, groups[0].adjustment) == (
            Decimal("16.25"), Decimal("33.75"), Decimal("0"))

    def test_an_area_larger_than_its_flag_is_capped_by_an_adjustment(self):
        flags = [piece(1, "7in", L=5, W=5, quantity="0", areas=[area(1, L=10, W=3)])]  # 30 SF of area on 25 SF
        groups = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        assert groups[0].adjustment == Decimal("-5") and groups[0].non_assessable == Decimal("25")

    def test_the_panel_lines_subtract_only_when_something_isnt_assessed(self):
        flags = [piece(1, L=10, W=5, areas=[area(1, x=1, y=1)], quantity="46"), piece(2, "7in", x=20)]
        groups = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        kinds = [line[0] for line in calc_lines(groups)]
        assert kinds == ["title", "heads", "row", "total", "title", "heads", "row", "total", "title", "subtraction",
                         "title", "heads", "row", "total", "title", "total"]
        assert calc_lines(groups)[9] == ("subtraction", Decimal("50"), Decimal("4"), Decimal("46"))


    @pytest.mark.parametrize("thickness, expected", [("4in", "constructed_4"), ("7in", "constructed_7"),
                                                     ("7in_as_4in", "constructed_7")])
    def test_a_row_carries_its_flags_classification_and_a_piece_none(self, thickness, expected):
        """Phase 2c: 7" assessed as 4" was built 7", so its chip says so among the 4"'s."""
        flags = [piece(1, thickness), piece(2, thickness, assessable=False, x=10)]
        [group] = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        assert [row.classification for row in group.rows] == [expected, expected]
        assert [row.classification for row in group.non_assessable_rows] == [None]
        bundle = bundled([piece(1, thickness), piece(2, thickness, x=5)], 2, [{"L": 10, "W": 5}])
        [group] = calc_groups(bundle, compute_measure(bundle, RATES), {})
        assert group.bundles[0].classification == expected


class TestLayout:
    def test_the_4_and_7_inch_tables_stand_side_by_side_and_the_sketch_gives_up_the_width(self):
        flags = [piece(1), piece(2, "7in", x=20)]
        groups = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        layout = report_layout(groups)
        assert [[group.thickness for group in column] for column in layout.columns] == [["4in"], ["7in"]]
        assert layout.calc_pane[2] == CALC_WIDTH_TWO and layout.sketch_width == 720 - CALC_WIDTH_TWO - 12
        assert layout.pane[2] == layout.sketch_width - 52

    def test_one_thickness_is_one_column_and_a_wider_sketch(self):
        flags = [piece(1), piece(2, x=20)]
        groups = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        layout = report_layout(groups)
        assert len(layout.columns) == 1 and layout.calc_pane[2] == CALC_WIDTH
        assert layout.sketch_width == 720 - CALC_WIDTH - 12

    def test_7_as_4_inch_shares_the_4_inch_column(self):
        flags = [piece(1), piece(2, "7in_as_4in", x=10), piece(3, "7in", x=20)]
        groups = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        assert [[group.thickness for group in column] for column in report_layout(groups).columns] == [
            ["4in", "7in_as_4in"], ["7in"]]

    def test_the_signature_takes_dots_box_right_of_the_inspected_by_block(self):
        """Pilot sweep #2: BLK_13140_LOT_49F's box, 99 x 23 pt, from 631 to 730 across x and 33.6 to 56.5 up the strip
        (36 to 756 on our sheet against DOT's 38.8 to 759.9: the same, 3 pt to the left)."""
        x, y, w, h = signature_box(LEFT + INSPECTED_X, CERT_Y)
        assert (w, h) == (SIGNATURE_MAX_WIDTH, 23.0) and SIGNATURE_MAX_WIDTH == 99.0
        assert (x, y) == (628.5, 33.0) and y + h <= CERT_Y + CERT_H
        assert x + w <= RIGHT - PRINT_CELL_WIDTH  # clear of the Print Sign Date cell

    @pytest.mark.parametrize("header,line", [
        ({"idr_number": "34C", "tb_date_constructed": date(2014, 12, 4), "report_date": date(2014, 12, 2)},
         "IR # 34C – 12/04/2014"),
        ({"idr_number": "001", "tb_date_constructed": None, "report_date": date(2026, 10, 3)}, "IR # 001 – 10/03/2026"),
        ({"idr_number": None, "tb_date_constructed": None, "report_date": None}, "IR #"),
    ])
    def test_the_ir_line_is_the_number_and_the_day_constructed_else_the_work_date(self, header, line):
        assert ir_line(header) == line

    # Pilot sweep #2 (#6): a match line's caption
    ROOM = (36.0, 98.0, 516.0, 386.0)
    CAPTION = 'MATCH LINE "A" — SEE SHEET 2 OF 2'

    @pytest.mark.parametrize("start,end", [((300, 150), (300, 330)), ((300, 330), (300, 150)),
                                           ((300, 150), (297, 330)), ((297, 330), (300, 150))])
    def test_a_vertical_lines_caption_runs_along_it_bottom_to_top(self, start, end):
        _, _, angle, _, _ = caption_placement(start, end, self.CAPTION, (200, 240), self.ROOM)
        assert 80 < angle < 100  # turned to run up the line, whichever way it was drawn or leans

    @pytest.mark.parametrize("start,end", [((100, 200), (400, 200)), ((400, 200), (100, 200)), ((100, 200), (400, 210))])
    def test_any_other_reads_left_to_right(self, start, end):
        _, _, angle, _, _ = caption_placement(start, end, self.CAPTION, (250, 300), self.ROOM)
        assert -10 < angle < 10

    def test_it_sits_on_the_side_away_from_the_drawing(self):
        # A vertical line right of the drawing: its caption to the right of the line
        _, _, _, _, box = caption_placement((450, 150), (450, 330), self.CAPTION, (250, 240), self.ROOM)
        assert box[0] > 450
        _, _, _, _, box = caption_placement((60, 150), (60, 330), self.CAPTION, (250, 240), self.ROOM)
        assert box[2] < 60

    def test_a_caption_that_would_run_off_the_sheet_slides_along_its_line(self):
        # A short vertical line at the top of the room: the caption, longer than it, would overrun the top
        x, y, _, size, box = caption_placement((450, 360), (450, 384), self.CAPTION, (250, 240), self.ROOM)
        assert size == 6.0 and self.ROOM[1] <= box[1] and box[3] <= self.ROOM[3]
        # and a horizontal one at the right edge stays inside it too
        _, _, _, _, box = caption_placement((480, 300), (514, 300), self.CAPTION, (250, 240), self.ROOM)
        assert self.ROOM[0] <= box[0] and box[2] <= self.ROOM[2]

    def test_a_room_shorter_than_the_caption_shrinks_it(self):
        room = (36.0, 98.0, 136.0, 386.0)  # 100 pt across
        _, _, _, size, box = caption_placement((40, 300), (130, 300), self.CAPTION, (86, 200), room)
        assert size < 6.0 and room[0] <= box[0] and box[2] <= room[2]

    def test_a_ped_ramp_has_no_tax_map_block(self):
        assert tax_map_block({"property_kind": "ped_ramp", "tb_tax_map_width_ft": None}) is None
        assert tax_map_block({"property_kind": "sidewalk"}) == ("Tax Map: — × —", None)

    @pytest.mark.parametrize("property_type, label", [
        ("1_3_family", "1-3 FAMILY"), ("4_plus_family", "4+ FAMILY"), ("expedited", "EXPEDITED"),
        (None, "CITY PROPERTY")])
    def test_the_header_prints_the_property_class(self, property_type, label):
        assert property_class(property_type) == label


def bundled(flags: list[dict], members: int, rectangles: list[dict], deductions=(), measurement: str = "b1") -> list[dict]:
    """
    Put flags in one bundle (Slice Y3b-2), as list_report_flags returns its rows.
    Takes the flags, how many flags the bundle measures in all, its rectangles and deductions, and its id's tail.
    Returns the flags, each carrying the bundle.
    """
    area = sum(Decimal(str(r["L"])) * Decimal(str(r["W"])) for r in rectangles)
    bundle = {"measurement_id": f"b1000000-0000-4000-8000-0000000000{measurement[-1]}0",
              "outer_shape": "component_rectangles", "outer_dimensions": {"rectangles": rectangles}, "outer_area": float(area), "members": members,
              "deductions": list(deductions)}
    return [{**flag, "bundle": bundle} for flag in flags]


def tree_pit(flag: dict, sf: float = 2.0) -> dict:
    """A tree pit's deduction on a flag, as _BUNDLE names it."""
    return {"type": "non_ass_area", "area_sf": sf, "source_flag_id": str(flag["id"]), "source_area_id": "x",
            "what": "tree_pit"}


class TestBundles:
    @pytest.mark.parametrize("labels, expected", [
        (["1", "2", "3", "4", "5", "7A", "10", "11", "12"], "1-5, 7A, 10-12"),
        (["5", "5A", "6"], "5, 5A, 6"),
        (["3", "1", "2", "15", "28", "20", "21", "22", "23", "24", "25", "26", "27"], "1-3, 15, 20-28"),
        (["2"], "2"), (["1", "2"], "1-2"),
    ])
    def test_flag_numbers_print_as_ranges(self, labels, expected):
        assert flag_ranges(labels) == expected

    def test_bundles_are_numbered_by_their_lowest_flag_in_the_report(self):
        first = bundled([piece(3, x=10), piece(4, x=15)], 2, [{"L": 10, "W": 5}], measurement="b1")
        second = bundled([piece(1, x=0), piece(2, x=5)], 2, [{"L": 10, "W": 5}], measurement="b2")
        labels = {f"flag:{f['id']}": str(n) for n, f in enumerate([second[0], second[1], first[0], first[1]], start=1)}
        assert bundle_numbers(first + second, labels) == {second[0]["bundle"]["measurement_id"]: 1,
                                                          first[0]["bundle"]["measurement_id"]: 2}

    def test_a_bundle_shows_its_derivation_and_the_panel_still_agrees_with_box_2(self):
        one, two = piece(1, x=0), piece(2, x=5)
        flags = bundled([{**one, "quantity": Decimal("24"), "areas": [area(1, x=1, y=1, L=2, W=1)]},
                         {**two, "quantity": Decimal("24")}], 2, [{"L": 10, "W": 5}], [tree_pit(one)])
        flags.append(piece(3, x=12))
        groups = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        four = groups[0]
        assert [row.label for row in four.rows] == ["3"]  # the bundled flags are its row, not their own
        [bundle] = four.bundles
        assert (bundle.number, bundle.flags, bundle.own_area) == (1, "1-2", Decimal("50"))
        assert bundle.lines == ["10.00 x 5.00 = 50.00 SF", "- Tree pit (Flag 1)  2.00 SF", "Net: 48.00 SF"]
        # Box 2: 75 in all, 73 assessed; the area on flag 1 isn't a piece (the bundle deducts it): the adjustment
        assert (four.total, four.assessable, four.non_assessable_rows, four.adjustment) == (
            Decimal("75"), Decimal("73"), [], Decimal("2"))
        lines = calc_lines(groups)
        assert ("note", "Measurement M1 (Flags 1-2)", True) in lines and ("note", "Net: 48.00 SF", False) in lines
        assert any(line[0] == "row" and line[1].label == "M1" and line[1].sub_total == Decimal("50") for line in lines)

    def test_a_report_with_some_of_a_bundles_flags_says_what_this_idr_takes(self):
        flags = bundled([{**piece(1, x=0), "quantity": Decimal("16.67")}, {**piece(3, x=10), "quantity": Decimal("16.66")}],
                        3, [{"L": 15, "W": 5}])
        labels = {f"flag:{flags[0]['id']}": "1", f"flag:{flags[1]['id']}": "3"}
        [group] = calc_groups(flags, compute_measure(flags, RATES), labels)
        assert group.bundles[0].lines[-1] == "This IDR: Flags 1, 3 = 33.33 SF"

    def test_component_rectangles_each_take_a_line_and_their_total(self):
        flags = bundled([piece(1, x=0), piece(2, x=5)], 2, [{"L": 10, "W": 8}, {"L": 6, "W": 4}])
        [group] = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        assert group.bundles[0].lines[:3] == ["Component A: 10.00 x 8.00 = 80.00 SF", "Component B: 6.00 x 4.00 = 24.00 SF",
                                              "Total: 104.00 SF"]

    def test_a_drawn_polygon_takes_one_line_with_its_area(self):
        """Phase 2b: its vertices and arcs counted, its area the bundle's; the rest of the derivation as ever."""
        flags = bundled([piece(1, x=0), piece(2, x=5)], 2, [])
        side = {"kind": "line"}
        for flag in flags:
            flag["bundle"].update(outer_shape="polygon_with_arcs", outer_area=1234.5, outer_dimensions={
                "vertices": [{"x": 0, "y": 0}] * 5, "segments": [side, {"kind": "arc", "bulge": 9}, side, side, side]})
        [group] = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        assert group.bundles[0].lines == ["Polygon (5 vertices, 1 arc): area = 1,234.50 SF", "Net: 1,234.50 SF"]

    def test_an_outline_of_an_unknown_shape_never_prints_without_its_derivation(self):
        with pytest.raises(ValueError, match="No derivation"):
            outline_lines({"outer_shape": "circle", "outer_dimensions": {}, "outer_area": 1})

    def test_a_deduction_from_a_flag_outside_the_report_names_no_flag(self):
        other = {"id": UUID("f0000000-0000-4000-8000-000000000099")}
        flags = bundled([piece(1, x=0)], 2, [{"L": 10, "W": 5}], [{**tree_pit(other, 3.5), "what": "utility_cover",
                                                                 "type": "subtract_feature"}])
        [group] = calc_groups(flags, compute_measure(flags, RATES), {f"flag:{flags[0]['id']}": "1"})
        assert "- Utility cover  3.50 SF" in group.bundles[0].lines

    def test_a_bundle_surveyed_non_assessable_is_one_piece(self):
        flags = bundled([piece(1, assessable=False, x=0), piece(2, assessable=False, x=5)], 2, [{"L": 10, "W": 5}])
        [group] = calc_groups(flags, compute_measure(flags, RATES), number_items(flags, sketch_items(flags, NO_DRAWINGS)))
        assert [(row.label, row.length, row.sub_total) for row in group.non_assessable_rows] == [
            ("M1", "Flags 1-2", Decimal("50"))]
        assert group.adjustment == Decimal("0")

    @pytest.mark.parametrize("non", [{1, 3}, {2}], ids=["the first among them", "not the first"])
    def test_a_bundle_of_both_lists_only_its_non_assessable_flags(self, non):
        # Three 5 x 5 flags measured as 15 x 5: each takes a third, and only the assessable ones are assessed
        flags = bundled([piece(n, assessable=n not in non, x=5 * n) for n in (1, 2, 3)], 3, [{"L": 15, "W": 5}])
        measure = compute_measure(flags, RATES)
        [group] = calc_groups(flags, measure, {f"flag:{flag['id']}": str(n) for n, flag in enumerate(flags, start=1)})
        [listed] = group.non_assessable_rows
        words = "Flags 1, 3" if len(non) == 2 else "Flag 2"
        assert (listed.label, listed.terms, listed.sub_total) == ("M1", words, Decimal(25 * len(non)))
        assert (group.total, group.non_assessable, group.assessable, group.adjustment) == (
            Decimal("75"), Decimal(25 * len(non)), Decimal(75 - 25 * len(non)), Decimal("0"))
        assert measure.estimated_sf == Decimal(75 - 25 * len(non))

    def test_solo_flags_print_no_bundle_lines(self):
        flags = [piece(1, x=0), piece(2, x=5)]
        lines = calc_lines(calc_groups(flags, compute_measure(flags, RATES),
                                       number_items(flags, sketch_items(flags, NO_DRAWINGS))))
        assert not any(line[0] == "note" for line in lines)
