from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

import pytest

from tests.conftest import signed_in
from tests.v1.test_flags import (
    ADMIN_ID, BODY, CONTRACT, FLAG_ID, FLAG_ROW, FLAGS, FLAGS_URL, MEASUREMENTS, MEMBER_ID, MEMBER_ROW, PAGE_ROW,
    PAGES, PAY_ITEM_ROW, PROJECTS, URL, error_messages, written,
)

# ---------------------------------------------------------------------------
# Simplified Smart PIR: a flag's classification, the pay item it swaps, the override of its assessability and flags
# added in the field, through /v1/pir-pages/{pir_page_id}/flags and /v1/flags/{flag_id}
# ---------------------------------------------------------------------------

AAS, BAS, BR = (UUID(f"c1000000-0000-4000-8000-00000000000{n}") for n in (1, 2, 3))
IDR_ID = UUID("9b2d4f6a-8c1e-4a3b-9d5f-7e1a2b3c4d5e")
CLAIM = {"claimed_by_idr_id": IDR_ID, "claimed_by_idr_number": "004"}
SHAPE = {"display_order": 1, "shape": "rectangle", "dimensions": {"L": 5, "W": 5}}
QUADRANT = {"shape": "corner_quadrant", "dimensions": {"H": 5.66, "C": 18, "R1": 12.58, "R2": 12, "A": 4.83, "B": 3.83}}
EXISTING = {"is_existing": True, "classification": "existing", "surveyed_is_assessable": False,
            "surveyed_non_assessable_reason": "existing_sidewalk"}
TREE = {"is_tree": True, "classification": "tree", "surveyed_is_assessable": False,
        "surveyed_non_assessable_reason": "tree"}
OVERRIDE = {"is_assessable_override": False, "is_assessable_override_reason": "DOT letter"}
OVERRIDDEN = {**OVERRIDE, "surveyed_is_assessable": False, "surveyed_non_assessable_reason": "other",
              "assessable_before_override": True, "non_assessable_reason_before_override": None,
              "is_assessable_override_by": MEMBER_ID}


def catalog(sql, params=None):
    """Answer the contract-items reads: one item each of 4.13 AAS, BAS and BR, looked up by number or by id."""
    items = [{**PAY_ITEM_ROW, "pay_item_uuid": uuid, "pay_item_ref": ref}
             for uuid, ref in ((AAS, "4.13 AAS"), (BAS, "4.13 BAS"), (BR, "4.13 BR"))]
    return [item for item in items if item["pay_item_ref"] in params or item["pay_item_uuid"] in params]


def held(*roles: str):
    """Answer the project statements: on the project, holding the roles given."""
    def answer(sql, params=None):
        return [{"role": role} for role in roles] if "SELECT role" in sql else [{"?column?": 1}]
    return answer


def create(client, body):
    """Create a flag on the page. Returns the response and the values written (None when nothing was)."""
    with patch(PAGES, return_value=[PAGE_ROW]), patch(CONTRACT, side_effect=catalog), \
            patch(FLAGS, return_value=[FLAG_ROW]) as run:
        response = client.post(FLAGS_URL, json=body)
        return response, written(run) if run.called else None


def edit(client, body, **stored):
    """PATCH the flag as stored. Returns the response, the values written (None when nothing was) and the statement."""
    row = {**FLAG_ROW, "claimed_by_idr_id": None, **stored}
    with patch(FLAGS, side_effect=[[row], [row]]) as run, patch(MEASUREMENTS, return_value=[]), \
            patch(CONTRACT, side_effect=catalog):
        response = client.patch(URL, json=body)
        wrote = run.call_count == 2
        return response, written(run) if wrote else None, run.call_args.args


