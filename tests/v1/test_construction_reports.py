import io
import zipfile
from datetime import date, datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch
from uuid import UUID

import pypdfium2 as pdfium
import pytest
from PIL import Image

from api.queries.construction_report import list_page_drawings, list_report_scans
from api.services import construction_report, original_pir, signatures
from tests.conftest import ADMIN_USER_ROW, DEMO_USER_ROW, signed_in

# ---------------------------------------------------------------------------
# GET /v1/properties/{property_id}/construction-report and GET /v1/idrs/{idr_id}/construction-reports
# The report statements are answered by SQL shape (report_query); the PDFs are read back as text with pypdfium2.
# ---------------------------------------------------------------------------

REPORT = "api.queries.construction_report.run_query"
PROPS = "api.queries.properties.run_query"
PROJECTS = "api.queries.projects.run_query"
IDRS = "api.queries.idrs.run_query"

PROPERTY_ID = UUID("404e6cd0-75f8-4cbd-b5bf-efe8a023d3d7")
OTHER_PROPERTY_ID = UUID("967b3653-7cce-44d3-941a-e86c8aa76e54")
IDR_ID = UUID("1d000000-0000-4000-8000-000000000001")
PAGE_ID = UUID("50000000-0000-4000-8000-000000000001")
PIR_ID = UUID("40000000-0000-4000-8000-000000000001")
URL = f"/v1/properties/{PROPERTY_ID}/construction-report"
ZIP_URL = f"/v1/idrs/{IDR_ID}/construction-reports"
SIGNED = datetime(2026, 10, 15, 18, 0, tzinfo=timezone.utc)
INSPECTOR_ROW = {**ADMIN_USER_ROW, "uuid": UUID("b0000000-0000-4000-8000-000000000002"), "role": None}

PROPERTY_ROW = {"id": PROPERTY_ID, "project_id": "SE384", "kind": "sidewalk", "boro": "Queens", "block": "13140",
                "lot": "49", "address": "138-22 227 STREET", "deleted_at": None}
HEADER = {
    "property_id": PROPERTY_ID, "project_id": "SE384", "property_kind": "sidewalk", "boro": "Queens", "block": "13140",
    "lot": "49", "property_type": "1_3_family", "address": "138-22 227 STREET", "intersection_street_1": None, "intersection_street_2": None,
    "quadrant": None, "facing_street": None, "project_name": "Sidewalks Queens",
    "cost_per_sf_4in": Decimal("11.5400"), "cost_per_sf_7in": Decimal("12.6400"),
    "pir_id": UUID("6f000000-0000-4000-8000-000000000001"), "inspector_initials": "RC",
    "inspector_sign_date": date(2026, 10, 15), "digitized_at": SIGNED, "north_bearing": "N",
    "digitizer_first_name": "Genghis", "digitizer_last_name": "Khan",
    "idr_id": IDR_ID, "idr_number": "001", "report_date": date(2026, 10, 15),
    "inspector_signature_path": f"idrs/{IDR_ID}/inspector_abc.png", "re_signed_at": SIGNED,
    "reporter_first_name": "Reza", "reporter_last_name": "Mousavian", "re_first_name": "Ada", "re_last_name": "Admin",
    "tb_contract_no": "HWS2014Q", "tb_violation_no": "61188", "tb_cross_street_left": "139 AVENUE",
    "tb_cross_street_right": "138 AVENUE", "tb_frontage_street": "227 STREET", "tb_tax_map_width_ft": Decimal("40"),
    "tb_cc_curb_to_curb_ft": Decimal("34.25"), "tb_property_status": "all_defects_corrected",
    "tb_corner_property_status": None, "tb_violation_not_removed_due_to": ["tree", "something else"],
    "tb_date_notice_issued": date(2026, 9, 1), "tb_date_excavated": None, "tb_date_constructed": date(2026, 10, 3),
}


def flag_row(n: int, thickness: str, gross: str, quantity: str, assessable: bool = True, x: float = 0) -> dict:
    """
    Build a row as list_report_flags returns one: a 5 x 5 ft rectangle at 24 px/ft.
    Takes its drawing order, thickness, gross area, quantity, whether surveyed assessable and its x offset in feet.
    Returns the row.
    """
    return {"id": UUID(f"f0000000-0000-4000-8000-00000000000{n}"), "pir_id": PIR_ID, "pir_page_id": PAGE_ID, "page_number": 1,
            "scale_px_per_ft": Decimal("24"), "rotation_deg": 0, "display_order": n, "shape": "rectangle",
            "dimensions": {"L": 5, "W": 5}, "sketch_x": 200 + x * 24, "sketch_y": 200.0, "rotation": 0.0,
            "surveyed_thickness": thickness, "surveyed_is_assessable": assessable,
            "computed_quantity": Decimal(gross), "quantity": Decimal(quantity), "areas": []}


# 138-22 227 Street's claimed flags: a non-assessable 4", an assessable 4" and three 7"
FLAGS = [flag_row(1, "4in", "90.25", "90.25", assessable=False), flag_row(2, "4in", "160.69", "113.19", x=6),
         flag_row(3, "7in", "60", "40", x=12), flag_row(4, "7in", "60", "30", x=18), flag_row(5, "7in", "51.81", "24.14", x=24)]
DRAWINGS = {"features": [{"feature_type": "hydrant", "area_impact": "marker_only", "sketch_x": 300, "sketch_y": 250,
                          "rotation": 0, "shape": None, "dimensions": None, "label": None}],
            "segments": [{"segment_type": "curb_concrete", "points": [{"x": 100, "y": 300}, {"x": 900, "y": 300}]}]}
IDR_ROW = {"idr_id": IDR_ID, "idr_number": "001", "project_id": "SE384", "status": "approved", "deleted_at": None,
           "reporter_uuid": INSPECTOR_ROW["uuid"]}


def report_query(found=({"idr_id": IDR_ID},), header=HEADER, flags=FLAGS, drawings=DRAWINGS, properties=None, scans=()):
    """
    Answer the report statements by their shape.
    Takes what each returns: find_report_idr, get_report_header, list_report_flags, list_page_drawings (a feature or segment without a pir_page_id is on PAGE_ID), list_idr_report_properties and list_report_scans.
    Returns the side effect for the patched run_query.
    """
    def answer(sql: str, params=None):
        if "SELECT i.idr_id" in sql:
            return list(found)
        if "pr.project_name" in sql:
            return [header] if header else []
        if "AS areas" in sql:
            return flags
        if "AS features" in sql:
            # As jsonb_build_object returns them: the page id as text
            return [{kind: [{"pir_page_id": str(PAGE_ID), **row} for row in rows] for kind, rows in drawings.items()}]
        if "WHERE p.id IN" in sql:
            return properties or []
        if "pg.image_path" in sql:
            return list(scans)
        raise AssertionError(f"unexpected statement: {sql[:80]}")
    return answer


