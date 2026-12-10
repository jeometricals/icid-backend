from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from unittest.mock import patch
from uuid import UUID

import pytest

from api.queries.idr_features import (
    FEATURE_AMOUNT,
    IN_FLIGHT_FEATURE_IDS,
    PROPERTY_FEATURE_LINES,
    claim_features_cte,
    insert_feature_quantities_cte,
    list_idr_features,
    reclaim_feature_ids_sql,
    release_features_cte,
)
from api.queries.idr_flags import released_note
from api.queries.idr_report_site_pay_items import OVERRIDE_DROPPED_SQL, dropped_overrides_cte, insert_site_quantities_cte
from api.services.idr_features import export_feature_lines, manual_feature_conflicts
from tests.conftest import ADMIN_USER_ROW, signed_in

# ---------------------------------------------------------------------------
# /v1/idrs/{idr_id}/attributed-features (pilot sweep #3 D'): which detectable warning units (DWUs) an IDR covers, and
# the overrides that change them. Mock rows are dicts, as run_query returns them.
# ---------------------------------------------------------------------------

IDRS = "api.queries.idrs.run_query"
IDR_FEATURES = "api.queries.idr_features.run_query"

IDR_ID = UUID("9b2d4f6a-8c1e-4a3b-9d5f-7e1a2b3c4d5e")
OTHER_IDR_ID = UUID("9b2d4f6a-8c1e-4a3b-9d5f-7e1a2b3c4d5f")
FEATURE_ID = UUID("7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c40")
FEATURE_2 = UUID("7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c41")
PIR_ID = UUID("4a5b6c7d-8e9f-4a0b-8c1d-2e3f4a5b6c7d")
PAGE_ID = UUID("8b9c0d1e-2f3a-4b4c-8d5e-6f7a8b9c0d1e")
PROPERTY_ID = UUID("9c1d2e3f-4a5b-4c6d-8e7f-0a1b2c3d4e5f")
DWU_ITEM = UUID("44ab1d42-c963-4fae-b247-cc41f1f795bf")
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
URL = f"/v1/idrs/{IDR_ID}/attributed-features"

REPORTER = {**ADMIN_USER_ROW, "uuid": UUID("c0000000-0000-4000-8000-000000000003"), "email": "ian@icid.local",
            "first_name": "Ian", "role": None}
STRANGER = {**REPORTER, "uuid": UUID("c0000000-0000-4000-8000-000000000009"), "email": "sam@icid.local"}

DRAFT_IDR = {
    "idr_id": IDR_ID, "project_id": "HWS0023", "reporter_uuid": REPORTER["uuid"], "report_date": date(2026, 12, 9),
    "work_start_time": None, "work_end_time": None, "inspector_start_time": None, "inspector_end_time": None,
    "temp_low": None, "temp_high": None, "weather_am": None, "weather_pm": None, "total_pages": None,
    "has_dismissed_auto_general": False, "status": "draft", "submitted_at": None, "created_at": NOW,
    "updated_at": NOW, "inspector_signature_path": None, "inspector_signed_at": None, "idr_number": None,
    "stage1_reviewer_uuid": None, "stage1_accepted_at": None, "stage1_reviewed_at": None, "re_reviewer_uuid": None,
    "stage2_accepted_at": None, "re_signature_path": None, "re_signed_at": None, "return_reason": None,
    "returned_from": None, "deleted_at": None, "deleted_by": None, "task_order_id": None,
}
APPROVED_IDR = {**DRAFT_IDR, "status": "approved", "idr_number": "IDR-001"}


def dwu_row(feature_id: UUID = FEATURE_ID, **overrides: Any) -> dict[str, Any]:
    """
    Build a row as list_idr_features returns one: a sidewalk's 2' x 4' DWU, mapped to 4.13 DE in SF, attributed.
    Takes the feature's id and any column overrides.
    Returns the row.
    """
    return {
        "feature_id": feature_id, "pir_id": PIR_ID, "pir_page_id": PAGE_ID, "page_number": 2,
        "feature_type": "detectable_warning", "shape": "rectangle", "dimensions": {"L": 2.0, "W": 4.0},
        "computed_quantity": Decimal("8.00"), "reported_quantity": None, "label": None, "property_id": PROPERTY_ID,
        "property_kind": "sidewalk", "boro": "Brooklyn", "block": "645", "lot": "26", "address": "313 38 Street",
        "intersection_street_1": None, "intersection_street_2": None, "quadrant": None, "facing_street": None,
        "pay_item_id": DWU_ITEM, "pay_item_ref": "4.13 DE", "budget_code": "HW-200(P)",
        "pay_item_description": "Embedded Preformed Detectable Warning Units", "unit": "SF", "amount": Decimal("8.00"),
        "state": "attributed", "override": None, "on_imported_site": True, "claimed_by_idr_id": None,
        "claimed_by_idr_number": None, "constructed_on": None, "deleted_at": None, **overrides,
    }