class TestCreate:
    @pytest.mark.parametrize("picked, existing, tree, thickness, assessable, reason, item", [
        ("constructed_4", False, False, "4in", True, None, AAS),
        ("constructed_7", False, False, "7in", True, None, BAS),
        ("existing", True, False, "4in", False, "existing_sidewalk", None),
        ("tree", False, True, "4in", False, "tree", None),
    ])
    def test_a_classification_is_all_a_flag_needs(self, admin_client, picked, existing, tree, thickness, assessable,
                                                  reason, item):
        response, values = create(admin_client, {**SHAPE, "classification": picked})
        assert response.status_code == 201
        assert (values["is_existing"], values["is_tree"], values["surveyed_thickness"]) == (existing, tree, thickness)
        assert (values["surveyed_is_assessable"], values["surveyed_non_assessable_reason"]) == (assessable, reason)
        assert values["pay_item_id"] == item and values["surveyed_mark"] == "number_only"
        assert values["original_dimensions"].obj == {"shape": "rectangle", "dimensions": {"L": 5.0, "W": 5.0}}

    def test_a_7_inch_assessed_as_4_stays_one(self, admin_client):
        _, values = create(admin_client, {**SHAPE, "classification": "constructed_7", "surveyed_thickness": "7in_as_4in"})
        assert (values["surveyed_thickness"], values["pay_item_id"]) == ("7in_as_4in", BAS)

    def test_a_pay_item_sent_is_kept_and_a_null_too(self, admin_client):
        assert create(admin_client, {**SHAPE, "classification": "constructed_7", "pay_item_id": str(BR)})[1]["pay_item_id"] == BR
        assert create(admin_client, {**SHAPE, "classification": "constructed_7", "pay_item_id": None})[1]["pay_item_id"] is None

    def test_without_one_it_is_as_before(self, admin_client):
        response, values = create(admin_client, BODY)
        assert response.status_code == 201
        assert values["pay_item_id"] is None and (values["is_existing"], values["is_tree"]) == (False, False)

    @pytest.mark.parametrize("body, message", [
        ({**SHAPE, "classification": "asphalt"}, "Input should be 'constructed_4'"),
        ({**BODY, "is_existing": True, "is_tree": True}, "a flag is existing or a tree, not both"),
        ({**SHAPE, **QUADRANT, "classification": "tree"}, "a corner_quadrant flag can't be a tree"),
        ({**SHAPE, **QUADRANT, "classification": "existing"}, "a corner_quadrant flag can't be existing"),
        ({**SHAPE, **QUADRANT, "classification": "constructed_7"}, "a corner_quadrant flag is always constructed_4"),
    ])
    def test_what_isnt_one_is_422(self, admin_client, body, message):
        response, values = create(admin_client, body)
        assert response.status_code == 422 and message in error_messages(response) and values is None