def png() -> bytes:
    """
    Make a small signature PNG.
    Takes nothing.
    Returns its bytes.
    """
    buffer = io.BytesIO()
    Image.new("RGBA", (120, 40), (0, 0, 120, 255)).save(buffer, "PNG")
    return buffer.getvalue()


def pdf_text(content: bytes) -> str:
    """
    Read a PDF's text back.
    Takes the PDF's bytes.
    Returns its first page's text, its lines joined by spaces.
    """
    page = pdfium.PdfDocument(content)[0]
    return " ".join(page.get_textpage().get_text_range().split())


def image_count(content: bytes) -> int:
    """
    Count the images on a PDF's first page.
    Takes the PDF's bytes.
    Returns how many there are.
    """
    page = pdfium.PdfDocument(content)[0]
    return sum(1 for obj in page.get_objects() if obj.type == pdfium.raw.FPDF_PAGEOBJ_IMAGE)


@pytest.fixture
def storage():
    """Answer the signature fetch with a PNG."""
    with patch.object(signatures, "download_file", return_value=png()) as fetch:
        yield fetch


# ---------------------------------------------------------------------------
# GET /v1/properties/{property_id}/construction-report
# ---------------------------------------------------------------------------

class TestPropertyReport:
    def test_it_is_a_pdf_named_for_the_property(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            response = admin_client.get(URL)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"] == 'attachment; filename="138-22_227_STREET_construction_report.pdf"'
        assert response.content.startswith(b"%PDF") and len(response.content) > 1000

    def test_it_prints_the_property_and_the_title_block(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            text = pdf_text(admin_client.get(URL).content)
        for expected in ("CONSTRUCTION REPORT", "1-3 FAMILY", "Sheet 1 of 1", "HWS2014Q", "61188", "Queens",
                         "138-22 227 STREET", "13140", "49", "2026-09-01", "2026-10-03", "RC 2026-10-15",
                         "Genghis Khan 2026-10-15", "Ada Admin 2026-10-15", "139 AVENUE", "227 STREET"):
            assert expected in text, expected

    def test_a_corner_quadrant_prints_its_working_across_its_row(self, admin_client, storage):
        quadrant = {**flag_row(1, "7in_as_4in", "129.87", "129.87"), "shape": "corner_quadrant",
                    "dimensions": {"H": 5.66, "C": 18.0, "R1": 12.58, "R2": 12.0, "A": 4.83, "B": 3.83}}
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=[quadrant])):
            response = admin_client.get(URL)
        assert response.status_code == 200
        text = pdf_text(response.content)
        assert "0.7154×5.66×18.00 + ½×12.58×12.00 - 4.83×3.83" in text
        assert "129.87" in text

    def test_it_prints_the_construction_measure(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            text = pdf_text(admin_client.get(URL).content)
        # 4": 250.94 gross, 137.75 not assessable (the non-assessable flag and 47.50 of the other), 113.19 at $11.54
        assert "250.94 137.75 113.19 $11.54 $1,306.21" in text
        # 7" assessed as 4": nothing; 7": 171.81 gross, 94.14 assessable at $12.64
        assert "— — — $11.54 —" in text
        assert "171.81 77.67 94.14 $12.64 $1,189.93" in text
        assert "Estimated Sq.Ft 207.33" in text and "$2,496.14" in text  # the assessable total

    def test_it_is_certified_by_the_idrs_inspector_on_the_day_it_was_approved(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            content = admin_client.get(URL).content
        text = pdf_text(content)
        # DOT's layout (pilot sweep #2): the name over the IR line (its en dash doesn't extract), no initials stamp
        assert "Inspected By: Reza Mousavian IR # 001" in text and "10/03/2026 Print Sign Date" in text
        assert "RM 2026-10-15" not in text
        storage.assert_called_once_with(f"idrs/{IDR_ID}/inspector_abc.png", "signatures")
        assert image_count(content) == 1

    def test_a_signature_that_cant_be_fetched_leaves_the_line_blank(self, admin_client):
        with patch.object(signatures, "download_file", side_effect=RuntimeError("gone")), \
                patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            response = admin_client.get(URL)
        assert response.status_code == 200 and image_count(response.content) == 0

    def test_the_status_box_and_the_known_reasons_are_ticked(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            text = pdf_text(admin_client.get(URL).content)
        assert "All Defects Corrected" in text and "Trees" in text
        assert "something else" not in text  # a reason outside the nine is dropped

    def test_a_property_without_a_title_block_prints_blanks(self, admin_client, storage):
        bare = {key: (None if key.startswith("tb_") else value) for key, value in HEADER.items()}
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(header=bare)):
            response = admin_client.get(URL)
        assert response.status_code == 200
        assert "HWS2014Q" not in pdf_text(response.content)

    def test_the_idr_id_picks_the_report(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()) as run:
            assert admin_client.get(URL, params={"idr_id": str(IDR_ID)}).status_code == 200
        find = next(call for call in run.call_args_list if "SELECT i.idr_id" in call.args[0])
        assert find.args[1] == (IDR_ID, IDR_ID, PROPERTY_ID)
        assert "i.status = 'approved' AND i.deleted_at IS NULL" in find.args[0]

    def test_by_default_it_is_the_most_recently_approved_idr(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()) as run:
            admin_client.get(URL)
        find = next(call for call in run.call_args_list if "SELECT i.idr_id" in call.args[0])
        assert find.args[1] == (None, None, PROPERTY_ID)
        assert "ORDER BY i.re_signed_at DESC" in find.args[0]

    def test_no_approved_idr_covering_its_flags_is_404(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(found=())):
            response = admin_client.get(URL)
        assert response.status_code == 404
        assert response.json() == {"detail": "No approved IDR covers this property's flags"}

    def test_an_unknown_property_is_404(self, admin_client):
        with patch(PROPS, return_value=[]), patch(REPORT) as run:
            assert admin_client.get(URL).status_code == 404
        run.assert_not_called()

    def test_flags_on_two_pages_print_two_sheets(self, admin_client, storage):
        page_2 = UUID("50000000-0000-4000-8000-000000000002")
        flags = [FLAGS[0], {**FLAGS[1], "pir_page_id": page_2, "page_number": 2}]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)):
            response = admin_client.get(URL)
        assert response.status_code == 200
        pages = pdfium.PdfDocument(response.content)
        assert len(pages) == 2
        sheet_1, sheet_2 = (" ".join(page.get_textpage().get_text_range().split()) for page in pages)
        assert "Sheet 1 of 2" in sheet_1 and "Sheet 2 of 2" in sheet_2
        # Box 2 is filled on sheet 1 only; the last sheet ends with the whole property's totals
        assert "Estimated Cost" in sheet_2 and "$" not in sheet_2.split("Estimated Cost")[1][:12]
        assert 'All Sheets 4" Sidewalk Sq.Ft Assessable' in sheet_2 and "All Sheets" not in sheet_1
        # Numbering runs across the sheets: flag 2 is on sheet 2
        assert "2 5.00 x" in sheet_2

    def test_a_page_without_a_scale_is_named(self, admin_client, storage):
        page_2 = UUID("50000000-0000-4000-8000-000000000002")
        flags = [FLAGS[0], {**FLAGS[1], "pir_page_id": page_2, "page_number": 2, "scale_px_per_ft": None}]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)):
            response = admin_client.get(URL)
        assert response.status_code == 422 and response.json()["detail"] == "Set the scale of PIR page 2 first"

    def test_a_match_line_prints_on_each_sheet_naming_its_partner(self, admin_client, storage):
        page_2 = UUID("50000000-0000-4000-8000-000000000002")
        flags = [FLAGS[0], {**FLAGS[1], "pir_page_id": page_2, "page_number": 2}]
        lines = [{"match_line_id": UUID(int=1), "pir_page_id": PAGE_ID, "page_number": 1, "label": "A",
                  "x1": 200.0, "y1": 100.0, "x2": 200.0, "y2": 300.0},
                 {"match_line_id": UUID(int=2), "pir_page_id": page_2, "page_number": 2, "label": "A",
                  "x1": 50.0, "y1": 100.0, "x2": 50.0, "y2": 300.0},
                 {"match_line_id": UUID(int=3), "pir_page_id": page_2, "page_number": 2, "label": "B",
                  "x1": 400.0, "y1": 100.0, "x2": 400.0, "y2": 300.0}]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)), \
                patch("api.queries.match_lines.run_query", return_value=lines):
            response = admin_client.get(URL)
        sheet_1, sheet_2 = (" ".join(page.get_textpage().get_text_range().split())
                            for page in pdfium.PdfDocument(response.content))
        assert 'MATCH LINE "A" — SEE SHEET 2 OF 2' in sheet_1
        assert 'MATCH LINE "A" — SEE SHEET 1 OF 2' in sheet_2 and 'MATCH LINE "B"' in sheet_2

    def test_a_partner_page_not_printed_is_named_by_its_pir_page(self, admin_client, storage):
        lines = [{"match_line_id": UUID(int=1), "pir_page_id": PAGE_ID, "page_number": 1, "label": "A",
                  "x1": 200.0, "y1": 100.0, "x2": 200.0, "y2": 300.0},
                 {"match_line_id": UUID(int=2), "pir_page_id": UUID(int=9), "page_number": 3, "label": "A",
                  "x1": 50.0, "y1": 100.0, "x2": 50.0, "y2": 300.0}]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()), \
                patch("api.queries.match_lines.run_query", return_value=lines):
            text = pdf_text(admin_client.get(URL).content)
        assert "Sheet 1 of 1" in text and 'MATCH LINE "A" — SEE PIR PAGE 3' in text

    def test_a_sketch_too_large_for_one_sheet_is_422(self, admin_client, storage):
        flags = [FLAGS[0], flag_row(2, "4in", "25", "25", x=400)]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)):
            response = admin_client.get(URL)
        assert response.status_code == 422 and "split it with a match line" in response.json()["detail"]

    @pytest.mark.parametrize("bearing, expected", [("N", 0), ("NE", 45)])
    def test_the_north_arrow_is_not_turned_by_the_pages_rotation(self, admin_client, storage, bearing, expected):
        rotated = [{**flag, "rotation_deg": 90} for flag in FLAGS]
        with patch(PROPS, return_value=[PROPERTY_ROW]), \
                patch(REPORT, side_effect=report_query(header={**HEADER, "north_bearing": bearing}, flags=rotated)), \
                patch("api.services.construction_report.draw_report", wraps=construction_report.draw_report) as draw:
            assert admin_client.get(URL).status_code == 200
        assert draw.call_args.args[4] == expected

    def test_the_calculations_panel_lists_each_piece_and_agrees_with_box_2(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            text = pdf_text(admin_client.get(URL).content)
        assert "Calculations" in text and 'Total 4" Sidewalk Sq.Ft Non-Assessable' in text
        # Flag 1 is the non-assessable 4" one (A1, whole); flag 2 the assessable 4"
        assert "1 5.00 x 5.00 90.25" in text and "A1 5.00 x 5.00 90.25" in text
        # Box 2's 4" figures as the subtraction: 250.94 - 137.75 = 113.19 (an adjustment covers the override)
        assert "250.94 - 137.75 113.19" in text and "Adjustment to box 2 +47.50" in text
        assert "171.81 - 77.67 94.14" in text

    def test_the_perimeter_prints_the_property_line_and_the_concrete_curb(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            text = pdf_text(admin_client.get(URL).content)
        # CC from the page's concrete curb segment: 800 px at 24 px/ft; the tax map is in the corner block (sweep #2)
        assert text.count("PL") >= 2 and "CC= 33.33'" in text and "TAX MAP" not in text
        assert "Tax Map: 40.00' × —" in text
        assert "139 AVENUE" in text and "138 AVENUE" in text and "227 STREET" in text

    def test_without_the_widths_only_the_property_line_prints(self, admin_client, storage):
        header = {**HEADER, "tb_tax_map_width_ft": None, "tb_cc_curb_to_curb_ft": None}
        no_curb = {"features": [], "segments": []}
        with patch(PROPS, return_value=[PROPERTY_ROW]),                 patch(REPORT, side_effect=report_query(header=header, drawings=no_curb)):
            text = pdf_text(admin_client.get(URL).content)
        assert "PL" in text and "Tax Map: — × —" in text and "CC=" not in text

    def test_each_material_is_filled_its_own_way(self, admin_client, storage):
        fills = {"4in": MagicMock(), "7in": MagicMock(), "non_assessable": MagicMock()}
        with patch.dict(construction_report._FILLS, fills), patch(PROPS, return_value=[PROPERTY_ROW]), \
                patch(REPORT, side_effect=report_query()):
            assert admin_client.get(URL).status_code == 200
        # One non-assessable 4", one assessable 4", three 7"
        assert (fills["non_assessable"].call_count, fills["4in"].call_count, fills["7in"].call_count) == (1, 1, 3)

    def test_large_pieces_are_labelled_by_material_and_reason(self, admin_client, storage):
        big = [{**flag_row(1, "4in", "500", "500"), "dimensions": {"L": 25, "W": 20}},
               {**flag_row(2, "7in", "500", "500", x=30), "dimensions": {"L": 25, "W": 20},
                "areas": [{"id": "a0000000-0000-4000-8000-000000000001", "display_order": 1, "reason": "grass",
                           "shape": "rectangle", "dimensions": {"L": 10, "W": 8}, "sketch_x": 200 + 30 * 24,
                           "sketch_y": 200.0, "rotation": 0, "computed_quantity": 80}]}]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=big)):
            text = pdf_text(admin_client.get(URL).content)
        assert '4" Conc.' in text and "Grass" in text and "A1" in text

    def test_a_table_too_long_for_one_column_runs_on_into_a_second(self, admin_client, storage):
        flags = [{**flag_row(1, "4in", "25", "25", x=(n % 8) * 0.2), "id": UUID(int=n + 1)} for n in range(45)]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)),                 patch("api.services.construction_report._calc_line", wraps=construction_report._calc_line) as line:
            response = admin_client.get(URL)
        assert response.status_code == 200
        # The rows' left edges: two columns
        assert len({round(call.args[2], 1) for call in line.call_args_list}) == 2

    def test_too_many_pieces_even_for_two_columns_is_422(self, admin_client, storage):
        flags = [{**flag_row(1, "4in", "25", "25", x=(n % 8) * 0.2), "id": UUID(int=n + 1)} for n in range(90)]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)):
            response = admin_client.get(URL)
        assert response.status_code == 422 and "calculations panel" in response.json()["detail"]

    def test_a_split_column_never_ends_on_a_title_or_its_heads(self):
        layout = construction_report.Layout(0, (0, 0, 0, 0), (0, 0, 300, 280), [[]], split=True)
        lines = [("title", "a"), ("heads",), ("row", 1), ("total", 1), ("title", "b"), ("heads",), ("row", 2)]
        with patch("api.services.construction_report.calc_lines", return_value=lines):
            first, second = construction_report.panel_columns(layout, [])
        assert first[-1][0] not in ("title", "heads") and first + second == lines

    def test_abutting_flags_are_one_slab_dimensioned_once(self, admin_client, storage):
        # Two 5 x 5 4" flags side by side (at 24 px/ft, 120 px apart): one 10.00' by 5.00' slab, labelled once
        side_by_side = [flag_row(1, "4in", "25", "25"), flag_row(2, "4in", "25", "25", x=5)]
        real, found = construction_report.slab_groups, []

        def recorded(items):
            found.extend(real(items))
            return found

        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=side_by_side)), \
                patch("api.services.construction_report.slab_groups", side_effect=recorded):
            text = pdf_text(admin_client.get(URL).content)
        assert [len(group) for group in found] == [2]
        assert "10.00'" in text and "5.00'" in text
        assert text.count('4" Conc.') == 1

    def test_a_driveway_area_is_striped_and_labelled_DW(self, admin_client, storage):
        big = [{**flag_row(1, "4in", "500", "420"), "dimensions": {"L": 25, "W": 20},
                "areas": [{"id": "a0000000-0000-4000-8000-000000000001", "display_order": 1, "reason": "driveway",
                           "shape": "rectangle", "dimensions": {"L": 10, "W": 8}, "sketch_x": 200.0,
                           "sketch_y": 200.0, "rotation": 0, "computed_quantity": 80}]}]
        fills = {"4in": MagicMock(), "7in": MagicMock(), "non_assessable": MagicMock(), "driveway": MagicMock()}
        with patch.dict(construction_report._FILLS, fills), patch(PROPS, return_value=[PROPERTY_ROW]), \
                patch(REPORT, side_effect=report_query(flags=big)):
            text = pdf_text(admin_client.get(URL).content)
        assert fills["driveway"].call_count == 1 and fills["non_assessable"].call_count == 0
        assert "10.00' DW" in text

    def test_cc_is_every_curb_segments_length_over_the_title_blocks_figure(self, admin_client, storage):
        # Two concrete curb segments of 10 and 15.5 ft at 24 px/ft and a 5 ft depressed one between them, which CC
        # counts too (DOT totals every kind of curb); the title block's 34.25 is only a fallback
        drawings = {"features": [], "segments": [
            {"segment_type": "curb_concrete", "points": [{"x": 100, "y": 330}, {"x": 100 + 10 * 24, "y": 330}]},
            {"segment_type": "curb_concrete_depressed", "points": [{"x": 340, "y": 330}, {"x": 460, "y": 330}]},
            {"segment_type": "curb_concrete", "points": [{"x": 460, "y": 330}, {"x": 460 + 15.5 * 24, "y": 330}]}]}
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(drawings=drawings)):
            text = pdf_text(admin_client.get(URL).content)
        assert "CC= 30.50'" in text and "CC= 34.25'" not in text

    def test_a_granite_curb_counts_in_cc(self, admin_client, storage):
        drawings = {"features": [], "segments": [
            {"segment_type": "curb_granite", "points": [{"x": 100, "y": 330}, {"x": 340, "y": 330}]}]}
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(drawings=drawings)):
            text = pdf_text(admin_client.get(URL).content)
        assert "CC= 10.00'" in text and "CC= 34.25'" not in text

    def test_without_a_curb_segment_cc_is_the_title_blocks_figure(self, admin_client, storage):
        drawings = {"features": [], "segments": [
            {"segment_type": "other", "points": [{"x": 100, "y": 330}, {"x": 340, "y": 330}]}]}
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(drawings=drawings)):
            text = pdf_text(admin_client.get(URL).content)
        assert "CC= 34.25'" in text

    def test_a_depressed_curb_is_ticked_and_measured(self, admin_client, storage):
        # 17.16 ft of depressed curb at 24 px/ft
        drawings = {"features": [], "segments": [
            {"segment_type": "curb_concrete_depressed", "points": [{"x": 100, "y": 330}, {"x": 100 + 17.16 * 24, "y": 330}]}]}
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(drawings=drawings)):
            text = pdf_text(admin_client.get(URL).content)
        assert "17.16'" in text

    def test_the_4_and_7_inch_tables_print_side_by_side(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            content = admin_client.get(URL).content
        page = pdfium.PdfDocument(content)[0]
        text = page.get_textpage()
        four = text.search('Total 4" Sidewalk Sq.Ft').get_next()
        seven = text.search('Total 7" Sidewalk Sq.Ft').get_next()
        assert four and seven
        # The two titles sit on one line, the 7" to the right
        (four_left, four_bottom, _, _), (seven_left, seven_bottom, _, _) = (text.get_charbox(four[0]),
                                                                            text.get_charbox(seven[0]))
        assert abs(four_bottom - seven_bottom) < 1 and seven_left > four_left + 100

    def test_the_signature_is_fitted_inside_its_cell(self, admin_client, storage):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
            content = admin_client.get(URL).content
        page = pdfium.PdfDocument(content)[0]
        image = next(obj for obj in page.get_objects() if obj.type == pdfium.raw.FPDF_PAGEOBJ_IMAGE)
        left, bottom, right, top = image.get_pos()
        # The cell: the strip's right 210 points, above its line; the 120 x 40 image keeps its proportions
        assert left >= 546 + 5 and right <= 756 - 5 and bottom >= 14 + 10 and top <= 14 + 48
        assert (right - left) / (top - bottom) == pytest.approx(3, abs=0.05)

    def test_a_page_without_a_scale_is_422(self, admin_client, storage):
        flags = [{**flag, "scale_px_per_ft": None} for flag in FLAGS]
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)):
            response = admin_client.get(URL)
        assert response.status_code == 422 and response.json()["detail"] == "Set the PIR page's scale first"

    def test_a_failed_read_is_500(self, admin_client, storage):
        def failing(sql, params=None):
            return None
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=failing):
            assert admin_client.get(URL).status_code == 500

    def test_a_user_on_the_project_reads_it(self, storage):
        with signed_in(INSPECTOR_ROW) as client, patch(PROPS, return_value=[PROPERTY_ROW]), \
                patch(PROJECTS, return_value=[{"?column?": 1}]), patch(REPORT, side_effect=report_query()):
            assert client.get(URL).status_code == 200

    def test_a_user_who_isnt_on_the_project_is_forbidden(self):
        with signed_in(INSPECTOR_ROW) as client, patch(PROPS, return_value=[PROPERTY_ROW]), \
                patch(PROJECTS, return_value=[]), patch(REPORT) as run:
            response = client.get(URL)
        assert response.status_code == 403
        run.assert_not_called()

    def test_a_demo_user_reads_their_own_projects(self, demo_client, storage):
        demo_property = {**PROPERTY_ROW, "project_id": "DEMO01"}
        with patch(PROPS, return_value=[demo_property]), patch(PROJECTS, return_value=[{"?column?": 1}]), \
                patch(REPORT, side_effect=report_query()):
            assert demo_client.get(URL).status_code == 200

    def test_a_demo_user_gets_404_for_another_projects(self, demo_client):
        with patch(PROPS, return_value=[PROPERTY_ROW]), patch(PROJECTS, return_value=[]), patch(REPORT) as run:
            assert demo_client.get(URL).status_code == 404
        run.assert_not_called()


