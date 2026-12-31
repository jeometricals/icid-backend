from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

import pytest

from api.queries.flags import create_flags, update_flags
from tests.conftest import signed_in
from tests.v1.test_flags import (
    ADMIN_ID, BODY, CONTRACT, DELETED, FLAG_ID, FLAG_ROW, FLAGS, FLAGS_URL, MEASUREMENTS, MEMBER_ROW, ON_PROJECT, PAGE_ID,
    PAGE_ROW, PAGES, PAY_ITEM_ID, PAY_ITEM_ROW, PIR_FLAGS_URL, PIR_ID, PIR_ROW, PIRS, PROJECTS, PROPERTY_ROW, PROPS,
)

# ---------------------------------------------------------------------------
# PATCH /v1/pirs/{pir_id}/flags/bulk and POST /v1/pir-pages/{pir_page_id}/flags/bulk (Slice Bulk Measurement B): several
# flags in one statement, all or none. Mock rows are dicts, as run_query returns them.
# ---------------------------------------------------------------------------

EDIT_URL = f"{PIR_FLAGS_URL}/bulk"
CREATE_URL = f"{FLAGS_URL}/bulk"
SECOND_ID = UUID("7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c0e")
SECOND_ROW = {**FLAG_ROW, "id": SECOND_ID, "display_order": 2, "pay_item_id": None}
TEMPLATE = {"shape": "rectangle", "dimensions": {"L": 5, "W": 5}, "surveyed_mark": "number_only",
            "surveyed_is_assessable": True, "surveyed_non_assessable_reason": None, "defect_codes": []}


def body(*ids: UUID, **changes) -> dict:
    """
    A bulk edit's body.
    Takes the flags' ids and the patch (the template by default).
    Returns the JSON body.
    """
    return {"flag_ids": [str(flag_id) for flag_id in ids], "patch": changes or TEMPLATE}