def project_feature(**overrides: Any) -> dict[str, Any]:
    """
    Build a row as get_project_feature returns one: a live HWS0023 DWU nobody claimed.
    Takes any column overrides.
    Returns the row.
    """
    return {"feature_id": FEATURE_ID, "feature_type": "detectable_warning", "project_id": "HWS0023",
            "claimed_by_idr_id": None, "claimed_by_idr_number": None, "deleted": False, **overrides}


def feature_statements(listed: list[dict[str, Any]], found: dict[str, Any] = None, in_scope: bool = True):
    """
    Answer the IDR-DWU statements: the list, the feature an override names, its default scope, and the writes.
    Takes the rows the list returns, the feature get_project_feature finds (None: none) and whether it is in the IDR's default scope.
    Returns the side effect.
    """
    def answer(sql, params=None):
        if "AS in_scope" in sql:
            return [{"in_scope": in_scope}]
        if "AS deleted" in sql:
            return [found] if found else []
        if "INSERT INTO icid.idr_feature_attributions" in sql:
            return [{"idr_id": IDR_ID, "feature_id": FEATURE_ID, "action": params[2], "set_by": params[3], "set_at": NOW}]
        if "DELETE FROM icid.idr_feature_attributions" in sql:
            return [{"dropped": 1}]
        return listed
    return answer


def flat(sql: str) -> str:
    """
    Put a statement on one line.
    Takes the SQL.
    Returns it with every run of whitespace as one space.
    """
    return " ".join(sql.split())


class TestTheView:
    def test_a_draft_lists_its_dwus_and_rolls_the_attributed_ones_up(self, admin_client):
        rows = [dwu_row(), dwu_row(FEATURE_2, dimensions={"L": 2.5, "W": 4.0}, computed_quantity=Decimal("10.00"),
                                   amount=Decimal("10.00")),
                dwu_row(UUID(int=3), state="excluded", override="exclude")]
        with patch(IDRS, return_value=[DRAFT_IDR]), patch(IDR_FEATURES, side_effect=feature_statements(rows)) as run:
            response = admin_client.get(URL)
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["frozen"] is False and data["counts"] == {"attributed": 2, "excluded": 1, "claimed_elsewhere": 0,
                                                                "total": 3}
        assert data["pay_items"] == [{"pay_item_id": str(DWU_ITEM), "pay_item_ref": "4.13 DE",
                                      "budget_code": "HW-200(P)",
                                      "description": "Embedded Preformed Detectable Warning Units",
                                      "unit": "SF", "amount": 18.0, "feature_count": 2}]
        assert data["features"][0]["display_address"] == "313 38 Street"
        assert data["features"][0]["dimensions"] == {"L": 2.0, "W": 4.0}
        sql = run.call_args.args[0]
        assert "rs.property_id IS NOT NULL OR a.action = 'include'" in sql
        assert "ft.feature_type = 'detectable_warning'" in sql

    def test_a_dwu_without_a_pay_item_in_sf_is_unmapped(self, admin_client):
        rows = [dwu_row(pay_item_id=None, pay_item_ref=None, budget_code=None, unit=None, amount=None)]
        with patch(IDRS, return_value=[DRAFT_IDR]), patch(IDR_FEATURES, side_effect=feature_statements(rows)):
            data = admin_client.get(URL).json()["data"]
        assert data["unmapped"] == 1 and data["pay_items"] == []

    def test_an_overridden_dwu_adds_nothing_to_the_rollup(self, admin_client):
        with patch(IDRS, return_value=[DRAFT_IDR]), \
                patch(IDR_FEATURES, side_effect=feature_statements([dwu_row(overridden=True)])):
            data = admin_client.get(URL).json()["data"]
        assert data["pay_items"] == [] and data["counts"]["attributed"] == 1

    def test_an_approved_idr_lists_what_it_claimed_and_the_rows_it_wrote(self, admin_client):
        frozen = [{"pay_item_ref": "4.13 DE", "budget_code": "HW-200(P)", "description": "DWU", "unit": "SF",
                   "amount": Decimal("8.00")}]
        with patch(IDRS, return_value=[APPROVED_IDR]), \
                patch(IDR_FEATURES, side_effect=feature_statements([dwu_row(state="claimed")])) as run, \
                patch("api.services.idr_features.list_source_quantities", return_value=frozen) as quantities:
            data = admin_client.get(URL).json()["data"]
        assert data["frozen"] is True and data["pay_items"][0]["amount"] == 8.0
        assert "ft.claimed_by_idr_id = i.idr_id" in run.call_args.args[0]
        assert quantities.call_args.args == (IDR_ID, "from_features")

    def test_an_unknown_idr_is_404(self, admin_client):
        with patch(IDRS, return_value=[]):
            assert admin_client.get(URL).status_code == 404

    def test_a_demo_user_reaches_only_their_own_idrs(self, demo_client):
        with patch(IDRS, return_value=[DRAFT_IDR]):
            assert demo_client.get(URL).status_code == 404