class TestReclassify:
    @pytest.mark.parametrize("picked, item, takes", [
        ("constructed_7", AAS, BAS),  # its old default swaps
        ("constructed_7", None, BAS),  # none takes the new one's
        ("constructed_7", BR, BR),  # a pay item somebody picked stays
        ("existing", BR, None), ("tree", AAS, None),  # never billed
    ])
    def test_it_swaps_the_pay_item_only_when_it_is_the_old_default(self, admin_client, picked, item, takes):
        response, values, _ = edit(admin_client, {"classification": picked}, pay_item_id=item)
        assert response.status_code == 200 and values["pay_item_id"] == takes

    def test_a_pay_item_sent_with_it_wins(self, admin_client):
        _, values, _ = edit(admin_client, {"classification": "constructed_7", "pay_item_id": str(BR)}, pay_item_id=AAS)
        assert values["pay_item_id"] == BR

    def test_the_same_classification_swaps_nothing(self, admin_client):
        _, values, _ = edit(admin_client, {"classification": "constructed_4"}, pay_item_id=None)
        assert values["pay_item_id"] is None

    def test_a_7_inch_as_4_with_the_4_inch_item_is_on_an_old_default(self, admin_client):
        stored = {"surveyed_thickness": "7in_as_4in", "classification": "constructed_7"}
        for item in (AAS, BAS):
            _, values, _ = edit(admin_client, {"classification": "constructed_4"}, pay_item_id=item, **stored)
            assert (values["surveyed_thickness"], values["pay_item_id"]) == ("4in", AAS)

    @pytest.mark.parametrize("stored", [EXISTING, TREE], ids=["existing", "tree"])
    @pytest.mark.parametrize("mark, assessable, reason", [
        ("number_only", True, None), ("cross", False, "other"), ("cross_with_number", False, "other")])
    def test_leaving_existing_or_a_tree_takes_the_surveys_assessability_back(self, admin_client, stored, mark,
                                                                            assessable, reason):
        response, values, _ = edit(admin_client, {"classification": "constructed_4"}, **stored, surveyed_mark=mark)
        assert response.status_code == 200
        assert (values["surveyed_is_assessable"], values["surveyed_non_assessable_reason"]) == (assessable, reason)
        assert (values["is_existing"], values["is_tree"], values["pay_item_id"]) == (False, False, AAS)

    def test_an_edit_of_something_else_leaves_what_it_is(self, admin_client):
        for stored in (EXISTING, TREE):
            _, values, _ = edit(admin_client, {"display_order": 4}, **stored)
            assert (values["is_existing"], values["is_tree"]) == (stored is EXISTING, stored is TREE)

    def test_a_claimed_flag_isnt_reclassified(self, admin_client):
        for picked in ("constructed_7", "tree"):
            response, values, _ = edit(admin_client, {"classification": picked}, **CLAIM)
            assert response.status_code == 409 and values is None
            assert response.json() == {"detail": "This flag is claimed; unlock its IDR first: IDR 004"}

    def test_a_bundled_flag_without_a_pay_item_to_lose_is_broken_out_first(self, admin_client):
        response, values, _ = edit(admin_client, {"classification": "tree"}, bundled=True)
        assert response.status_code == 422 and response.json() == {"detail": "Break up its bundle first"} and values is None
        assert edit(admin_client, {"classification": "tree"}, bundled=True, pay_item_id=AAS)[0].status_code == 200

    def test_the_change_is_in_the_flags_history(self, admin_client):
        _, _, (sql, _) = edit(admin_client, {"classification": "constructed_7"})
        flat = " ".join(sql.split())
        assert "old.classification AS old_classification" in flat
        assert "('classification', COALESCE(to_jsonb(c.old_classification), 'null'::jsonb)" in flat
        assert "('is_assessable_override', COALESCE(to_jsonb(c.old_override), 'null'::jsonb)" in flat