# ---------------------------------------------------------------------------
# GET /v1/idrs/{idr_id}/construction-reports
# ---------------------------------------------------------------------------

TWO_PROPERTIES = [
    {"id": PROPERTY_ID, "kind": "sidewalk", "address": "138-22 227 STREET", "intersection_street_1": None,
     "intersection_street_2": None, "quadrant": None, "facing_street": None},
    {"id": OTHER_PROPERTY_ID, "kind": "sidewalk", "address": "350 Main St, Brooklyn", "intersection_street_1": None,
     "intersection_street_2": None, "quadrant": None, "facing_street": None},
]


class TestIdrReports:
    def test_a_zip_holds_one_pdf_per_property_the_idr_claimed(self, admin_client, storage):
        with patch(IDRS, return_value=[IDR_ROW]), patch(REPORT, side_effect=report_query(properties=TWO_PROPERTIES)):
            response = admin_client.get(ZIP_URL)
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/zip"
        assert response.headers["content-disposition"] == 'attachment; filename="IDR_001_construction_reports.zip"'
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = archive.namelist()
            assert len(names) == 2 and all(archive.read(name).startswith(b"%PDF") for name in names)
        # both reports are of this IDR
        assert names[0] == "138-22_227_STREET_construction_report.pdf"

    def test_two_properties_with_the_same_name_get_different_files(self, admin_client, storage):
        twins = [TWO_PROPERTIES[0], {**TWO_PROPERTIES[0], "id": OTHER_PROPERTY_ID}]
        with patch(IDRS, return_value=[IDR_ROW]), patch(REPORT, side_effect=report_query(properties=twins)):
            response = admin_client.get(ZIP_URL)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            assert archive.namelist() == ["138-22_227_STREET_construction_report.pdf",
                                          "138-22_227_STREET_construction_report_2.pdf"]

    def test_an_idr_that_isnt_approved_is_404(self, admin_client):
        with patch(IDRS, return_value=[{**IDR_ROW, "status": "stage2_review"}]), patch(REPORT) as run:
            response = admin_client.get(ZIP_URL)
        assert response.status_code == 404 and response.json() == {"detail": "IDR is not approved"}
        run.assert_not_called()

    def test_an_idr_that_claimed_no_flags_is_404(self, admin_client):
        with patch(IDRS, return_value=[IDR_ROW]), patch(REPORT, side_effect=report_query(properties=[])):
            response = admin_client.get(ZIP_URL)
        assert response.status_code == 404 and response.json() == {"detail": "This IDR claimed no flags"}

    def test_an_unknown_idr_is_404(self, admin_client):
        with patch(IDRS, return_value=[]):
            assert admin_client.get(ZIP_URL).status_code == 404

    def test_a_property_too_large_for_one_sheet_is_422_naming_it(self, admin_client, storage):
        flags = [FLAGS[0], flag_row(2, "4in", "25", "25", x=400)]
        with patch(IDRS, return_value=[IDR_ROW]), \
                patch(REPORT, side_effect=report_query(flags=flags, properties=TWO_PROPERTIES[:1])):
            response = admin_client.get(ZIP_URL)
        assert response.status_code == 422 and response.json()["detail"].startswith("138-22 227 STREET: ")

    def test_a_user_with_a_role_on_the_project_reads_it(self, storage):
        with signed_in(INSPECTOR_ROW) as client, patch(IDRS, return_value=[IDR_ROW]), \
                patch(PROJECTS, return_value=[{"role": "inspector"}]), \
                patch(REPORT, side_effect=report_query(properties=TWO_PROPERTIES[:1])):
            assert client.get(ZIP_URL).status_code == 200

    def test_a_user_without_a_role_on_the_project_is_forbidden(self):
        with signed_in(INSPECTOR_ROW) as client, patch(IDRS, return_value=[IDR_ROW]), \
                patch(PROJECTS, return_value=[]), patch(REPORT) as run:
            assert client.get(ZIP_URL).status_code == 403
        run.assert_not_called()

    def test_a_demo_user_gets_404_for_an_idr_they_didnt_report(self, demo_client):
        with patch(IDRS, return_value=[IDR_ROW]), patch(REPORT) as run:
            assert demo_client.get(ZIP_URL).status_code == 404
        run.assert_not_called()
        assert IDR_ROW["reporter_uuid"] != DEMO_USER_ROW["uuid"]