class TestOverrides:
    def test_excluding_a_dwu_on_an_imported_site_writes_an_exclude(self):
        with signed_in(REPORTER) as reporter, patch(IDRS, return_value=[DRAFT_IDR]), \
                patch(IDR_FEATURES, side_effect=feature_statements([], project_feature())) as run:
            response = reporter.post(f"{URL}/{FEATURE_ID}/exclude")
        assert response.status_code == 200 and response.json()["message"] == "DWU excluded"
        write = next(call for call in run.call_args_list if "INSERT INTO" in call.args[0])
        assert write.args[1] == (IDR_ID, FEATURE_ID, "exclude", REPORTER["uuid"])

    def test_excluding_an_included_dwu_drops_the_override(self, admin_client):
        with patch(IDRS, return_value=[DRAFT_IDR]), \
                patch(IDR_FEATURES, side_effect=feature_statements([], project_feature(), in_scope=False)) as run:
            assert admin_client.post(f"{URL}/{FEATURE_ID}/exclude").status_code == 200
        assert any("DELETE FROM icid.idr_feature_attributions" in call.args[0] for call in run.call_args_list)

    def test_including_one_from_elsewhere_writes_an_include(self, admin_client):
        with patch(IDRS, return_value=[DRAFT_IDR]), \
                patch(IDR_FEATURES, side_effect=feature_statements([], project_feature(), in_scope=False)) as run:
            response = admin_client.post(f"{URL}/{FEATURE_ID}/include")
        assert response.status_code == 200 and response.json()["message"] == "DWU included"
        write = next(call for call in run.call_args_list if "INSERT INTO" in call.args[0])
        assert write.args[1][2] == "include"

    def test_including_a_deleted_dwu_is_400(self, admin_client):
        with patch(IDRS, return_value=[DRAFT_IDR]), \
                patch(IDR_FEATURES, side_effect=feature_statements([], project_feature(deleted=True))):
            response = admin_client.post(f"{URL}/{FEATURE_ID}/include")
        assert response.status_code == 400 and response.json() == {"detail": "DWU is deleted"}

    def test_a_dwu_another_idr_claimed_is_409(self, admin_client):
        found = project_feature(claimed_by_idr_id=OTHER_IDR_ID, claimed_by_idr_number="IDR-002")
        with patch(IDRS, return_value=[DRAFT_IDR]), patch(IDR_FEATURES, side_effect=feature_statements([], found)):
            response = admin_client.post(f"{URL}/{FEATURE_ID}/exclude")
        assert response.status_code == 409 and response.json() == {"detail": "DWU is claimed by IDR IDR-002"}

    @pytest.mark.parametrize("found", [project_feature(project_id="SE384"), project_feature(feature_type="manhole"),
                                       None])
    def test_another_projects_dwu_a_feature_that_isnt_one_or_none_is_404(self, admin_client, found):
        with patch(IDRS, return_value=[DRAFT_IDR]), patch(IDR_FEATURES, side_effect=feature_statements([], found)):
            response = admin_client.post(f"{URL}/{FEATURE_ID}/exclude")
        assert response.status_code == 404 and response.json() == {"detail": "DWU not found in this IDR's project"}

    def test_someone_elses_draft_is_403(self):
        with signed_in(STRANGER) as stranger, patch(IDRS, return_value=[DRAFT_IDR]), \
                patch(IDR_FEATURES, side_effect=feature_statements([], project_feature())):
            assert stranger.post(f"{URL}/{FEATURE_ID}/exclude").status_code == 403

    def test_an_approved_idr_is_409(self, admin_client):
        with patch(IDRS, return_value=[APPROVED_IDR]), patch(IDR_FEATURES, side_effect=feature_statements([])):
            assert admin_client.post(f"{URL}/{FEATURE_ID}/include").status_code == 409


