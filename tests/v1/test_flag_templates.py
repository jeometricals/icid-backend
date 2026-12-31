from datetime import datetime, timezone
from unittest.mock import patch
from uuid import UUID

import pytest

from api.queries.flag_templates import create_flag_template, list_flag_templates, update_flag_template
from api.services.flag_templates import TEMPLATE_FIELDS, TemplateError, clean_template_patch
from tests.conftest import ADMIN_USER_ROW, signed_in

# ---------------------------------------------------------------------------
# GET / POST /v1/projects/{project_id}/flag-templates, PATCH / DELETE /v1/flag-templates/{template_id} (Slice Bulk
# Measurement B). Mock rows are dicts, as run_query returns them.
# ---------------------------------------------------------------------------

QUERY = "api.queries.flag_templates.run_query"
PROJECTS = "api.queries.projects.run_query"
URL = "/v1/projects/HWS0023/flag-templates"
MEMBER_ID = UUID("b0000000-0000-4000-8000-000000000002")
OTHER_ID = UUID("b0000000-0000-4000-8000-000000000003")
TEMPLATE_ID = UUID("f0000000-0000-4000-8000-000000000001")
ONE_URL = f"/v1/flag-templates/{TEMPLATE_ID}"
NOW = datetime(2027, 1, 4, tzinfo=timezone.utc)
MEMBER_ROW = {**ADMIN_USER_ROW, "uuid": MEMBER_ID, "role": None}
PATCH = {"shape": "rectangle", "dimensions": {"L": 5, "W": 5}, "classification": "constructed_4",
         "surveyed_mark": "number_only", "surveyed_is_assessable": True, "surveyed_non_assessable_reason": None,
         "defect_codes": []}
MINE = {"template_id": TEMPLATE_ID, "project_id": None, "user_id": MEMBER_ID, "name": "Standard pilot", "patch": PATCH,
        "created_by": MEMBER_ID, "created_by_name": "Ada Li", "created_at": NOW, "updated_at": NOW, "deleted_at": None}
SHARED = {**MINE, "template_id": UUID("f0000000-0000-4000-8000-000000000002"), "project_id": "HWS0023", "user_id": None,
          "created_by": OTHER_ID}


def projects(*roles: str, exists: bool = True):
    """
    Answer the project lookups for a member holding some roles.
    Takes the roles (none: not on the project) and whether the project exists.
    Returns a run_query stand-in.
    """
    def run(sql: str, params: object = None) -> list:
        """
        Answer one project statement.
        Takes the SQL and its parameters.
        Returns the rows.
        """
        if "SELECT role" in sql:
            return [{"role": role} for role in roles]
        if "SELECT 1" in sql:
            return [{"?column?": 1}] if roles else []
        return [{"project_id": "HWS0023", "project_name": "P"}] if exists else []
    return run


class TestList:
    @pytest.mark.parametrize("roles, office", [(("inspector",), False), (("oe",), True), (("inspector", "re"), True)])
    def test_a_member_sees_their_own_and_the_shared_ones(self, roles, office):
        with signed_in(MEMBER_ROW) as client, patch(PROJECTS, side_effect=projects(*roles)), \
                patch(QUERY, return_value=[MINE, SHARED]) as run:
            response = client.get(URL)
        assert response.status_code == 200
        mine, shared = response.json()["data"]
        assert (mine["scope"], mine["can_edit"], mine["project_id"]) == ("user", True, None)
        assert (shared["scope"], shared["can_edit"], shared["project_id"]) == ("project", office, "HWS0023")
        assert mine["patch"] == PATCH and mine["created_by_name"] == "Ada Li"
        assert run.call_args.args[1] == (MEMBER_ID, "HWS0023")

    def test_someone_not_on_the_project_is_403_and_an_unknown_project_404(self):
        with signed_in(MEMBER_ROW) as client, patch(QUERY) as run:
            with patch(PROJECTS, side_effect=projects()):
                assert client.get(URL).status_code == 403
            with patch(PROJECTS, side_effect=projects("oe", exists=False)):
                assert client.get(URL).status_code == 404
        run.assert_not_called()

    def test_a_failed_read_is_500(self, admin_client):
        with patch(PROJECTS, side_effect=projects("oe")), patch(QUERY, return_value=None):
            assert admin_client.get(URL).status_code == 500

    def test_the_statement_reads_live_ones_own_first_then_by_name(self):
        with patch(QUERY, return_value=[]) as run:
            list_flag_templates("HWS0023", MEMBER_ID)
        sql = " ".join(run.call_args.args[0].split())
        assert "FROM icid.flag_templates t WHERE t.deleted_at IS NULL AND (t.user_id = %s OR t.project_id = %s)" in sql
        assert sql.endswith("ORDER BY (t.project_id IS NOT NULL), lower(t.name), t.template_id;")