# Pilot sweep #2: the property's MapPLUTO frontage, depth and their source, as get_report_header reads them
MAPPLUTO = {"tax_map_frontage_ft": Decimal("16.67"), "tax_map_depth_ft": Decimal("100.17"),
            "tax_map_source": "mappluto_26v2"}


@pytest.mark.parametrize("header,label", [
    # page 1's width and the property's depth, both MapPLUTO's: one source
    ({"tb_tax_map_width_ft": Decimal("16.67"), "tb_tax_map_source": "mappluto_26v2", **MAPPLUTO},
     "Tax Map: 16.67' × 100.17' (MapPLUTO 26v2)"),
    # a width typed by hand beside MapPLUTO's depth: both sources
    ({"tb_tax_map_source": "manual", **MAPPLUTO}, "Tax Map: 40.00' × 100.17' (Manual / MapPLUTO 26v2)"),
    # no depth: an em-dash
    ({"tb_tax_map_source": "mappluto_26v2", **MAPPLUTO, "tax_map_depth_ft": None},
     "Tax Map: 40.00' × — (MapPLUTO 26v2)"),
    # a title block without a width or a source: the property's frontage
    ({"tb_tax_map_width_ft": None, **MAPPLUTO}, "Tax Map: 16.67' × 100.17' (MapPLUTO 26v2)"),
])
def test_the_corner_block_prints_both_dimensions_and_their_source(admin_client, storage, header, label):
    """Pilot sweep #2 (#5a): the tax map's width and depth at the sketch's top right, not between the PLs."""
    with patch(PROPS, return_value=[PROPERTY_ROW]), \
            patch(REPORT, side_effect=report_query(header={**HEADER, **header})):
        text = pdf_text(admin_client.get(URL).content)
    assert label in text and "TAX MAP" not in text


