from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID

import pytest

from api.queries.flag_measurements import list_remesh_neighbours
from tests.conftest import ADMIN_USER_ROW, signed_in

# ---------------------------------------------------------------------------
# POST /v1/pir-pages/{pir_page_id}/measurements/bundle, GET and DELETE /v1/measurements/{measurement_id} (Slice Y3b-2)
# Mock rows are dicts, as run_query returns them: a page as api.queries.pir_pages reads it, a page's flags as
# list_remesh_neighbours reads them, and a measurement as get_measurement reads it.
# ---------------------------------------------------------------------------

PAGES = "api.queries.pir_pages.run_query"
FLAGS = "api.queries.flags.run_query"
MEASUREMENTS = "api.queries.flag_measurements.run_query"
PROJECTS = "api.queries.projects.run_query"

ADMIN_ID = ADMIN_USER_ROW["uuid"]
MEMBER_ROW = {**ADMIN_USER_ROW, "uuid": UUID("b0000000-0000-4000-8000-000000000002"), "role": None}
PAGE_ID = UUID("e2000000-0000-4000-8000-000000000001")
PIR_ID = UUID("e1000000-0000-4000-8000-000000000001")
BUNDLE_ID = UUID("b1000000-0000-4000-8000-000000000001")
IDR_ID = UUID("e4000000-0000-4000-8000-000000000001")
URL = f"/v1/pir-pages/{PAGE_ID}/measurements/bundle"
MEASUREMENT_URL = f"/v1/measurements/{BUNDLE_ID}"
NOW = datetime(2026, 10, 29, 9, 0, tzinfo=timezone.utc)
OUTLINE = {"rectangles": [{"L": 10, "W": 5}]}

PAGE_ROW = {"pir_page_id": PAGE_ID, "pir_id": PIR_ID, "property_id": UUID("e0000000-0000-4000-8000-000000000001"),
            "project_id": "HWS0023", "page_number": 1, "image_path": "pirs/x/page-1.png", "image_mime": "image/png",
            "width_px": 1650, "height_px": 1275, "scale_px_per_ft": Decimal("16"), "rotation_deg": 0,
            "created_at": NOW, "updated_at": NOW, "deleted_at": None, "deleted_by": None,
            "pir_deleted_at": None, "property_deleted_at": None}


def flag_id(n: int) -> UUID:
    """The nth test flag's id."""
    return UUID(f"f3000000-0000-4000-8000-00000000000{n}")


def neighbour(n: int, x: float, **changes) -> dict:
    """A live 5 x 5 ft 4in assessable flag on the page centred at (x, 300), as list_remesh_neighbours returns it."""
    return {"id": flag_id(n), "display_order": n, "measurement_id": UUID(f"a1000000-0000-4000-8000-00000000000{n}"),
            "shape": "rectangle", "dimensions": {"L": 5, "W": 5}, "sketch_x": x, "sketch_y": 300, "rotation": 0,
            "surveyed_thickness": "4in", "surveyed_is_assessable": True, "pay_item_id": None, "claimed_by_idr_id": None,
            "claimed_by_idr_number": None, "scale_px_per_ft": Decimal("16"), "bundled": False, "frozen": False, "is_existing": False,
            **changes}


A, B, C = neighbour(1, 400), neighbour(2, 480), neighbour(3, 560)


def measurement_row(**changes) -> dict:
    """A bundle of flags 1 and 2 as get_measurement returns it."""
    return {"measurement_id": BUNDLE_ID, "pir_id": PIR_ID, "property_id": PAGE_ROW["property_id"],
            "project_id": "HWS0023", "outer_shape": "component_rectangles", "outer_dimensions": OUTLINE,
            "outer_area": Decimal("50.00"), "deductions": [], "needs_remeasure": False, "pay_item_id": None,
            "surveyed_thickness": "4in", "surveyed_is_assessable": True, "bundled": True, "frozen": False,
            "claimed_by_idr_number": None, "retired_at": None, "created_at": NOW, "created_by": ADMIN_ID,
            "updated_at": NOW, "updated_by": None,
            "members": [{"flag_id": str(flag_id(n)), "display_order": n, "pir_page_id": str(PAGE_ID),
                         "area_share_fraction": 0.5, "computed_quantity": 25.0, "quantity": 25.0,
                         "claimed_by_idr_id": None, "deleted_at": None} for n in (1, 2)],
            **changes}