class TestOverride:
    @pytest.mark.parametrize("role", ["oe", "re"])
    def test_an_oe_or_re_overrides_with_a_reason(self, role):
        with signed_in(MEMBER_ROW) as member, patch(PROJECTS, side_effect=held(role)):
            response, values, (_, params) = edit(member, {**OVERRIDE, "is_assessable_override_reason": "  DOT letter "})
        assert response.status_code == 200
        assert (values["surveyed_is_assessable"], values["surveyed_non_assessable_reason"]) == (False, "other")
        assert (values["is_assessable_override"], values["is_assessable_override_reason"]) == (False, "DOT letter")
        assert values["is_assessable_override_by"] == MEMBER_ID and values["is_assessable_override_at"] is not None
        assert (values["assessable_before_override"], values["non_assessable_reason_before_override"]) == (True, None)
        assert params[-2:] == ("DOT letter", MEMBER_ID)  # its flag_edits rows'

    def test_an_inspector_is_403(self):
        with signed_in(MEMBER_ROW) as member, patch(PROJECTS, side_effect=held("inspector")):
            response, values, _ = edit(member, OVERRIDE)
        assert response.status_code == 403 and response.json() == {"detail": "Role required: oe/re"} and values is None

    @pytest.mark.parametrize("body, stored, status, detail", [
        ({"is_assessable_override": True}, {}, 422, "An override needs a reason"),
        ({"is_assessable_override": True, "is_assessable_override_reason": "  "}, {}, 422, "An override needs a reason"),
        ({"is_assessable_override_reason": "x"}, {}, 422, "Send is_assessable_override with its reason"),
        ({**OVERRIDE, "surveyed_is_assessable": False}, {}, 422,
         "Send the survey's assessability or an override of it, not both"),
        (OVERRIDE, CLAIM, 409, "This flag is claimed; unlock its IDR first: IDR 004"),
        (OVERRIDE, TREE, 422, "An existing flag, a tree and a corner quadrant are never assessed: there is nothing to override"),
        (OVERRIDE, QUADRANT, 422,
         "An existing flag, a tree and a corner quadrant are never assessed: there is nothing to override"),
        ({"surveyed_is_assessable": True, "surveyed_non_assessable_reason": None}, OVERRIDDEN, 409,
         "Its assessability is overridden: clear the override to change it"),
    ])
    def test_what_cant_be_is_refused(self, admin_client, body, stored, status, detail):
        response, values, _ = edit(admin_client, body, **stored)
        assert (response.status_code, response.json()) == (status, {"detail": detail}) and values is None

    def test_assessable_over_the_strip_and_back(self, admin_client):
        flipped = {"surveyed_is_assessable": False, "surveyed_non_assessable_reason": "outside_property_line"}
        _, values, _ = edit(admin_client, {"is_assessable_override": True, "is_assessable_override_reason": "r"}, **flipped)
        assert (values["surveyed_is_assessable"], values["surveyed_non_assessable_reason"]) == (True, None)
        before = {key: values[key] for key in values if "override" in key}
        _, values, _ = edit(admin_client, {"is_assessable_override": None}, **before, surveyed_is_assessable=True)
        assert (values["surveyed_is_assessable"], values["surveyed_non_assessable_reason"]) == (False, "outside_property_line")
        assert all(values[key] is None for key in before)

    def test_a_second_override_keeps_what_the_first_replaced(self, admin_client):
        _, values, _ = edit(admin_client, {"is_assessable_override": True, "is_assessable_override_reason": "again"}, **OVERRIDDEN)
        assert (values["assessable_before_override"], values["surveyed_is_assessable"]) == (True, True)

    def test_clearing_none_changes_nothing(self, admin_client):
        response, values, _ = edit(admin_client, {"is_assessable_override": None})
        assert response.status_code == 200 and values["surveyed_is_assessable"] is True

    def test_another_edit_keeps_it_and_becoming_a_tree_drops_it(self, admin_client):
        _, values, _ = edit(admin_client, {"display_order": 3}, **OVERRIDDEN)
        assert {key: values[key] for key in OVERRIDDEN} == OVERRIDDEN
        _, values, _ = edit(admin_client, {"classification": "tree"}, **OVERRIDDEN)
        assert values["is_assessable_override"] is None and values["surveyed_non_assessable_reason"] == "tree"