def test_a_tax_map_without_a_source_prints_no_note(admin_client, storage):
    """Slice Y1: a width with no source (none recorded) prints without a note."""
    with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
        text = pdf_text(admin_client.get(URL).content)
    assert "Tax Map: 40.00' × —" in text and "(MapPLUTO" not in text and "(Manual)" not in text


# Slice Y2: a page's sidewalk strip, its first edge (the property line) 720 px = 30.00 ft at 24 px/ft
STRIP = [{"x": 100, "y": 100}, {"x": 820, "y": 100}, {"x": 820, "y": 280}, {"x": 100, "y": 280}]


def test_a_pages_sidewalk_strip_prints_with_its_frontage_beside_the_tax_map(admin_client, storage):
    """Slice Y2: the strip is drawn and labelled, and its FRONTAGE prints as well as the tax map's corner block."""
    drawings = {**DRAWINGS, "strips": [{"points": STRIP}]}
    with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(drawings=drawings)):
        text = pdf_text(admin_client.get(URL).content)
    assert "Sidewalk strip" in text and "FRONTAGE 30.00' (Sidewalk strip)" in text and "Tax Map: 40.00'" in text


def test_existing_flags_and_a_corner_quadrant_draw_with_their_labels_and_key(admin_client, storage):
    """Pilot sweep #3: an existing flag is drawn grey and labelled, kept out of the calculations; a corner quadrant is
    labelled Corner Qd; the KEY adds both."""
    existing = {"shape": "rectangle", "dimensions": {"L": 10, "W": 5}, "sketch_x": 200 + 40 * 24, "sketch_y": 200.0,
                "rotation": 0.0}
    quadrant = {**flag_row(6, "4in", "129.87", "129.87", assessable=False, x=30), "shape": "corner_quadrant",
                "dimensions": {"H": 5.66, "C": 18, "R1": 12.58, "R2": 12, "A": 4.83, "B": 3.83},
                "surveyed_non_assessable_reason": "corner_quadrant"}
    drawings = {**DRAWINGS, "existing_flags": [existing]}
    with patch(PROPS, return_value=[PROPERTY_ROW]), \
            patch(REPORT, side_effect=report_query(flags=[*FLAGS, quadrant], drawings=drawings)):
        response = admin_client.get(URL)
    assert response.status_code == 200
    text = pdf_text(response.content)
    assert "Corner Quadrant (Non-Assessable)" in text and "Corner Qd" in text
    assert text.count("Existing") > text.count("Existing Ped Ramp")  # its label and its KEY entry