def measurements(page=(A, B, C), formed=None, found=None, broken=None, updated=None):
    """
    Answer the measurement statements: the page's flags, the bundle formed, the measurement read (one dict, or a list
    answered in turn), the break-up's counts.
    """
    reads = list(found) if isinstance(found, list) else None

    def answer(sql, params=None):
        if "bd_new AS" in sql:
            return [{"measurement_id": BUNDLE_ID}] if formed is None else formed
        if "me_new AS" in sql:
            return [{"measurement_id": BUNDLE_ID}] if updated is None else updated
        if "ub_retired AS" in sql:
            return [{"retired": 1, "members": 2, "fresh": 2, "edits": 5}] if broken is None else broken
        if "FROM icid.flag_measurements me" in sql:
            row = reads.pop(0) if reads is not None else (measurement_row() if found is None else found)
            return [row] if row else []
        return list(page)
    return answer


def roles(*held: str):
    """Answer the project statements: on the project, holding the roles given."""
    def answer(sql, params=None):
        return [{"role": role} for role in held] if "SELECT role" in sql else [{"?column?": 1}]
    return answer


class TestBundle:
    def test_an_admin_bundles_abutting_flags_of_one_classification(self, admin_client):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements()) as run:
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["message"] == "Bundle formed: 2 flags"
        assert body["data"]["measurement_id"] == str(BUNDLE_ID) and body["data"]["bundled"] is True
        assert [m["display_order"] for m in body["data"]["members"]] == [1, 2]
        sql, params = next(call.args for call in run.call_args_list if "bd_new AS" in call.args[0])
        ids = [A["id"], B["id"]]
        assert params[:6] == (ADMIN_ID, ids, PAGE_ID, "4in", None, ids)
        assert params[6] == "component_rectangles" and params[7].obj == {"rectangles": [{"L": 10.0, "W": 5.0}]} and params[8] == Decimal("50.00")
        assert params[9:] == (None, "4in", True)

    def test_the_outer_area_is_the_rectangles_measured(self, admin_client):
        outline = {"rectangles": [{"L": 10, "W": 5}, {"L": 2.5, "W": 3.3}, {"L": 0.333, "W": 1}]}
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements()) as run:
            admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": outline})
        params = next(call.args[1] for call in run.call_args_list if "bd_new AS" in call.args[0])
        assert params[8] == Decimal("58.58")  # 50.00 + 8.25 + 0.33, each to the cent

    def test_three_in_a_chain_bundle_though_the_ends_dont_touch(self, admin_client):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements()):
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(C["id"]), str(B["id"])],
                                                    "outer_dimensions": OUTLINE})
        assert response.status_code == 201

    @pytest.mark.parametrize("first, second, stored", [(True, False, True), (False, True, True), (False, False, False)])
    def test_assessable_and_non_assessable_flags_bundle_together(self, admin_client, first, second, stored):
        page = ({**A, "surveyed_is_assessable": first}, {**B, "surveyed_is_assessable": second})
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements(page)) as run:
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert response.status_code == 201, response.text
        sql, params = next(call.args for call in run.call_args_list if "bd_new AS" in call.args[0])
        assert params[-1] is stored  # whether any was assessable
        assert "(x.surveyed_thickness, x.pay_item_id) IS NOT DISTINCT FROM (%s::text, %s::uuid)" in " ".join(sql.split())

    def test_a_corner_quadrant_is_never_bundled_422(self, admin_client):
        quadrant = {**B, "shape": "corner_quadrant", "dimensions": {"H": 5.66, "C": 18, "R1": 12.58, "R2": 12, "A": 4.83, "B": 3.83}}
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements((A, quadrant))) as run:
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert response.status_code == 422
        assert response.json()["detail"] == "corner_quadrant cannot be bundled: Flag 2"
        assert not any("bd_new AS" in call.args[0] for call in run.call_args_list)

    def test_an_existing_flag_is_never_bundled_422(self, admin_client):
        # Pilot sweep #3
        with patch(PAGES, return_value=[PAGE_ROW]), \
                patch(MEASUREMENTS, side_effect=measurements((A, {**B, "is_existing": True}))) as run:
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert response.status_code == 422
        assert response.json()["detail"] == "An existing flag cannot be bundled: Flag 2"
        assert not any("bd_new AS" in call.args[0] for call in run.call_args_list)

    def test_a_tree_is_never_bundled_422(self, admin_client):
        with patch(PAGES, return_value=[PAGE_ROW]), \
                patch(MEASUREMENTS, side_effect=measurements((A, {**B, "is_tree": True}))) as run:
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert response.status_code == 422 and response.json()["detail"] == "A tree cannot be bundled: Flag 2"
        assert not any("bd_new AS" in call.args[0] for call in run.call_args_list)

    def test_the_neighbours_read_carries_is_existing(self):
        with patch(MEASUREMENTS, return_value=[]) as run:
            list_remesh_neighbours(PAGE_ID)
        assert "f.is_existing" in run.call_args.args[0]

    @pytest.mark.parametrize("ids, page, detail", [
        ([1], (A, B), "A bundle takes at least two flags"),
        ([1, 1], (A, B), f"Flag {flag_id(1)} is listed twice"),
        ([1, 2], (A, {**B, "claimed_by_idr_id": IDR_ID, "claimed_by_idr_number": "Y15"}), "Flag 2 is claimed by IDR Y15"),
        ([1, 2], (A, {**B, "bundled": True}), "Flag 2 is already in a bundle"),
        ([1, 2], (A, {**B, "sketch_x": None}), "Flag 2 has no place on the page"),
        ([1, 2], (A, {**B, "surveyed_thickness": "7in"}),
         "Can't bundle: thickness differs on Flag 2 (from Flag 1)"),
        ([1, 2, 3], (A, B, {**C, "pay_item_id": IDR_ID}), "Can't bundle: pay item differs on Flag 3 (from Flag 1)"),
        ([1, 3], (A, B, C), "Flag 3 doesn't abut the rest"),
    ], ids=["one", "twice", "claimed", "bundled", "unplaced", "thickness", "pay item", "apart"])
    def test_flags_that_cant_be_bundled_are_400(self, admin_client, ids, page, detail):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements(page)) as run:
            response = admin_client.post(URL, json={"flag_ids": [str(flag_id(n)) for n in ids],
                                                    "outer_dimensions": OUTLINE})
        assert (response.status_code, response.json()["detail"]) == (400, detail)
        assert not any("bd_new AS" in call.args[0] for call in run.call_args_list)

    def test_a_flag_not_on_the_page_is_400(self, admin_client):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements((A,))), \
                patch(FLAGS, return_value=[]):
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert (response.status_code, response.json()["detail"]) == (400, f"Flag {B['id']} is not on this page")

    def test_a_deleted_flag_of_the_page_is_400(self, admin_client):
        deleted = {"id": B["id"], "display_order": 2, "pir_page_id": PAGE_ID, "deleted_at": NOW}
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements((A,))), \
                patch("api.v1.flag_measurements.get_flag", return_value=deleted):
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert (response.status_code, response.json()["detail"]) == (400, "Flag 2 is deleted")

    def test_a_page_without_a_scale_or_replaced_is_400(self, admin_client):
        body = {"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE}
        with patch(PAGES, return_value=[{**PAGE_ROW, "scale_px_per_ft": None}]), patch(MEASUREMENTS) as run:
            response = admin_client.post(URL, json=body)
        assert (response.status_code, response.json()["detail"]) == (400, "Set the scale of PIR page 1 first")
        run.assert_not_called()
        with patch(PAGES, return_value=[{**PAGE_ROW, "deleted_at": NOW}]):
            assert admin_client.post(URL, json=body).json()["detail"] == "Page is deleted"

    def test_flags_changed_meanwhile_is_409(self, admin_client):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS, side_effect=measurements(formed=[])):
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert (response.status_code, response.json()["detail"]) == (409, "The flags changed meanwhile; read them again")

    @pytest.mark.parametrize("outline", [
        {"rectangles": []}, {"rectangles": [{"L": 1, "W": 1}] * 4}, {"rectangles": [{"L": 0, "W": 1}]},
        {"rectangles": [{"L": 1}]}, {"rectangles": [{"L": 1, "W": 1}], "extra": 1}, {},
    ], ids=["none", "four", "zero", "no-width", "extra-key", "missing"])
    def test_an_outline_that_isnt_1_to_3_rectangles_is_422(self, admin_client, outline):
        with patch(PAGES, return_value=[PAGE_ROW]), patch(MEASUREMENTS) as run:
            response = admin_client.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": outline})
        assert response.status_code == 422
        run.assert_not_called()

    @pytest.mark.parametrize("role", ["oe", "re"])
    def test_an_oe_or_re_bundles(self, role):
        with signed_in(MEMBER_ROW) as member, patch(PAGES, return_value=[PAGE_ROW]), \
                patch(PROJECTS, side_effect=roles(role)), patch(MEASUREMENTS, side_effect=measurements()):
            response = member.post(URL, json={"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE})
        assert response.status_code == 201

    def test_an_inspector_and_a_demo_user_are_refused(self, demo_client):
        body = {"flag_ids": [str(A["id"]), str(B["id"])], "outer_dimensions": OUTLINE}
        with signed_in(MEMBER_ROW) as inspector, patch(PAGES, return_value=[PAGE_ROW]), \
                patch(PROJECTS, side_effect=roles("inspector")), patch(MEASUREMENTS) as run:
            response = inspector.post(URL, json=body)
        assert (response.status_code, response.json()["detail"]) == (403, "Role required: oe/re")
        with patch(PAGES, return_value=[{**PAGE_ROW, "project_id": "DEMO01"}]), patch(PROJECTS, side_effect=roles()):
            assert demo_client.post(URL, json=body).status_code == 403
        run.assert_not_called()


class TestRead:
    def test_it_returns_the_measurement_and_its_members(self, admin_client):
        with patch(MEASUREMENTS, side_effect=measurements()) as run:
            response = admin_client.get(MEASUREMENT_URL)
        assert response.status_code == 200
        data = response.json()["data"]
        assert (data["outer_area"], data["frozen"], len(data["members"])) == (50.0, False, 2)
        assert run.call_args.args[1] == (BUNDLE_ID,)

    @pytest.mark.parametrize("original, drift, warns", [
        ({"L": 5, "W": 5}, 0.0, False), ({"L": 5, "W": 4}, 25.0, False),  # exactly 25%: no warning yet
        ({"L": 5, "W": 3.99}, 25.3, True), ({"L": 5, "W": 7}, -28.6, True), (None, None, False),
    ])
    def test_a_share_far_from_the_flags_original_size_warns(self, admin_client, original, drift, warns):
        found = measurement_row()  # 50 SF, half each: 25 SF
        found["members"][0]["original_dimensions"] = original and {"shape": "rectangle", "dimensions": original}
        with patch(MEASUREMENTS, side_effect=measurements(found=found)):
            first, second = admin_client.get(MEASUREMENT_URL).json()["data"]["members"]
        assert (first["drift_pct"], first["drift_warning"]) == (drift, warns)
        assert (second["original_area_sf"], second["drift_pct"], second["drift_warning"]) == (None, None, False)

    def test_an_unknown_one_is_404_and_an_inspector_403(self, admin_client):
        with patch(MEASUREMENTS, side_effect=measurements(found=[None])):
            assert admin_client.get(MEASUREMENT_URL).status_code == 404
        with signed_in(MEMBER_ROW) as inspector, patch(PROJECTS, side_effect=roles("inspector")), \
                patch(MEASUREMENTS, side_effect=measurements()):
            assert inspector.get(MEASUREMENT_URL).status_code == 403


class TestUnbundle:
    def test_it_breaks_up_an_open_bundle(self, admin_client):
        with patch(MEASUREMENTS, side_effect=measurements()) as run:
            response = admin_client.delete(MEASUREMENT_URL)
        assert response.status_code == 204
        sql, params = next(call.args for call in run.call_args_list if "ub_retired AS" in call.args[0])
        assert params == (ADMIN_ID, BUNDLE_ID)

    @pytest.mark.parametrize("found, status, detail", [
        (measurement_row(bundled=False, surveyed_is_assessable=None, surveyed_thickness=None), 400, "Not a bundle"),
        (measurement_row(retired_at=NOW), 404, "Bundle is already retired"),
        (measurement_row(frozen=True, claimed_by_idr_number="Y15"), 409,
         "A member is claimed by IDR Y15: the bundle is frozen"),
    ], ids=["solo", "retired", "frozen"])
    def test_what_isnt_an_open_bundle_is_refused(self, admin_client, found, status, detail):
        with patch(MEASUREMENTS, side_effect=measurements(found=found)) as run:
            response = admin_client.delete(MEASUREMENT_URL)
        assert (response.status_code, response.json()["detail"]) == (status, detail)
        assert not any("ub_retired AS" in call.args[0] for call in run.call_args_list)

    def test_claimed_or_retired_meanwhile_is_answered_as_it_now_is(self, admin_client):
        frozen = measurement_row(frozen=True, claimed_by_idr_number="Y15")
        with patch(MEASUREMENTS, side_effect=measurements(found=[measurement_row(), frozen],
                                                          broken=[{"retired": 0, "members": 0, "fresh": 0, "edits": 0}])):
            response = admin_client.delete(MEASUREMENT_URL)
        assert (response.status_code, response.json()["detail"]) == (409, "A member is claimed by IDR Y15: the bundle is frozen")
        with patch(MEASUREMENTS, side_effect=measurements(found=[measurement_row(), measurement_row(retired_at=NOW)],
                                                          broken=[{"retired": 0, "members": 0, "fresh": 0, "edits": 0}])):
            assert admin_client.delete(MEASUREMENT_URL).status_code == 404

    def test_a_demo_user_is_refused(self, demo_client):
        with patch(MEASUREMENTS, side_effect=measurements(found=measurement_row(project_id="DEMO01"))) as run, \
                patch(PROJECTS, side_effect=roles()):
            assert demo_client.delete(MEASUREMENT_URL).status_code == 403
        assert not any("ub_retired AS" in call.args[0] for call in run.call_args_list)


class TestRemeasure:
    """PATCH /v1/measurements/{id} (Slice Y4a): mark a bundle re-measured, with a new outline or not."""

    def patch_call(self, run):
        """The update statement's parameters."""
        return next(call.args[1] for call in run.call_args_list if "me_new AS" in call.args[0])

    def test_mark_re_measured_clears_the_flag_and_keeps_the_outline(self, admin_client):
        found = [measurement_row(needs_remeasure=True), measurement_row()]
        with patch(MEASUREMENTS, side_effect=measurements(found=found)) as run:
            response = admin_client.patch(MEASUREMENT_URL, json={"needs_remeasure": False})
        assert (response.status_code, response.json()["message"]) == (200, "Bundle marked re-measured")
        assert response.json()["data"]["needs_remeasure"] is False
        assert self.patch_call(run) == (ADMIN_ID, BUNDLE_ID, None, None, None, None)

    def test_a_new_outline_is_the_re_measurement(self, admin_client):
        with patch(MEASUREMENTS, side_effect=measurements()) as run:
            response = admin_client.patch(MEASUREMENT_URL, json={"outer_dimensions": {
                "rectangles": [{"L": 12, "W": 5}, {"L": 2.5, "W": 3.3}]}})
        assert (response.status_code, response.json()["message"]) == (200, "Bundle re-measured")
        params = self.patch_call(run)
        assert params[2] == params[3] == "component_rectangles" and params[4].obj == {"rectangles": [{"L": 12.0, "W": 5.0}, {"L": 2.5, "W": 3.3}]}
        assert params[5] == Decimal("68.25")

    def test_the_statement_clears_needs_remeasure_and_logs_each_change(self, admin_client):
        with patch(MEASUREMENTS, side_effect=measurements()) as run:
            admin_client.patch(MEASUREMENT_URL, json={"needs_remeasure": False})
        sql = " ".join(next(call.args[0] for call in run.call_args_list if "me_new AS" in call.args[0]).split())
        assert "needs_remeasure = false" in sql and "fm.retired_at IS NULL" in sql
        assert ("(%s::text IS NULL OR (fm.outer_shape = %s::text AND NOT EXISTS (SELECT 1 FROM icid.flags c"
                in sql)  # a new outline: of its own shape, and not frozen
        assert "SET outer_dimensions" in sql
        assert "('outer_dimensions', me.outer_dimensions, n.outer_dimensions)" in sql and "'re-measured'" in sql

    @pytest.mark.parametrize("found, body, status, detail", [
        (measurement_row(bundled=False, surveyed_is_assessable=None, surveyed_thickness=None), {"needs_remeasure": False},
         400, "Not a bundle"),
        (measurement_row(retired_at=NOW), {"needs_remeasure": False}, 404, "Bundle is already retired"),
        (measurement_row(frozen=True, claimed_by_idr_number="Y15"), {"outer_dimensions": OUTLINE}, 409,
         "A member is claimed by IDR Y15: the bundle is frozen, its outline can't change"),
        (measurement_row(), {}, 400, "Send needs_remeasure: false, outer_dimensions, or both"),
    ], ids=["solo", "retired", "frozen-outline", "empty"])
    def test_what_cant_be_re_measured_is_refused(self, admin_client, found, body, status, detail):
        with patch(MEASUREMENTS, side_effect=measurements(found=found)) as run:
            response = admin_client.patch(MEASUREMENT_URL, json=body)
        assert (response.status_code, response.json()["detail"]) == (status, detail)
        assert not any("me_new AS" in call.args[0] for call in run.call_args_list)

    def test_a_frozen_bundle_can_still_be_marked_re_measured(self, admin_client):
        frozen = measurement_row(frozen=True, claimed_by_idr_number="Y15", needs_remeasure=True)
        with patch(MEASUREMENTS, side_effect=measurements(found=[frozen, {**frozen, "needs_remeasure": False}])):
            assert admin_client.patch(MEASUREMENT_URL, json={"needs_remeasure": False}).status_code == 200

    @pytest.mark.parametrize("body", [{"needs_remeasure": True}, {"outer_area": 5}, {"outer_dimensions": {"rectangles": []}}],
                             ids=["true", "other-field", "no-rectangles"])
    def test_a_malformed_body_is_422(self, admin_client, body):
        with patch(MEASUREMENTS, side_effect=measurements()):
            assert admin_client.patch(MEASUREMENT_URL, json=body).status_code == 422

    def test_retired_meanwhile_is_answered_as_it_now_is(self, admin_client):
        found = [measurement_row(), measurement_row(retired_at=NOW)]
        with patch(MEASUREMENTS, side_effect=measurements(found=found, updated=[])):
            assert admin_client.patch(MEASUREMENT_URL, json={"needs_remeasure": False}).status_code == 404

    def test_an_inspector_is_refused(self):
        with signed_in(MEMBER_ROW) as inspector, patch(PROJECTS, side_effect=roles("inspector")), \
                patch(MEASUREMENTS, side_effect=measurements()) as run:
            assert inspector.patch(MEASUREMENT_URL, json={"needs_remeasure": False}).status_code == 403
        assert not any("me_new AS" in call.args[0] for call in run.call_args_list)

    def test_the_creator_is_named(self, admin_client):
        with patch(MEASUREMENTS, side_effect=measurements(found=measurement_row(created_by_name="Reza Mousavian"))) as run:
            assert admin_client.get(MEASUREMENT_URL).json()["data"]["created_by_name"] == "Reza Mousavian"
        assert "AS created_by_name" in run.call_args.args[0]


def sides(count: int, **arcs) -> list[dict]:
    """The sides of an outline of so many points, those named (s0=20) arcs of that bulge."""
    return [{"from": n, "to": (n + 1) % count, "kind": "arc", "bulge": arcs[f"s{n}"]} if f"s{n}" in arcs
            else {"from": n, "to": (n + 1) % count, "kind": "line"} for n in range(count)]


# Round flags 1 and 2 at 16 px/ft: 160 x 80 px, so 10 x 5 ft
CORNERS = [{"x": 360, "y": 260}, {"x": 520, "y": 260}, {"x": 520, "y": 340}, {"x": 360, "y": 340}]
DRAWN = {"vertices": CORNERS, "segments": sides(4)}


class TestDrawnOutline:
    """Phase 2b: a bundle's outline drawn as a polygon with arcs."""

    def post(self, client, **changes):
        """Bundle flags 1 and 2 in the drawn outline; the response and the forming statement's parameters (None for none)."""
        body = {"flag_ids": [str(A["id"]), str(B["id"])], "outer_shape": "polygon_with_arcs", "outer_dimensions": DRAWN, **changes}
        page = body.pop("page", PAGE_ROW)
        body = {key: value for key, value in body.items() if value is not None}
        with patch(PAGES, return_value=[page]), patch(MEASUREMENTS, side_effect=measurements()) as run:
            response = client.post(URL, json=body)
        return response, next((call.args[1] for call in run.call_args_list if "bd_new AS" in call.args[0]), None)

    def test_it_bundles_with_the_polygons_own_area(self, admin_client):
        response, params = self.post(admin_client)
        assert response.status_code == 201, response.text
        assert params[6] == "polygon_with_arcs" and params[8] == Decimal("50.00")
        assert params[7].obj == {"vertices": [{"x": float(p["x"]), "y": float(p["y"])} for p in CORNERS],
                                 "segments": sides(4)}

    def test_an_arc_adds_its_segment_and_points_are_kept_to_4_places(self, admin_client):
        outline = {"vertices": [{"x": 360.00004, "y": 260}, *CORNERS[1:]], "segments": sides(4, s0=16)}
        _, params = self.post(admin_client, outer_dimensions=outline)
        assert params[8] == Decimal("56.72")  # 50 + 0.6720 x 1 x 10
        assert params[7].obj["vertices"][0] == {"x": 360.0, "y": 260.0}
        assert params[7].obj["segments"][0] == {"from": 0, "to": 1, "kind": "arc", "bulge": 16.0}

    @pytest.mark.parametrize("changes", [
        {"outer_shape": None},  # rectangles unless it says otherwise
        {"outer_dimensions": OUTLINE},
        {"outer_dimensions": {**OUTLINE, **DRAWN}},
        {"outer_shape": "component_rectangles", "outer_dimensions": {**OUTLINE, **DRAWN}},
        {"outer_shape": "polygon"},
        {"outer_dimensions": {"vertices": CORNERS}},
        {"outer_dimensions": {"vertices": CORNERS, "segments": [{**side, "kind": "curve"} for side in sides(4)]}},
    ], ids=["unnamed", "named-but-rectangles", "both", "both-as-rectangles", "unknown-shape", "no-sides", "unknown-kind"])
    def test_a_body_of_another_kind_is_422(self, admin_client, changes):
        response, params = self.post(admin_client, **changes)
        assert response.status_code == 422 and params is None

    def test_a_shape_that_isnt_simple_is_422_naming_why(self, admin_client):
        crossed = {"vertices": [CORNERS[0], CORNERS[2], CORNERS[1], {"x": 360, "y": 300}], "segments": sides(4)}
        response, params = self.post(admin_client, outer_dimensions=crossed)
        assert response.status_code == 422 and params is None
        assert response.json()["detail"].endswith("meet: an outline can't cross itself")

    def test_a_shape_too_large_for_the_column_is_422(self, admin_client):
        huge = {"vertices": [{"x": 0, "y": 0}, {"x": 1e9, "y": 0}, {"x": 1e9, "y": 1e9}], "segments": sides(3)}
        assert self.post(admin_client, outer_dimensions=huge)[0].status_code == 422

    def test_a_page_without_a_scale_is_400(self, admin_client):
        response, _ = self.post(admin_client, page={**PAGE_ROW, "scale_px_per_ft": None})
        assert (response.status_code, response.json()["detail"]) == (400, "Set the scale of PIR page 1 first")

    def change(self, client, body, page=PAGE_ROW, **row):
        """PATCH a drawn bundle; the response and the update statement's parameters (None for none)."""
        found = measurement_row(outer_shape="polygon_with_arcs", outer_dimensions=DRAWN, **row)
        with patch(PAGES, return_value=[page] if page else []), \
                patch(MEASUREMENTS, side_effect=measurements(found=found)) as run:
            response = client.patch(MEASUREMENT_URL, json=body)
        return response, next((call.args[1] for call in run.call_args_list if "me_new AS" in call.args[0]), None)

    def test_a_moved_corner_is_the_re_measurement(self, admin_client):
        moved = {"vertices": [CORNERS[0], CORNERS[1], {"x": 520, "y": 356}, {"x": 360, "y": 356}], "segments": sides(4)}
        response, params = self.change(admin_client, {"outer_dimensions": moved}, needs_remeasure=True)
        assert (response.status_code, response.json()["message"]) == (200, "Bundle re-measured")
        assert params[2] == params[3] == "polygon_with_arcs" and params[5] == Decimal("60.00")

    @pytest.mark.parametrize("body", [
        {"outer_dimensions": OUTLINE}, {"outer_shape": "component_rectangles", "outer_dimensions": OUTLINE},
        {"outer_shape": "component_rectangles", "outer_dimensions": DRAWN},
        {"outer_shape": "component_rectangles", "needs_remeasure": False},
    ], ids=["rectangles", "named-rectangles", "mismatch", "shape-alone"])
    def test_a_bundle_keeps_its_shape_422(self, admin_client, body):
        response, params = self.change(admin_client, body)
        assert response.status_code == 422 and params is None

    def test_nor_does_a_rectangle_bundle_become_a_polygon_422(self, admin_client):
        with patch(MEASUREMENTS, side_effect=measurements()) as run:
            response = admin_client.patch(MEASUREMENT_URL, json={"outer_dimensions": DRAWN})
        assert response.status_code == 422 and "keeps the kind of outline" in response.json()["detail"]
        assert not any("me_new AS" in call.args[0] for call in run.call_args_list)

    def test_a_frozen_one_keeps_its_outline_409(self, admin_client):
        response, params = self.change(admin_client, {"outer_dimensions": DRAWN}, frozen=True, claimed_by_idr_number="Y15")
        assert response.status_code == 409 and params is None

    def test_its_page_has_to_be_there_and_scaled(self, admin_client):
        assert self.change(admin_client, {"outer_dimensions": DRAWN}, page=None)[0].status_code == 409
        unscaled = {**PAGE_ROW, "scale_px_per_ft": None}
        assert self.change(admin_client, {"outer_dimensions": DRAWN}, page=unscaled)[0].status_code == 400

    def test_marking_it_re_measured_keeps_its_area(self, admin_client):
        response, params = self.change(admin_client, {"needs_remeasure": False}, needs_remeasure=True)
        assert response.status_code == 200 and params[2:] == (None, None, None, None)