class TestBulkEdit:
    def test_every_flag_takes_the_patch_in_one_statement(self, admin_client):
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS, side_effect=[[FLAG_ROW, SECOND_ROW]] * 2) as run:
            response = admin_client.patch(EDIT_URL, json=body(FLAG_ID, SECOND_ID, FLAG_ID))
        assert response.status_code == 200 and response.json()["message"] == "2 flags updated"
        assert [flag["display_order"] for flag in response.json()["data"]] == [1, 2]
        assert run.call_count == 2
        assert run.call_args_list[0].args[1] == (PIR_ID, [FLAG_ID, SECOND_ID])
        sql, params = run.call_args.args
        rows = params[0].obj
        assert [row["id"] for row in rows] == [str(FLAG_ID), str(SECOND_ID)]
        for row, was in zip(rows, (FLAG_ROW, SECOND_ROW)):
            assert row["dimensions"] == {"L": 5.0, "W": 5.0} and row["computed_quantity"] == "25.00"
            assert row["display_order"] == was["display_order"] and row["read_at"] == str(was["updated_at"])
            assert row["target_id"] is None
        assert params[1:] == (ADMIN_ID, None, ADMIN_ID)
        flat = " ".join(sql.split())
        assert "flag.updated_at = x.read_at AND flag.deleted_at IS NULL" in flat
        assert "WHERE (SELECT count(*) FROM unchanged) = (SELECT count(*) FROM x)" in flat

    def test_a_refusal_names_the_flag_and_writes_nothing(self, admin_client):
        claimed = {**SECOND_ROW, "claimed_by_idr_id": PIR_ID, "claimed_by_idr_number": "003"}
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS, return_value=[{**FLAG_ROW, "claimed_by_idr_id": None}, claimed]) as run, \
                patch(CONTRACT, return_value=[]):
            response = admin_client.patch(EDIT_URL, json=body(FLAG_ID, SECOND_ID, classification="constructed_7"))
        assert response.status_code == 409
        assert response.json()["detail"] == "Flag #2: This flag is claimed; unlock its IDR first: IDR 003"
        assert run.call_count == 1

    def test_a_broken_rule_is_422_naming_the_flag(self, admin_client):
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS, return_value=[FLAG_ROW]) as run:
            response = admin_client.patch(EDIT_URL, json=body(FLAG_ID, surveyed_is_assessable=False))
        assert (response.status_code, response.json()["detail"]) == (
            422, "Flag #1: a flag that isn't assessable needs a surveyed_non_assessable_reason")
        assert run.call_count == 1

    def test_an_added_flag_keeps_no_mark_whatever_the_template_marks(self, admin_client):
        added = {**SECOND_ROW, "added_in_field": True, "surveyed_mark": "none", "added_by_role": "inspector"}
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS, side_effect=[[FLAG_ROW, added]] * 2) as run:
            assert admin_client.patch(EDIT_URL, json=body(FLAG_ID, SECOND_ID)).status_code == 200
        assert [row["surveyed_mark"] for row in run.call_args.args[1][0].obj] == ["number_only", "none"]
        assert run.call_args.args[1][0].obj[1]["added_by_role"] == "inspector"

    @pytest.mark.parametrize("found, status, detail", [
        ([FLAG_ROW], 404, "Flag not found on this PIR"),
        ([FLAG_ROW, {**SECOND_ROW, "deleted_at": DELETED}], 400, "Flag #2: Flag is deleted"),
        ([FLAG_ROW, {**SECOND_ROW, "page_deleted_at": DELETED}], 400, "Flag #2: Page is deleted"),
        (None, 500, "Failed to fetch flags"),
    ])
    def test_flags_that_cant_be_changed(self, admin_client, found, status, detail):
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS, return_value=found) as run:
            response = admin_client.patch(EDIT_URL, json=body(FLAG_ID, SECOND_ID))
        assert (response.status_code, response.json()["detail"]) == (status, detail)
        assert run.call_count == 1

    def test_one_changed_meanwhile_is_409(self, admin_client):
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS, side_effect=[[FLAG_ROW], []]):
            response = admin_client.patch(EDIT_URL, json=body(FLAG_ID))
        assert response.status_code == 409 and "nothing was updated" in response.json()["detail"]

    @pytest.mark.parametrize("field, value", [
        ("display_order", 3), ("sketch_x", 1), ("sketch_y", 1), ("added_in_field", True), ("reported_quantity", 9),
        ("quantity_delta_reason", "x"), ("is_assessable_override", True), ("is_assessable_override_reason", "x"),
    ])
    def test_what_is_one_flags_own_is_refused(self, admin_client, field, value):
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS) as run:
            response = admin_client.patch(EDIT_URL, json=body(FLAG_ID, **{field: value}))
        assert response.status_code == 422 and f"{field} is set one flag at a time" in response.text
        run.assert_not_called()

    def test_none_or_more_than_200_flags_is_422(self, admin_client):
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS) as run:
            assert admin_client.patch(EDIT_URL, json={"flag_ids": [], "patch": TEMPLATE}).status_code == 422
            assert admin_client.patch(EDIT_URL, json=body(*[FLAG_ID] * 201)).status_code == 422
        run.assert_not_called()

    def test_a_pay_item_is_looked_up_once_for_all(self, admin_client):
        rows = [{**FLAG_ROW, "pay_item_id": None}, SECOND_ROW]
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS, side_effect=[rows, rows]), \
                patch(MEASUREMENTS, return_value=[]), patch(CONTRACT, return_value=[PAY_ITEM_ROW]) as contract:
            assert admin_client.patch(EDIT_URL, json=body(FLAG_ID, SECOND_ID, pay_item_id=str(PAY_ITEM_ID))).status_code == 200
        assert contract.call_count == 1

    def test_reclassified_flags_are_weighed_against_their_page_once_and_not_each_other(self, admin_client):
        placed = {**FLAG_ROW, "sketch_x": 400.0, "sketch_y": 300.0, "pay_item_id": None, "surveyed_thickness": "4in"}
        other = {**placed, "id": SECOND_ID, "display_order": 2, "sketch_x": 480.0}
        extra = {"scale_px_per_ft": Decimal("16"), "bundled": False, "frozen": False}
        bundle = UUID("b1000000-0000-4000-8000-000000000001")
        page = [{**placed, **extra, "measurement_id": UUID(int=1)}, {**other, **extra, "measurement_id": UUID(int=2)},
                {**placed, **extra, "id": UUID(int=3), "sketch_x": 560.0, "surveyed_thickness": "7in", "bundled": True,
                 "measurement_id": bundle}]
        with patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS, side_effect=[[placed, other]] * 2) as run, \
                patch(MEASUREMENTS, return_value=page) as read:
            assert admin_client.patch(EDIT_URL, json=body(FLAG_ID, SECOND_ID, surveyed_thickness="7in")).status_code == 200
        assert read.call_count == 1
        # Only the second touches the bundle; the first touches the second, which is moving
        assert [row["target_id"] for row in run.call_args.args[1][0].obj] == [None, str(bundle)]

    def test_who(self, demo_client):
        with patch(PIRS, return_value=[PIR_ROW]), patch(PROJECTS, return_value=ON_PROJECT), patch(FLAGS) as run:
            assert demo_client.patch(EDIT_URL, json=body(FLAG_ID)).status_code == 403
        with signed_in(MEMBER_ROW) as client, patch(PIRS, return_value=[PIR_ROW]), patch(FLAGS) as run:
            with patch(PROJECTS, return_value=[]):
                assert client.patch(EDIT_URL, json=body(FLAG_ID)).status_code == 403
            with patch(PROJECTS, return_value=ON_PROJECT), \
                    patch(PROPS, return_value=[{**PROPERTY_ROW, "deleted_at": DELETED}]):
                response = client.patch(EDIT_URL, json=body(FLAG_ID))
            assert (response.status_code, response.json()["detail"]) == (400, "Property is deleted")
        run.assert_not_called()

    def test_a_member_edits_them(self):
        with signed_in(MEMBER_ROW) as client, patch(PIRS, return_value=[PIR_ROW]), patch(PROJECTS, return_value=ON_PROJECT), \
                patch(PROPS, return_value=[PROPERTY_ROW]), patch(FLAGS, side_effect=[[FLAG_ROW], [FLAG_ROW]]):
            assert client.patch(EDIT_URL, json=body(FLAG_ID)).status_code == 200