def test_a_sheet_without_them_keeps_its_key(admin_client, storage):
    """Pilot sweep #3: the KEY grows only on a sheet that has one, so other sheets print as before."""
    with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
        text = pdf_text(admin_client.get(URL).content)
    assert "Corner Quadrant (Non-Assessable)" not in text
    assert text.count("Existing") == text.count("Existing Ped Ramp")  # the form's own box


def test_the_drawings_read_takes_the_pages_existing_flags_and_trees():
    with patch(REPORT, return_value=[{"features": [], "segments": [], "strips": [], "existing_flags": []}]) as run:
        list_page_drawings([PAGE_ID])
    sql, params = run.call_args.args
    assert "AND f.is_existing" in sql and "AS existing_flags" in sql and len(params) == 5
    # Trees are counted live, page by page, never through a claim (a tree can't have one)
    assert "f.classification = 'tree'" in sql and "AS trees" in sql and "claimed_by_idr_id" not in sql


def test_without_a_strip_no_frontage_prints(admin_client, storage):
    """Slice Y2: a page without a strip prints as before."""
    with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query()):
        text = pdf_text(admin_client.get(URL).content)
    assert "FRONTAGE" not in text and "Sidewalk strip" not in text


def test_a_strip_reaching_far_past_the_flags_doesnt_shrink_the_sketch(admin_client, storage):
    """Slice Y2: the strip is drawn but never fitted, so a long one can't make the sheet refuse as too large."""
    far = [{"x": -20000, "y": 100}, {"x": 20000, "y": 100}, {"x": 20000, "y": 280}, {"x": -20000, "y": 280}]
    drawings = {**DRAWINGS, "strips": [{"points": far}]}
    with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(drawings=drawings)):
        response = admin_client.get(URL)
    assert response.status_code == 200


def test_a_flag_clipped_at_the_property_line_shows_in_the_calculations(admin_client, storage):
    """Slice Y2: the part its approval clipped is a non-assessable piece, and comes off box 2's assessable."""
    flags = [{**FLAGS[1], "clipped_sf": Decimal("13.19")}, *FLAGS[2:]]
    with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)):
        text = pdf_text(admin_client.get(URL).content)
    assert "clipped at PL 13.19" in text and "160.69 - 60.69 100.00" in text


def test_a_bundle_prints_its_derivation_on_the_panel(admin_client, storage):
    """Slice Y3b-2: two of a bundle's three flags in the report; its heading, its row of their own areas, its measured
    rectangle, its deduction with its flag, its net and what this IDR's flags take."""
    one, two = flag_row(1, "4in", "25", "24"), flag_row(2, "4in", "25", "24", x=5)
    bundle = {"measurement_id": "b1000000-0000-4000-8000-000000000001", "outer_shape": "component_rectangles", "outer_dimensions": {"rectangles": [{"L": 10, "W": 5}]},
              "outer_area": 50.0, "members": 3,
              "deductions": [{"type": "non_ass_area", "area_sf": 2.0, "source_flag_id": str(one["id"]),
                              "source_area_id": "x", "what": "tree_pit"}]}
    flags = [{**one, "bundle": bundle}, {**two, "bundle": bundle}, flag_row(3, "7in", "60", "40", x=12)]
    with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(flags=flags)):
        response = admin_client.get(URL)
    assert response.status_code == 200
    text = pdf_text(response.content)
    assert "Measurement M1 (Flags 1-2)" in text and "M1 Flags 1-2 50.00" in text
    assert "10.00 x 5.00 = 50.00 SF" in text and "- Tree pit (Flag 1) 2.00 SF" in text and "Net: 48.00 SF" in text
    assert "This IDR: Flags 1-2 = 48.00 SF" in text
    # Box 2's 4": 50 in all, 48 assessed; the 2 the bundle takes off is the adjustment
    assert "50.00 - 2.00 48.00" in text and "Adjustment to box 2 +2.00" in text