class TestCreate:
    def test_an_inspector_saves_a_personal_one(self):
        with signed_in(MEMBER_ROW) as client, patch(PROJECTS, side_effect=projects("inspector")), \
                patch(QUERY, return_value=[MINE]) as run:
            response = client.post(URL, json={"scope": "user", "name": "  Standard pilot ", "patch": PATCH})
        assert response.status_code == 201 and response.json()["data"]["scope"] == "user"
        project, user, name, saved, by = run.call_args.args[1]
        assert (project, user, name, by) == (None, MEMBER_ID, "Standard pilot", MEMBER_ID)
        assert saved.obj == {**PATCH, "dimensions": {"L": 5.0, "W": 5.0}}
        assert "ON CONFLICT DO NOTHING" in run.call_args.args[0]

    def test_sharing_takes_an_oe_or_an_re(self):
        body = {"scope": "project", "name": "Standard", "patch": PATCH}
        with signed_in(MEMBER_ROW) as client, patch(QUERY, return_value=[SHARED]) as run:
            with patch(PROJECTS, side_effect=projects("inspector")):
                refused = client.post(URL, json=body)
            assert (refused.status_code, refused.json()["detail"]) == (403, "Role required: oe/re")
            run.assert_not_called()
            with patch(PROJECTS, side_effect=projects("oe")):
                assert client.post(URL, json=body).status_code == 201
        assert run.call_args.args[1][:2] == ("HWS0023", None)

    def test_a_taken_name_is_409(self, admin_client):
        with patch(PROJECTS, side_effect=projects("oe")), patch(QUERY, return_value=[]):
            response = admin_client.post(URL, json={"scope": "user", "name": "standard", "patch": PATCH})
        assert (response.status_code, response.json()["detail"]) == (
            409, "A template of this name already exists in this scope")

    @pytest.mark.parametrize("body, detail", [
        ({"name": "  "}, "name cannot be blank"),
        ({"name": "x" * 81}, "name cannot be longer than 80 characters"),
        ({"patch": {}}, "A template needs at least one field"),
        ({"patch": {**PATCH, "pay_item_id": None}}, "Field pay_item_id cannot be in a template"),
        ({"patch": {"is_assessable_override": True}}, "Field is_assessable_override cannot be in a template"),
    ])
    def test_what_is_refused_with_400(self, admin_client, body, detail):
        with patch(PROJECTS, side_effect=projects("oe")), patch(QUERY) as run:
            response = admin_client.post(URL, json={"scope": "user", "name": "A", "patch": PATCH, **body})
        assert (response.status_code, response.json()["detail"]) == (400, detail)
        run.assert_not_called()

    def test_a_demo_user_is_403(self, demo_client):
        with patch(PROJECTS, side_effect=projects("inspector")), patch(QUERY) as run:
            assert demo_client.post(URL, json={"scope": "user", "name": "A", "patch": PATCH}).status_code == 403
        run.assert_not_called()