class TestBulkCreate:
    def test_every_flag_lands_in_one_statement_with_its_measurement(self, admin_client):
        flags = [{**BODY, "display_order": order, "sketch_x": 10 * order, "sketch_y": 5} for order in (1, 2, 3)]
        with patch(PAGES, return_value=[PAGE_ROW]), patch(FLAGS, return_value=[FLAG_ROW, SECOND_ROW]) as run:
            response = admin_client.post(CREATE_URL, json={"flags": flags})
        assert response.status_code == 201 and response.json()["message"] == "2 flags added"
        assert run.call_count == 1
        sql, (rows, page_id, creator) = run.call_args.args
        assert (page_id, creator) == (PAGE_ID, ADMIN_ID)
        assert [(row["display_order"], row["sketch_x"], row["computed_quantity"]) for row in rows.obj] == [
            (1, 10.0, "20.00"), (2, 20.0, "20.00"), (3, 30.0, "20.00")]
        assert rows.obj[0]["original_dimensions"] == {"shape": "rectangle", "dimensions": {"L": 5.0, "W": 4.0}}
        flat = " ".join(sql.split())
        assert "INSERT INTO icid.flag_measurements" in flat and "AND NOT EXISTS (SELECT 1 FROM x WHERE NOT" in flat

    def test_a_pay_item_of_another_project_names_the_flag_and_adds_none(self, admin_client):
        flags = [BODY, {**BODY, "display_order": 2, "pay_item_id": str(PAY_ITEM_ID)}]
        with patch(PAGES, return_value=[PAGE_ROW]), patch(CONTRACT, return_value=[]), patch(FLAGS) as run:
            response = admin_client.post(CREATE_URL, json={"flags": flags})
        assert (response.status_code, response.json()["detail"]) == (400, "Flag #2: Pay item belongs to a different project")
        run.assert_not_called()

    def test_one_bad_flag_refuses_them_all(self, admin_client):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(FLAGS) as run:
            response = admin_client.post(CREATE_URL, json={"flags": [BODY, {**BODY, "dimensions": {"L": 0, "W": 4}}]})
        assert response.status_code == 422
        run.assert_not_called()

    def test_none_or_more_than_100_is_422(self, admin_client):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(FLAGS) as run:
            assert admin_client.post(CREATE_URL, json={"flags": []}).status_code == 422
            assert admin_client.post(CREATE_URL, json={"flags": [BODY] * 101}).status_code == 422
        run.assert_not_called()

    def test_a_replaced_page_takes_none_before_or_during(self, admin_client):
        with patch(PAGES, return_value=[{**PAGE_ROW, "deleted_at": datetime(2027, 1, 1, tzinfo=timezone.utc)}]), \
                patch(FLAGS) as run:
            assert admin_client.post(CREATE_URL, json={"flags": [BODY]}).status_code == 400
        run.assert_not_called()
        with patch(PAGES, return_value=[PAGE_ROW]), patch(FLAGS, return_value=[]):
            response = admin_client.post(CREATE_URL, json={"flags": [BODY]})
        assert (response.status_code, response.json()["detail"]) == (400, "Page is deleted")

    def test_a_demo_user_and_someone_off_the_project_are_403(self, demo_client):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(FLAGS) as run:
            with patch(PROJECTS, return_value=ON_PROJECT):
                assert demo_client.post(CREATE_URL, json={"flags": [BODY]}).status_code == 403
            with signed_in(MEMBER_ROW) as client, patch(PROJECTS, return_value=[]):
                assert client.post(CREATE_URL, json={"flags": [BODY]}).status_code == 403
        run.assert_not_called()


def test_a_failed_statement_is_none():
    with patch(FLAGS, return_value=None):
        assert create_flags(PAGE_ID, ADMIN_ID, [{**BODY, "computed_quantity": Decimal("20")}]) is None
        assert update_flags([{"id": FLAG_ID}], ADMIN_ID) is None