# ---------------------------------------------------------------------------
# Phase 2c: chips, the split fill, the strip's weights, the tree line
# ---------------------------------------------------------------------------

def _download(**answers) -> bytes:
    """
    Print the property's report.
    Takes what report_query should answer.
    Returns the PDF's bytes.
    """
    with patch(PROPS, return_value=[PROPERTY_ROW]), patch(REPORT, side_effect=report_query(**answers)), \
            signed_in(ADMIN_USER_ROW) as client:
        response = client.get(URL)
    assert response.status_code == 200, response.text
    return response.content


def _clipped(clipped: str, **fields) -> dict:
    """
    A flag its approval clipped: 5 x 5 ft at 24 px/ft about (200, 200), the strip of `EDGE` cutting off its top half.
    Takes the billed clip and any other fields.
    Returns the row.
    """
    return {**flag_row(2, "4in", "25", "25"), "clipped_sf": Decimal(clipped), **fields}


# A strip whose top edge runs through the middle of a flag at y = 200: half of the flag, 12.5 SF, is outside
EDGE = [{"x": 100, "y": 200}, {"x": 820, "y": 200}, {"x": 820, "y": 380}, {"x": 100, "y": 380}]


def test_each_flag_and_bundle_row_has_its_chip_and_the_panel_names_them(storage):
    quadrant = {**flag_row(6, "4in", "129.87", "129.87", assessable=False, x=30), "shape": "corner_quadrant",
                "dimensions": {"H": 5.66, "C": 18, "R1": 12.58, "R2": 12, "A": 4.83, "B": 3.83}}
    with patch.object(construction_report, "_chip", wraps=construction_report._chip) as chip:
        text = pdf_text(_download(flags=[*FLAGS, quadrant]))
    drawn = [call.args[1] for call in chip.call_args_list]
    # The legend's two, then a chip a flag: two 4", three 7"; none for A1, nor for the corner quadrant's two rows
    assert drawn[:2] == ["constructed_4", "constructed_7"]
    assert (drawn[2:].count("constructed_4"), drawn[2:].count("constructed_7")) == (2, 3)
    assert 'Constructed 4"' in text and 'Constructed 7"' in text


def test_a_chip_is_half_its_row_high_and_a_sheet_names_only_the_chips_it_has(storage):
    flags = [flag_row(1, "4in", "25", "25"), flag_row(2, "4in", "25", "25", x=6)]
    with patch.object(construction_report, "_chip", wraps=construction_report._chip) as chip, \
            patch.object(construction_report, "_calc_line", wraps=construction_report._calc_line) as line:
        text = pdf_text(_download(flags=flags))
    row_height = line.call_args_list[0].args[5]
    assert [call.args[4] for call in chip.call_args_list[1:]] == [row_height / 2] * 2
    assert 'Constructed 7"' not in text


def test_a_clipped_flag_is_grey_outside_the_strip_and_keeps_its_material_inside(storage):
    outside, inside = MagicMock(), MagicMock()
    with patch.object(construction_report, "_outside_hatch", outside), \
            patch.dict(construction_report._FILLS, {"4in": inside}):
        _download(flags=[_clipped("12.50")], drawings={**DRAWINGS, "strips": [{"points": EDGE}]})
    assert (outside.call_count, inside.call_count) == (1, 1)


@pytest.mark.parametrize("clipped, strips, logged", [
    ("0", [{"points": EDGE}], False),        # never clipped: approved before the strip was drawn
    ("0.40", [{"points": [{**p, "y": p["y"] - 58.08 if p["y"] == 200 else 380} for p in EDGE]}], False),  # too little
    ("12.50", [], True),                     # the strip was cleared since
    ("5.00", [{"points": EDGE}], True),      # redrawn since: it cuts off 12.50 now
], ids=["no clip", "under half a foot", "strip cleared", "strip redrawn"])
def test_any_other_flag_is_drawn_whole(storage, caplog, clipped, strips, logged):
    with patch.object(construction_report, "_outside_hatch") as outside:
        _download(flags=[_clipped(clipped)], drawings={**DRAWINGS, "strips": strips})
    outside.assert_not_called()
    assert ("re-clip the property" in caplog.text) is logged


def test_a_split_follows_an_overridden_quantity(storage):
    """The clip is of the flag's quantity, not its area: half of an override of 40 is 20."""
    with patch.object(construction_report, "_outside_hatch") as outside:
        _download(flags=[_clipped("20.00", quantity=Decimal("40"))], drawings={**DRAWINGS, "strips": [{"points": EDGE}]})
    outside.assert_called_once()


def test_the_strips_first_edge_is_heavier():
    canvas = MagicMock()
    fit = MagicMock(place=lambda point: point)
    strip = construction_report.SketchItem("strip", [(0, 0), (30, 0), (30, 10), (0, 10)], {})
    construction_report._strip(canvas, strip, fit)
    assert [call.args for call in canvas.setLineWidth.call_args_list] == [(1.5,), (2.0,)]
    canvas.line.assert_called_once_with(0, 0, 30, 0)


def _trees(flags: int, area: float) -> dict:
    """Drawings with that many trees on the page."""
    return {**DRAWINGS, "trees": [{"flags": flags, "area_sf": area}]}


@pytest.mark.parametrize("flags, area, line", [(2, 50, "Trees: 2 flags, 50.00 SF (not billed)"),
                                               (1, 25.5, "Trees: 1 flag, 25.50 SF (not billed)")])
def test_a_pages_trees_take_a_line_and_no_total_moves(storage, flags, area, line):
    with_trees, without = pdf_text(_download(drawings=_trees(flags, area))), pdf_text(_download())
    assert line in with_trees and "Trees:" not in without
    assert with_trees.replace(line, "").split() == without.split()