class TestChange:
    @pytest.mark.parametrize("method", ["patch", "delete"])
    def test_a_personal_one_is_its_owners_alone_not_even_an_admins(self, admin_client, method):
        with patch(QUERY, return_value=[MINE]) as run:
            response = admin_client.request(method, ONE_URL, json={"name": "B"} if method == "patch" else None)
        assert (response.status_code, response.json()["detail"]) == (403, "Only its owner can change a personal template")
        assert run.call_count == 1

    @pytest.mark.parametrize("method", ["patch", "delete"])
    def test_a_shared_one_takes_an_oe_or_an_re(self, method):
        body = {"name": "B"} if method == "patch" else None
        with signed_in(MEMBER_ROW) as client, patch(QUERY, return_value=[SHARED]):
            with patch(PROJECTS, side_effect=projects("inspector")):
                assert client.request(method, ONE_URL, json=body).status_code == 403
            with patch(PROJECTS, side_effect=projects("re")):
                assert client.request(method, ONE_URL, json=body).status_code == (200 if method == "patch" else 204)

    def test_an_admin_changes_a_shared_one(self, admin_client):
        with patch(QUERY, return_value=[SHARED]):
            assert admin_client.patch(ONE_URL, json={"name": "B"}).status_code == 200
            assert admin_client.delete(ONE_URL).status_code == 204

    def test_a_rename_keeps_the_patch_and_a_new_patch_the_name(self):
        with signed_in(MEMBER_ROW) as client, patch(QUERY, side_effect=[[MINE], [MINE], [MINE], [MINE]]) as run:
            client.patch(ONE_URL, json={"name": " Mine "})
            renamed = run.call_args.args[1]
            client.patch(ONE_URL, json={"patch": {"surveyed_thickness": "7in"}})
            repatched = run.call_args.args[1]
        assert (renamed[0], renamed[1].obj, renamed[2]) == ("Mine", PATCH, TEMPLATE_ID)
        assert (repatched[0], repatched[1].obj) == ("Standard pilot", {"surveyed_thickness": "7in"})

    def test_a_taken_name_is_409_one_gone_404_and_nothing_sent_400(self):
        with signed_in(MEMBER_ROW) as client:
            with patch(QUERY, side_effect=[[MINE], [], [MINE]]):
                assert client.patch(ONE_URL, json={"name": "B"}).status_code == 409
            with patch(QUERY, side_effect=[[MINE], [], []]):
                assert client.patch(ONE_URL, json={"name": "B"}).status_code == 404
            with patch(QUERY, return_value=[]):
                assert client.patch(ONE_URL, json={"name": "B"}).status_code == 404
                assert client.delete(ONE_URL).status_code == 404
            with patch(QUERY, return_value=[MINE]):
                assert client.patch(ONE_URL, json={}).status_code == 400

    def test_a_delete_is_soft_and_a_demo_user_is_403(self, demo_client):
        with patch(QUERY, return_value=[MINE]) as run:
            assert demo_client.delete(ONE_URL).status_code == 403
        run.assert_not_called()
        with signed_in(MEMBER_ROW) as client, patch(QUERY, return_value=[MINE]) as run:
            assert client.delete(ONE_URL).status_code == 204
        assert "SET deleted_at = now(), deleted_by = %s" in run.call_args.args[0]
        assert run.call_args.args[1] == (MEMBER_ID, TEMPLATE_ID)

    def test_the_update_checks_the_name_in_its_own_scope(self):
        with patch(QUERY, return_value=[]) as run:
            assert update_flag_template(TEMPLATE_ID, "B", PATCH) is None
        assert "(other.project_id, other.user_id) IS NOT DISTINCT FROM (ft.project_id, ft.user_id)" in run.call_args.args[0]


class TestPatchRules:
    def test_every_allowed_field_is_kept_as_parsed(self):
        cleaned = clean_template_patch({**PATCH, "surveyed_thickness": "4in", "defect_codes": ["3", "1", "3"]})
        assert set(cleaned) == set(TEMPLATE_FIELDS)
        assert cleaned["defect_codes"] == ["1", "3"] and cleaned["dimensions"] == {"L": 5.0, "W": 5.0}

    def test_an_assessable_one_clears_the_reason_so_it_applies_to_any_flag(self):
        assert clean_template_patch({"surveyed_is_assessable": True}) == {
            "surveyed_is_assessable": True, "surveyed_non_assessable_reason": None}

    def test_an_existing_one_is_stored_as_forced(self):
        assert clean_template_patch({"classification": "existing", "surveyed_is_assessable": True}) == {
            "classification": "existing", "surveyed_is_assessable": False,
            "surveyed_non_assessable_reason": "existing_sidewalk"}

    @pytest.mark.parametrize("bad, words", [
        ({"shape": "rectangle"}, "go together"),
        ({"dimensions": {"L": 5, "W": 5}}, "go together"),
        ({"shape": "corner_quadrant", "dimensions": {"H": 2, "C": 8.49, "R1": 6, "R2": 6, "A": 0, "B": 0}}, "corner quadrant"),
        ({"shape": "rectangle", "dimensions": {"L": 0, "W": 5}}, "greater than 0"),
        ({"surveyed_mark": "none"}, "added in the field"),
        ({"surveyed_thickness": "5in"}, "surveyed_thickness"),
        ({"surveyed_thickness": None}, "cannot be empty"),
        ({"surveyed_is_assessable": False}, "needs a surveyed_non_assessable_reason"),
        ({"surveyed_non_assessable_reason": "tree"}, "has no surveyed_non_assessable_reason"),
        ({"display_order": 3}, "Field display_order cannot be in a template"),
    ])
    def test_what_cant_be_a_template(self, bad, words):
        with pytest.raises(TemplateError, match=words):
            clean_template_patch(bad)

    def test_a_template_is_personal_or_shared_as_it_is_saved(self):
        with patch(QUERY, return_value=[MINE]) as run:
            create_flag_template(None, MEMBER_ID, "A", PATCH, MEMBER_ID)
        assert run.call_args.args[1][:3] == (None, MEMBER_ID, "A")
