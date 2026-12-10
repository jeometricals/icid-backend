"""
Detectable warning units (pilot sweep #3 D') across the readers that bill them to the contractor (import keys, Pay Items
Reported, pay-item sources, the SMART sheets' pay items, the Construction Report's label) and the one that never does
(the Assessment Summary).
"""

import inspect
from datetime import date
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

from api.queries import assessment_summary as assessment_queries
from api.queries.idr_report_sites import site_pay_item_keys
from api.queries.property_pay_items import property_pay_item_lines
from api.services.construction_report import dwu_label
from api.services.disciplines import disciplines_for_report_type, report_types_for_discipline
from api.services.export_smart_sheets import _dwu_size, site_pay_item_rows
from api.services.pay_item_sources import pay_item_sources, site_auto_amount

IDR_ID = UUID("9b2d4f6a-8c1e-4a3b-9d5f-7e1a2b3c4d5e")
PROPERTY_ID = UUID("9c1d2e3f-4a5b-4c6d-8e7f-0a1b2c3d4e5f")
DWU_ITEM = UUID("44ab1d42-c963-4fae-b247-cc41f1f795bf")
FLAG_ITEM = UUID("6d7e8f90-a1b2-4c3d-8e4f-5a6b7c8d9e30")
DRAFT_IDR = {"idr_id": IDR_ID, "project_id": "HWS0023", "status": "draft", "report_date": date(2026, 12, 9)}


def flat(sql: str) -> str:
    """
    Put a statement on one line.
    Takes the SQL.
    Returns it with every run of whitespace as one space.
    """
    return " ".join(sql.split())


def dwu(amount: str = "8.00", **overrides) -> dict:
    """
    A DWU row as list_idr_features returns one, as far as these readers read it.
    Takes its amount and any overrides.
    Returns the row.
    """
    return {"feature_id": UUID(int=1), "property_id": PROPERTY_ID, "pay_item_id": DWU_ITEM, "pay_item_ref": "4.13 DE",
            "budget_code": "HW-200(P)", "pay_item_description": "Embedded Preformed Detectable Warning Units",
            "unit": "SF", "amount": Decimal(amount), "state": "attributed", "overridden": False, **overrides}


def flag(amount: str = "20.00", **overrides) -> dict:
    """
    A flag row as list_idr_flags returns one, as far as these readers read it.
    Takes its amount and any overrides.
    Returns the row.
    """
    return {"id": UUID(int=2), "property_id": PROPERTY_ID, "pay_item_id": FLAG_ITEM, "pay_item_ref": "4.13 AAS",
            "budget_code": "HW-200(S)", "pay_item_description": "Sidewalk", "unit": "SF", "amount": Decimal(amount),
            "state": "attributed", "overridden": False, **overrides}


class TestImportAndPayItemsReported:
    def test_a_sites_unclaimed_dwus_fence_their_pay_item_on_import(self):
        with patch("api.queries.idr_report_sites.run_query", return_value=[]) as run:
            site_pay_item_keys(PROPERTY_ID)
        sql, params = run.call_args.args
        assert "JOIN icid.features ft ON ft.pir_page_id = pg.pir_page_id AND ft.feature_type = 'detectable_warning'" \
            in flat(sql)
        assert "ft.claimed_by_idr_id IS NULL" in sql and params == (PROPERTY_ID,) * 3

    def test_pay_items_reported_lists_dwus_beside_flags_and_segments(self):
        with patch("api.queries.property_pay_items.run_query", return_value=[]) as run:
            property_pay_item_lines(PROPERTY_ID)
        sql, params = run.call_args.args
        assert "'features' AS source" in sql and "'segments' AS source" in sql and params == (PROPERTY_ID,) * 4


class TestPayItemSources:
    def test_dwus_are_their_own_source_and_add_to_the_total(self):
        with patch("api.services.pay_item_sources.flag_rollup", return_value=[
                    {"pay_item_ref": "4.13 AAS", "budget_code": "HW-200(S)", "description": "Sidewalk", "unit": "SF",
                     "amount": Decimal("20.00")}]), \
                patch("api.services.pay_item_sources.segment_rollup", return_value=[]), \
                patch("api.services.pay_item_sources.feature_rollup", return_value=[
                    {"pay_item_ref": "4.13 DE", "budget_code": "HW-200(P)", "description": "DWU", "unit": "SF",
                     "amount": Decimal("8.00")}]):
            data = pay_item_sources(DRAFT_IDR, [], [])
        dwu_line = next(item for item in data["pay_items"] if item["pay_item_ref"] == "4.13 DE")
        assert (dwu_line["features"], dwu_line["flags"], dwu_line["total"]) == (8.0, 0.0, 8.0)
        flag_line = next(item for item in data["pay_items"] if item["pay_item_ref"] == "4.13 AAS")
        assert flag_line["features"] == 0.0

    def test_a_sites_automatic_amount_counts_its_dwus(self):
        with patch("api.services.pay_item_sources.list_idr_flags", return_value=[]), \
                patch("api.services.pay_item_sources.list_idr_segments", return_value=[]), \
                patch("api.services.pay_item_sources.list_idr_features",
                      return_value=[dwu(), dwu("10.00"), dwu(state="excluded")]):
            assert site_auto_amount(DRAFT_IDR, PROPERTY_ID, DWU_ITEM) == (Decimal("18.00"), "SF")


class TestSmartSheets:
    def test_a_sites_dwus_make_a_pay_item_row_of_their_own(self):
        rows = site_pay_item_rows([flag()], [], [], [dwu(), dwu("10.00")])
        assert [(row["item_no"], row["quantity"], row["source"]) for row in rows] == [
            ("4.13 AAS", "20.00 SF", "auto (1 flag)"), ("4.13 DE", "18.00 SF", "auto (2 DWUs)")]

    def test_without_dwus_the_rows_are_as_they_were(self):
        assert site_pay_item_rows([flag()], [], []) == site_pay_item_rows([flag()], [], [], [])

    def test_a_dwu_prints_its_size(self):
        assert _dwu_size({"shape": "rectangle", "dimensions": {"L": 2, "W": 4}}) == "2.00 × 4.00 ft"
        assert _dwu_size({"shape": "polygon", "dimensions": {"vertices": []}}) == "Polygon"


class TestConstructionReport:
    def test_a_template_dwu_is_labelled_with_its_size(self):
        assert dwu_label({"feature_type": "detectable_warning", "shape": "rectangle",
                          "dimensions": {"L": 2.0, "W": 4.0}}) == "DWU 2'×4'"
        assert dwu_label({"feature_type": "detectable_warning", "shape": "rectangle",
                          "dimensions": {"L": 2.5, "W": 4.25}}) == "DWU 2.5'×4.25'"

    def test_any_other_feature_keeps_its_glyph(self):
        assert dwu_label({"feature_type": "detectable_warning", "shape": "polygon", "dimensions": {}}) is None
        assert dwu_label({"feature_type": "hydrant", "shape": None, "dimensions": None}) is None


class TestHomeownerSide:
    def test_the_assessment_summary_never_reads_a_feature(self):
        assert "icid.features" not in inspect.getsource(assessment_queries)

    def test_dwu_quantity_rows_count_as_sidewalk(self):
        assert disciplines_for_report_type("PIR_FEATURES") == ("Sidewalk",)
        assert "PIR_FEATURES" in report_types_for_discipline("Sidewalk", quantities=True)
        assert "PIR_FEATURES" not in report_types_for_discipline("Sidewalk")