def test_a_panel_without_room_for_the_tree_line_goes_without(storage):
    """A 4" and a 7" table can't run on into another column: with the 4"'s full, its trees must not refuse the sheet."""
    capacity = int((construction_report.BAND[3] - 8 - construction_report.CALC_TITLE_HEIGHT) // construction_report.MIN_CALC_LINE)
    # Title, heads, total, title, total: five lines besides the flags
    def sevens(n: int) -> list[dict]:
        return [flag_row(1, "4in", "25", "25")] + [
            {**flag_row(2, "7in", "25", "25", x=6), "id": UUID(int=k + 1)} for k in range(n)]
    assert "Trees:" in pdf_text(_download(flags=sevens(capacity - 6), drawings=_trees(2, 50)))
    assert "Trees:" not in pdf_text(_download(flags=sevens(capacity - 5), drawings=_trees(2, 50)))


# ---------------------------------------------------------------------------
# Phase 2c: the original PIR scans in the ZIP
# ---------------------------------------------------------------------------

FIRST_REPORT = "138-22_227_STREET_construction_report.pdf"
FIRST_SCAN = "ORIGINAL_PIR_138-22_227_STREET.pdf"


def _zip(scans: list[dict], download, properties=None) -> zipfile.ZipFile:
    """
    Download the IDR's ZIP.
    Takes the scanned pages, what fetching one returns (or raises), and the properties (TWO_PROPERTIES by default).
    Returns the archive.
    """
    with patch(IDRS, return_value=[IDR_ROW]), patch.object(original_pir, "download_file", side_effect=download), \
            patch(REPORT, side_effect=report_query(properties=properties or TWO_PROPERTIES, scans=scans)), \
            patch.object(signatures, "download_file", return_value=png()), signed_in(ADMIN_USER_ROW) as client:
        response = client.get(ZIP_URL)
    assert response.status_code == 200, response.text
    return zipfile.ZipFile(io.BytesIO(response.content))


def _scan(property_id: UUID, page: int) -> dict:
    """A scanned page as list_report_scans returns it."""
    return {"property_id": property_id, "page_number": page, "image_path": f"pirs/{property_id}/page-{page}.png"}


def _page(path: str, bucket: str) -> bytes:
    """A scan's PNG: page 1 lies on its side, page 2 stands."""
    buffer = io.BytesIO()
    Image.new("RGBA", (330, 255) if path.endswith("page-1.png") else (255, 330), (200, 0, 0, 255)).save(buffer, "PNG")
    return buffer.getvalue()


def test_each_report_is_followed_by_its_original_pir_every_page_in_order():
    archive = _zip([_scan(PROPERTY_ID, 1), _scan(PROPERTY_ID, 2)], _page)
    names = archive.namelist()
    # The second property has no scan: nothing is added for it, and no text file
    assert names[:2] == [FIRST_REPORT, FIRST_SCAN] and len(names) == 3
    pdf = pdfium.PdfDocument(archive.read(FIRST_SCAN))
    assert [tuple(round(side) for side in page.get_size()) for page in pdf] == [(792, 612), (612, 792)]


@pytest.fixture
def retry_wait():
    """No waiting before a scan's second fetch. Yields the mock standing for the wait."""
    with patch.object(original_pir.time, "sleep") as sleep:
        yield sleep


def test_a_scan_fetched_at_the_first_try_isnt_fetched_again(retry_wait, caplog):
    fetch = MagicMock(side_effect=_page)
    assert FIRST_SCAN in _zip([_scan(PROPERTY_ID, 1), _scan(PROPERTY_ID, 2)], fetch).namelist()
    assert fetch.call_count == 2 and "fetch" not in caplog.text
    retry_wait.assert_not_called()


def test_a_scan_whose_first_fetch_fails_is_fetched_again_and_goes_in(retry_wait, caplog):
    dropped = set()

    def flaky(path: str, bucket: str) -> bytes:
        """Every page's first fetch is dropped, as when they share a connection."""
        if path not in dropped:
            dropped.add(path)
            raise RuntimeError("Server disconnected")
        return _page(path, bucket)
    fetch = MagicMock(side_effect=flaky)
    archive = _zip([_scan(PROPERTY_ID, 1), _scan(PROPERTY_ID, 2)], fetch)
    assert archive.namelist()[:2] == [FIRST_REPORT, FIRST_SCAN] and original_pir.MISSING_FILENAME not in archive.namelist()
    assert len(pdfium.PdfDocument(archive.read(FIRST_SCAN))) == 2 and fetch.call_count == 4
    assert [call.args for call in retry_wait.call_args_list] == [(0.5,)] * 2
    logged = [(r.levelname, r.getMessage()) for r in caplog.records if r.name == original_pir.__name__]
    assert {level for level, _ in logged} == {"WARNING"}
    assert sum("first fetch failed, trying once more: Server disconnected" in text for _, text in logged) == 2
    assert sum("second fetch succeeded" in text for _, text in logged) == 2


def test_a_scan_with_a_page_that_cant_be_fetched_is_left_out_and_named(retry_wait, caplog):
    def broken(path: str, bucket: str) -> bytes:
        """Page 2 is gone."""
        if path.endswith("page-2.png"):
            raise RuntimeError("not found")
        return _page(path, bucket)
    fetch = MagicMock(side_effect=broken)
    archive = _zip([_scan(PROPERTY_ID, 1), _scan(PROPERTY_ID, 2), _scan(OTHER_PROPERTY_ID, 1)], fetch)
    # Tried twice, no more; the pages that came weren't
    assert fetch.call_count == 4 and "second fetch failed too: not found" in caplog.text
    names = archive.namelist()
    assert FIRST_REPORT in names and FIRST_SCAN not in names and len(names) == 4
    assert names[-1] == original_pir.MISSING_FILENAME
    text = archive.read(names[-1]).decode()
    assert f"{FIRST_SCAN}: {original_pir.UNAVAILABLE}" in text and text.count("ORIGINAL_PIR_") == 1


def test_a_scan_that_doesnt_fit_is_named_and_a_smaller_one_after_it_still_goes_in():
    reports = [("a", "A_construction_report.pdf", b"r" * 100), ("b", "B_construction_report_2.pdf", b"r" * 100)]
    with patch.object(original_pir, "MAX_ZIP_BYTES", 1000):
        files = original_pir.with_scans(reports, {"a": b"s" * 801, "b": b"s" * 800})
    assert [name for name, _ in files] == ["A_construction_report.pdf", "B_construction_report_2.pdf",
                                           "ORIGINAL_PIR_B_2.pdf", "SCANS_NOT_INCLUDED.txt"]
    assert f"ORIGINAL_PIR_A.pdf: {original_pir.TOO_LARGE}" in files[-1][1].decode()


def test_the_scans_read_takes_the_live_pages_of_live_pirs_in_order():
    with patch(REPORT, return_value=[]) as run:
        list_report_scans([PROPERTY_ID])
    sql, params = run.call_args.args
    assert "pg.deleted_at IS NULL" in sql and "pir.deleted_at IS NULL" in sql
    assert "ORDER BY pir.property_id, pg.page_number" in sql and params == ([PROPERTY_ID],)


def test_a_failed_scans_read_still_gives_the_reports(admin_client, storage):
    answer = report_query(properties=TWO_PROPERTIES)
    failing = lambda sql, params=None: None if "pg.image_path" in sql else answer(sql, params)  # noqa: E731
    with patch(IDRS, return_value=[IDR_ROW]), patch(REPORT, side_effect=failing):
        response = admin_client.get(ZIP_URL)
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert response.status_code == 200 and len(names) == 3 and names[-1] == original_pir.MISSING_FILENAME