class TestStatements:
    def test_a_dwu_is_measured_by_its_area_in_sf_only(self):
        assert "= 'SF' THEN COALESCE(ft.reported_quantity, ft.computed_quantity) END" in FEATURE_AMOUNT

    def test_approval_claims_unclaimed_dwus_only_on_the_report_date(self):
        cte = flat(claim_features_cte("moved"))
        assert "SET claimed_by_idr_id = i.idr_id, constructed_on = i.report_date" in cte
        assert ("ft.feature_id IN (SELECT unnest(%s::uuid[])) AND ft.claimed_by_idr_id IS NULL "
                "AND ft.feature_type = 'detectable_warning'") in cte

    def test_unlock_and_delete_release_every_claim(self):
        cte = flat(release_features_cte("moved"))
        assert "SET claimed_by_idr_id = NULL, constructed_on = NULL" in cte and "ft.claimed_by_idr_id = i.idr_id" in cte

    def test_the_quantity_rows_are_the_claimed_areas_per_pay_item(self):
        cte = flat(insert_feature_quantities_cte("moved"))
        assert "'PIR_FEATURES'" in cte and "'from_features'" in cte and "round(sum(" in cte and "'SF'" in cte
        assert "GROUP BY i.project_id, i.idr_id, i.report_date, i.reporter_uuid, ci.contract_item_id" in cte
        assert "osp.overrides_auto" in cte  # a site's override bills instead

    def test_an_undelete_claims_back_the_dwus_its_delete_recorded(self):
        assert "'released_feature_ids'" in reclaim_feature_ids_sql("target")
        note = released_note([], None, [FEATURE_ID])
        assert note == f'{{"released_flag_ids": [], "released_feature_ids": ["{FEATURE_ID}"]}}'
        assert released_note([], []) == '{"released_flag_ids": []}'

    def test_in_flight_and_a_propertys_lines_read_dwus_only(self):
        assert "ft.feature_type = 'detectable_warning'" in IN_FLIGHT_FEATURE_IDS
        assert "'features' AS source" in PROPERTY_FEATURE_LINES

    def test_a_sites_override_counts_its_dwus_as_its_own_drawings(self):
        for sql in (insert_site_quantities_cte("moved"), dropped_overrides_cte("moved", "%s::uuid"), OVERRIDE_DROPPED_SQL):
            assert "icid.features dft" in sql
        assert "SELECT feature_id FROM claimed_features" in insert_site_quantities_cte("moved")

    def test_the_list_is_one_statement(self):
        with patch(IDR_FEATURES, return_value=[]) as run:
            assert list_idr_features(IDR_ID, False) == []
        assert run.call_args.args[1] == (IDR_ID,)


class TestManualEntryAndExport:
    def test_a_report_cant_hold_a_pay_item_its_dwus_fill(self):
        with patch(IDR_FEATURES, side_effect=feature_statements([dwu_row()])):
            conflicts = manual_feature_conflicts(DRAFT_IDR, [{"itemNo": " 4.13 DE ", "budgetCode": "HW-200(P)"},
                                                             {"itemNo": "4.13 AAS", "budgetCode": "HW-200(S)"}])
        assert conflicts == ["Pay item 4.13 DE (HW-200(P)) comes from this IDR's detectable warning units; remove it "
                             "from the report, or exclude its DWUs from the IDR"]

    def test_an_excluded_dwu_doesnt_fence_its_pay_item(self):
        with patch(IDR_FEATURES, side_effect=feature_statements([dwu_row(state="excluded")])):
            assert manual_feature_conflicts(DRAFT_IDR, [{"itemNo": "4.13 DE", "budgetCode": "HW-200(P)"}]) == []

    def test_the_export_prints_a_line_per_pay_item(self):
        with patch(IDR_FEATURES, side_effect=feature_statements([dwu_row(), dwu_row(FEATURE_2)])):
            assert export_feature_lines(DRAFT_IDR) == [{
                "itemNo": "4.13 DE", "budgetCode": "HW-200(P)", "payQuantity": "16.00", "unit": "SF",
                "description": "Embedded Preformed Detectable Warning Units"}]

    def test_without_dwus_the_export_prints_no_line(self):
        with patch(IDR_FEATURES, side_effect=feature_statements([])):
            assert export_feature_lines(DRAFT_IDR) == []


@pytest.mark.parametrize("key", ["features_claimed", "features_dropped", "features_released"])
def test_idr_responses_say_how_many_dwus_moved(key):
    from api.schemas.idr import IdrResponse
    assert key in IdrResponse.model_fields