class TestAddedInTheField:
    BODY = {**SHAPE, "classification": "constructed_4", "added_in_field": True}

    @pytest.mark.parametrize("roles, role, confirmed", [
        (("inspector",), "inspector", False), (("inspector", "oe"), "oe", True), (("oe", "re"), "re", True)])
    def test_it_records_who_added_it(self, roles, role, confirmed):
        with signed_in(MEMBER_ROW) as member, patch(PROJECTS, side_effect=held(*roles)):
            response, values = create(member, self.BODY)
        assert response.status_code == 201 and values["surveyed_mark"] == "none"
        assert (values["added_by_role"], values["added_flag_confirmed"]) == (role, confirmed)

    def test_an_admins_is_confirmed_and_a_surveyed_flag_records_no_one(self, admin_client):
        _, values = create(admin_client, self.BODY)
        assert (values["added_by_role"], values["added_flag_confirmed"]) == ("admin", True)
        _, values = create(admin_client, {**SHAPE, "classification": "constructed_4"})
        assert (values["added_by_role"], values["added_flag_confirmed"]) == (None, False)

    ADDED = {"added_in_field": True, "surveyed_mark": "none", "added_by_role": "inspector", "added_flag_confirmed": False}

    def test_an_edit_keeps_it_and_a_reshaped_flag_keeps_its_original_dimensions(self, admin_client):
        _, values, (sql, _) = edit(admin_client, {"dimensions": {"L": 9, "W": 9}}, **self.ADDED)
        assert (values["added_by_role"], values["added_flag_confirmed"]) == ("inspector", False)
        assert "original_dimensions" not in sql[sql.index("SET pay_item_id") if "SET pay_item_id" in sql else 0:sql.index("RETURNING")]

    def test_an_inspector_cant_take_it_as_surveyed(self):
        body = {"added_in_field": False, "surveyed_mark": "number_only"}
        with signed_in(MEMBER_ROW) as member, patch(PROJECTS, side_effect=held("inspector")):
            assert edit(member, body, **self.ADDED)[0].status_code == 403
        with signed_in(MEMBER_ROW) as member, patch(PROJECTS, side_effect=held("oe")):
            response, values, _ = edit(member, body, **self.ADDED)
        assert response.status_code == 200 and (values["added_by_role"], values["added_flag_confirmed"]) == (None, False)

    def confirm(self, client, *rows):
        """POST the confirmation, the flag's statements answered with the rows in turn."""
        with patch(FLAGS, side_effect=[[row] if row else [] for row in rows]) as run:
            return client.post(f"{URL}/confirm"), run

    def test_an_oe_confirms_it(self):
        row = {**FLAG_ROW, **self.ADDED}
        with signed_in(MEMBER_ROW) as member, patch(PROJECTS, side_effect=held("oe")):
            response, run = self.confirm(member, row, {**row, "added_flag_confirmed": True})
        assert response.status_code == 200 and response.json()["message"] == "Flag confirmed"
        assert response.json()["data"]["added_flag_confirmed"] is True
        sql, params = run.call_args.args
        assert "INSERT INTO icid.flag_edits" in sql and params == (FLAG_ID, None, MEMBER_ID)

    def test_again_changes_nothing(self, admin_client):
        response, run = self.confirm(admin_client, {**FLAG_ROW, **self.ADDED, "added_flag_confirmed": True})
        assert response.status_code == 200 and response.json()["message"] == "Flag was already confirmed"
        assert run.call_count == 1

    def test_a_demo_user_never_confirms(self, demo_client):
        with patch(PROJECTS, side_effect=held("inspector")):
            assert self.confirm(demo_client, {**FLAG_ROW, **self.ADDED})[0].status_code == 403

    def test_what_cant_be_confirmed(self, admin_client):
        row = {**FLAG_ROW, **self.ADDED}
        assert self.confirm(admin_client, FLAG_ROW)[0].status_code == 400
        assert self.confirm(admin_client, {**row, "deleted_at": FLAG_ROW["created_at"]})[0].status_code == 400
        assert self.confirm(admin_client, None)[0].status_code == 404
        assert self.confirm(admin_client, row, None)[0].status_code == 409
        with signed_in(MEMBER_ROW) as member, patch(PROJECTS, side_effect=held("inspector")):
            assert self.confirm(member, row)[0].status_code == 403


def test_the_pay_item_never_swaps_when_the_new_default_isnt_known(admin_client):
    """Two 4.13 AAS items: a 7in flag on its default reclassified to 4in is left without one, for the OE to pick."""
    twice = [{**PAY_ITEM_ROW, "pay_item_uuid": AAS, "pay_item_ref": "4.13 AAS", "quantity": Decimal("1")}] * 2
    row = {**FLAG_ROW, "claimed_by_idr_id": None, "surveyed_thickness": "7in", "classification": "constructed_7", "pay_item_id": BAS}
    with patch(FLAGS, side_effect=[[row], [row]]) as run, patch(MEASUREMENTS, return_value=[]), \
            patch(CONTRACT, side_effect=lambda sql, params: twice if "4.13 AAS" in params else catalog(sql, params)):
        assert admin_client.patch(URL, json={"classification": "constructed_4"}).status_code == 200
    assert written(run)["pay_item_id"] is None
    assert run.call_args.args[1][-1] == ADMIN_ID
