import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import bcrypt
import jwt
import pytest
from fastapi import HTTPException

from api.core.config import JWT_ALGORITHM, JWT_EXPIRY_SECONDS, JWT_SECRET_KEY
from api.queries.report_attachments import list_storage_paths_for_demo_user
from api.queries.users import (
    create_demo_user, delete_demo_user_rows, get_user_by_email, get_user_by_uuid, get_user_for_auth,
)
from api.schemas.auth import UserOut
from api.queries.projects import get_user_roles_on_project
from api.services.auth import (
    PROJECT_ROLES, AuthProvider, DemoUnavailableError, LocalAuthProvider, auth_provider, current_admin, current_user,
    optional_user, require_full_user, require_project_role, stage_reviewer,
)
from api.services.demo import delete_demo_user_cascade
from tests.conftest import ADMIN_USER_ROW, DEMO_USER_ROW

# ---------------------------------------------------------------------------
# Mock data — dict rows, as run_query returns them under dict_row.
# Keys match the SELECTs in api/queries/users.py (get_user_for_auth adds password_hash).
# ---------------------------------------------------------------------------

PASSWORD = "correct horse"
# The seeded admin, as stored: the email keeps the case it was entered with
REZA_ROW = {"uuid": UUID("b0000000-0000-4000-8000-000000000002"), "email": "reza@icid.local", "first_name": "Reza",
            "last_name": None, "client_id": "C00001", "role": "admin", "is_demo": False}
REZA_AUTH_ROW = {**REZA_ROW, "password_hash": bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(4)).decode()}
REZA_OUT = {"uuid": str(REZA_ROW["uuid"]), "email": "reza@icid.local", "first_name": "Reza", "last_name": None,
            "role": "admin", "is_demo": False, "has_signature": False, "signature_set_at": None}
INSPECTOR_ROW = {**REZA_ROW, "uuid": UUID("c0000000-0000-4000-8000-000000000003"), "email": "KhanG@magnoleng.pc",
                 "role": None}
QUERY = "api.queries.users.run_query"


def token(sub: object = REZA_ROW["uuid"], expires_in: int = 60, key: str = JWT_SECRET_KEY, **claims) -> str:
    """
    Sign a token by hand.
    Takes its subject, seconds until it expires (negative: already expired), the signing key and extra claims
    (None drops a claim).
    Returns the encoded JWT.
    """
    now = datetime.now(timezone.utc)
    payload = {"sub": None if sub is None else str(sub), "iat": now, "exp": now + timedelta(seconds=expires_in),
               **claims}
    return jwt.encode({k: v for k, v in payload.items() if v is not None}, key, algorithm=JWT_ALGORITHM)


def bearer(value: str) -> dict:
    """
    Build an Authorization header.
    Takes the token.
    Returns the headers dict.
    """
    return {"Authorization": f"Bearer {value}"}


# ---------------------------------------------------------------------------
# POST /v1/auth/login
# ---------------------------------------------------------------------------

class TestLogin:
    def test_correct_credentials_return_a_token_and_the_user(self, client):
        with patch(QUERY, return_value=[REZA_AUTH_ROW]):
            response = client.post("/v1/auth/login", json={"email": "reza@icid.local", "password": PASSWORD})
        assert response.status_code == 200
        body = response.json()
        assert body["token_type"] == "bearer" and body["expires_in"] == JWT_EXPIRY_SECONDS == 86400
        assert body["user"] == REZA_OUT
        claims = jwt.decode(body["access_token"], JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        assert claims["sub"] == str(REZA_ROW["uuid"])
        assert claims["exp"] - claims["iat"] == JWT_EXPIRY_SECONDS

    def test_the_response_never_carries_the_password_hash(self, client):
        with patch(QUERY, return_value=[REZA_AUTH_ROW]):
            response = client.post("/v1/auth/login", json={"email": "reza@icid.local", "password": PASSWORD})
        assert "password_hash" not in response.text and REZA_AUTH_ROW["password_hash"] not in response.text
        assert "client_id" not in response.json()["user"]

    def test_the_email_is_matched_without_regard_to_case(self, client):
        with patch(QUERY, return_value=[REZA_AUTH_ROW]) as run:
            response = client.post("/v1/auth/login", json={"email": " Reza@ICID.local ", "password": PASSWORD})
        assert response.status_code == 200
        sql, params = run.call_args.args
        assert "WHERE lower(u.email) = %s" in sql and params == ("reza@icid.local",)
        assert response.json()["user"]["email"] == "reza@icid.local"  # as stored

    def test_a_wrong_password_is_refused_without_a_token(self, client):
        with patch(QUERY, return_value=[REZA_AUTH_ROW]):
            response = client.post("/v1/auth/login", json={"email": "reza@icid.local", "password": "wrong horse"})
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid email or password"}

    def test_an_unknown_email_is_refused_the_same_way(self, client):
        with patch(QUERY, return_value=[]):
            response = client.post("/v1/auth/login", json={"email": "nobody@icid.local", "password": PASSWORD})
        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid email or password"}

    def test_an_unknown_email_still_costs_a_password_check(self, client):
        with patch(QUERY, return_value=[]), patch("api.services.auth.bcrypt.checkpw", return_value=False) as check:
            client.post("/v1/auth/login", json={"email": "nobody@icid.local", "password": PASSWORD})
        check.assert_called_once()  # so timing doesn't tell an unknown email from a wrong password

    def test_a_user_without_a_password_cant_sign_in(self, client):
        # the legacy demo user: no hash, and no password may match the stand-in hash either
        with patch(QUERY, return_value=[{**REZA_ROW, "password_hash": None}]), \
                patch("api.services.auth.bcrypt.checkpw", return_value=True):
            response = client.post("/v1/auth/login", json={"email": "reza@icid.local", "password": PASSWORD})
        assert response.status_code == 401

    def test_a_password_bcrypt_wont_take_is_refused_not_an_error(self, client):
        with patch(QUERY, return_value=[REZA_AUTH_ROW]):
            response = client.post("/v1/auth/login", json={"email": "reza@icid.local", "password": "x" * 100})
        assert response.status_code == 401

    def test_an_unreadable_stored_hash_is_refused_not_an_error(self, client):
        with patch(QUERY, return_value=[{**REZA_ROW, "password_hash": "not-a-bcrypt-hash"}]):
            response = client.post("/v1/auth/login", json={"email": "reza@icid.local", "password": PASSWORD})
        assert response.status_code == 401

    def test_a_short_password_fails_validation(self, client):
        with patch(QUERY) as run:
            response = client.post("/v1/auth/login", json={"email": "reza@icid.local", "password": "12345"})
        assert response.status_code == 422
        run.assert_not_called()

    def test_a_missing_field_fails_validation(self, client):
        assert client.post("/v1/auth/login", json={"email": "reza@icid.local"}).status_code == 422
        assert client.post("/v1/auth/login", json={"password": PASSWORD}).status_code == 422


# ---------------------------------------------------------------------------
# GET /v1/auth/me
# ---------------------------------------------------------------------------

class TestMe:
    def test_a_valid_token_returns_its_user(self, client):
        with patch(QUERY, return_value=[REZA_ROW]) as run:
            response = client.get("/v1/auth/me", headers=bearer(token()))
        assert response.status_code == 200 and response.json() == REZA_OUT
        sql, params = run.call_args.args
        assert "WHERE u.uuid = %s" in sql and params == (REZA_ROW["uuid"],)

    def test_a_token_from_login_works(self, client):
        with patch(QUERY, return_value=[REZA_AUTH_ROW]):
            issued = client.post("/v1/auth/login", json={"email": "reza@icid.local", "password": PASSWORD}).json()
        with patch(QUERY, return_value=[REZA_ROW]):
            response = client.get("/v1/auth/me", headers=bearer(issued["access_token"]))
        assert response.json() == issued["user"]

    def test_no_header_is_not_authenticated(self, client):
        response = client.get("/v1/auth/me")
        assert response.status_code == 401 and response.json() == {"detail": "Not authenticated"}
        assert response.headers["www-authenticate"] == "Bearer"

    def test_a_header_that_isnt_a_bearer_token_is_not_authenticated(self, client):
        for value in ("Basic cmV6YTpwdw==", token(), "bearer " + token()):
            response = client.get("/v1/auth/me", headers={"Authorization": value})
            assert response.status_code == 401 and response.json() == {"detail": "Not authenticated"}

    def test_garbage_is_an_invalid_token(self, client):
        response = client.get("/v1/auth/me", headers=bearer("garbage"))
        assert response.status_code == 401 and response.json() == {"detail": "Invalid token"}

    def test_an_expired_token_says_so(self, client):
        with patch(QUERY) as run:
            response = client.get("/v1/auth/me", headers=bearer(token(expires_in=-60)))
        assert response.status_code == 401 and response.json() == {"detail": "Token expired"}
        run.assert_not_called()

    @pytest.mark.parametrize("fault", [
        {"key": "another-key-entirely-not-the-apps-own"},  # signed by someone else
        {"sub": "not-a-uuid"},
        {"sub": None},
        {"exp": None},  # never expires: refused
    ])
    def test_a_token_that_doesnt_check_out_is_invalid(self, client, fault):
        with patch(QUERY) as run:
            response = client.get("/v1/auth/me", headers=bearer(token(**fault)))
        assert response.status_code == 401 and response.json() == {"detail": "Invalid token"}
        run.assert_not_called()

    def test_an_unsigned_token_is_invalid(self, client):
        unsigned = jwt.encode({"sub": str(REZA_ROW["uuid"]), "exp": datetime.now(timezone.utc) + timedelta(60)},
                              None, algorithm="none")
        response = client.get("/v1/auth/me", headers=bearer(unsigned))
        assert response.status_code == 401 and response.json() == {"detail": "Invalid token"}

    def test_a_token_for_a_user_who_is_gone_is_invalid(self, client):
        with patch(QUERY, return_value=[]):
            response = client.get("/v1/auth/me", headers=bearer(token()))
        assert response.status_code == 401 and response.json() == {"detail": "Invalid token"}


# ---------------------------------------------------------------------------
# POST /v1/auth/logout
# ---------------------------------------------------------------------------

class TestLogout:
    def test_returns_204_signed_in_or_not_and_deletes_nothing(self, client):
        for headers in ({}, bearer(token()), bearer("garbage"), bearer(token(expires_in=-60)),
                        {"Authorization": "Basic cmV6YTpwdw=="}):
            with patch(QUERY, return_value=[REZA_ROW]), patch("api.v1.auth.delete_demo_user_cascade") as delete:
                response = client.post("/v1/auth/logout", headers=headers)
            assert response.status_code == 204 and response.content == b""
            delete.assert_not_called()

    def test_a_non_demo_user_runs_no_delete_statement(self, client):
        with patch(QUERY, return_value=[REZA_ROW]) as users, \
                patch("api.queries.report_attachments.run_query") as attachments:
            assert client.post("/v1/auth/logout", headers=bearer(token())).status_code == 204
        assert users.call_count == 1 and "SELECT" in users.call_args.args[0]  # the token's user lookup, nothing else
        assert "DELETE" not in users.call_args.args[0]
        attachments.assert_not_called()

    def test_a_demo_user_is_deleted_with_everything_of_theirs(self, client):
        demo = bearer(token(DEMO_USER_ROW["uuid"]))
        paths = [{"storage_path": "r1/a_photo.jpg"}, {"storage_path": "r2/b_ticket.pdf"}]
        with patch(QUERY, side_effect=[[DEMO_USER_ROW], [{"uuid": DEMO_USER_ROW["uuid"]}]]) as users, \
                patch("api.queries.report_attachments.run_query", return_value=paths) as attachments, \
                patch("api.services.attachments.remove_files") as remove:
            response = client.post("/v1/auth/logout", headers=demo)
        assert response.status_code == 204 and response.content == b""
        # the files' paths are read and the files removed before the rows go
        assert attachments.call_args.args[1] == (DEMO_USER_ROW["uuid"],)
        assert [call.args[0] for call in remove.call_args_list] == [["r1/a_photo.jpg"], ["r2/b_ticket.pdf"]]
        sql, params = users.call_args.args
        assert params == (DEMO_USER_ROW["uuid"],)
        assert deleted_tables(sql) == CASCADE_ORDER

    def test_a_demo_users_delete_failing_still_signs_them_out(self, client, caplog):
        demo = bearer(token(DEMO_USER_ROW["uuid"]))
        with patch(QUERY, return_value=[DEMO_USER_ROW]), \
                patch("api.v1.auth.delete_demo_user_cascade", side_effect=RuntimeError("db down")) as delete:
            response = client.post("/v1/auth/logout", headers=demo)
        assert response.status_code == 204
        delete.assert_called_once_with(DEMO_USER_ROW["uuid"])
        assert "Could not delete demo user" in caplog.text

    def test_the_user_lookup_failing_still_returns_204(self, client):
        with patch(QUERY, side_effect=RuntimeError("db down")), patch("api.v1.auth.delete_demo_user_cascade") as delete:
            response = client.post("/v1/auth/logout", headers=bearer(token()))
        assert response.status_code == 204
        delete.assert_not_called()


# ---------------------------------------------------------------------------
# The dependencies, the provider and the fixtures H2+ reuse
# ---------------------------------------------------------------------------

class TestCurrentAdmin:
    def test_an_admin_passes(self):
        admin = UserOut.model_validate(REZA_ROW)
        assert current_admin(admin) is admin

    @pytest.mark.parametrize("role", [None, "inspector", "Admin", ""])
    def test_anyone_else_is_forbidden(self, role):
        with pytest.raises(HTTPException) as raised:
            current_admin(UserOut.model_validate({**INSPECTOR_ROW, "role": role}))
        assert (raised.value.status_code, raised.value.detail) == (403, "Admin access required")

    def test_it_reads_the_user_from_current_user(self):
        with patch(QUERY, return_value=[INSPECTOR_ROW]):
            user = current_user(f"Bearer {token(INSPECTOR_ROW['uuid'])}")
        assert user.email == "KhanG@magnoleng.pc" and user.role is None


# ---------------------------------------------------------------------------
# require_project_role: the roles a user holds on an IDR's project
# ---------------------------------------------------------------------------

ROLE_IDR_ID = UUID("e0000000-0000-4000-8000-000000000005")
ROLE_IDR_ROW = {"idr_id": ROLE_IDR_ID, "project_id": "HWS0023", "reporter_uuid": INSPECTOR_ROW["uuid"]}
IDRS_QUERY = "api.queries.idrs.run_query"
PROJECTS_QUERY = "api.queries.projects.run_query"


def role_rows(*roles: str) -> list[dict]:
    """
    Build the rows get_user_roles_on_project reads.
    Takes the roles the user holds on the project.
    Returns one {"role": ...} dict per role.
    """
    return [{"role": role} for role in roles]


class TestRequireProjectRole:
    def check(self, allowed: tuple, held: tuple, user_row: dict = INSPECTOR_ROW) -> UserOut:
        """
        Run the dependency for a user holding some roles on the IDR's project.
        Takes the roles the route allows, the roles the user holds and the user's row.
        Returns what the dependency returns (the user), or raises its HTTPException.
        """
        with patch(IDRS_QUERY, return_value=[ROLE_IDR_ROW]), patch(PROJECTS_QUERY, return_value=role_rows(*held)):
            return require_project_role(*allowed)(ROLE_IDR_ID, UserOut.model_validate(user_row))

    @pytest.mark.parametrize("allowed,held", [
        (("oe",), ("oe",)), (("oe", "re"), ("re",)), (("oe", "re"), ("inspector", "oe")),
        (("re",), ("inspector", "oe", "re")), (("inspector",), ("inspector",)),
    ])
    def test_a_user_holding_one_of_the_roles_passes(self, allowed, held):
        assert self.check(allowed, held) == UserOut.model_validate(INSPECTOR_ROW)

    @pytest.mark.parametrize("allowed,held", [
        (("oe", "re"), ("inspector",)), (("re",), ("inspector", "oe")), (("oe",), ()), (("inspector",), ("oe",)),
    ])
    def test_a_user_holding_none_of_them_is_forbidden(self, allowed, held):
        with pytest.raises(HTTPException) as raised:
            self.check(allowed, held)
        assert (raised.value.status_code, raised.value.detail) == (403, "Role required: " + "/".join(allowed))

    def test_adding_a_role_is_what_lets_an_inspector_in(self):
        with pytest.raises(HTTPException):
            self.check(("oe", "re"), ("inspector",))
        assert self.check(("oe", "re"), ("inspector", "oe")).uuid == INSPECTOR_ROW["uuid"]

    def test_the_roles_are_read_for_the_idrs_project(self):
        with patch(IDRS_QUERY, return_value=[ROLE_IDR_ROW]) as idrs, \
                patch(PROJECTS_QUERY, return_value=role_rows("re")) as projects:
            require_project_role("re")(ROLE_IDR_ID, UserOut.model_validate(INSPECTOR_ROW))
        assert idrs.call_args.args[1] == (ROLE_IDR_ID,)
        sql, params = projects.call_args.args
        assert "SELECT role" in sql and "FROM icid.project_users" in sql
        assert params == (INSPECTOR_ROW["uuid"], "HWS0023")

    def test_an_admin_passes_without_a_lookup(self):
        admin = UserOut.model_validate(REZA_ROW)
        with patch(IDRS_QUERY) as idrs, patch(PROJECTS_QUERY) as projects:
            assert require_project_role("re")(ROLE_IDR_ID, admin) is admin
        idrs.assert_not_called()
        projects.assert_not_called()

    def test_a_demo_user_is_only_ever_an_inspector(self):
        with pytest.raises(HTTPException) as raised:
            self.check(("oe", "re"), ("inspector",), DEMO_USER_ROW)
        assert raised.value.status_code == 403

    def test_an_idr_that_doesnt_exist_is_404(self):
        with patch(IDRS_QUERY, return_value=[]), patch(PROJECTS_QUERY) as projects:
            with pytest.raises(HTTPException) as raised:
                require_project_role("oe")(ROLE_IDR_ID, UserOut.model_validate(INSPECTOR_ROW))
        assert (raised.value.status_code, raised.value.detail) == (404, "IDR not found")
        projects.assert_not_called()

    def test_a_failed_role_lookup_lets_no_one_in(self):
        with patch(IDRS_QUERY, return_value=[ROLE_IDR_ROW]), patch(PROJECTS_QUERY, return_value=None):
            assert get_user_roles_on_project(INSPECTOR_ROW["uuid"], "HWS0023") == set()
            with pytest.raises(HTTPException) as raised:
                require_project_role("oe")(ROLE_IDR_ID, UserOut.model_validate(INSPECTOR_ROW))
        assert raised.value.status_code == 403

    @pytest.mark.parametrize("roles", [(), ("OE",), ("admin",), ("oe", "reviewer")])
    def test_only_the_known_roles_can_be_asked_for(self, roles):
        with pytest.raises(ValueError, match="Project roles are inspector, oe, re"):
            require_project_role(*roles)
        assert PROJECT_ROLES == ("inspector", "oe", "re")

    def test_it_works_as_a_route_dependency(self):
        from fastapi import Depends, FastAPI
        from starlette.testclient import TestClient

        app = FastAPI()

        @app.post("/idrs/{idr_id}/approve")
        def approve(user: UserOut = Depends(require_project_role("oe", "re"))) -> dict:
            """
            A stand-in review route.
            Takes the user the dependency lets through.
            Returns their email.
            """
            return {"email": user.email}

        headers = bearer(token(INSPECTOR_ROW["uuid"]))
        with TestClient(app) as test_client, patch(QUERY, return_value=[INSPECTOR_ROW]), \
                patch(IDRS_QUERY, return_value=[ROLE_IDR_ROW]):
            with patch(PROJECTS_QUERY, return_value=role_rows("inspector")):
                refused = test_client.post(f"/idrs/{ROLE_IDR_ID}/approve", headers=headers)
            with patch(PROJECTS_QUERY, return_value=role_rows("inspector", "oe")):
                allowed = test_client.post(f"/idrs/{ROLE_IDR_ID}/approve", headers=headers)
            assert test_client.post(f"/idrs/{ROLE_IDR_ID}/approve").status_code == 401
            assert test_client.post("/idrs/not-a-uuid/approve", headers=headers).status_code == 422
        assert (refused.status_code, refused.json()) == (403, {"detail": "Role required: oe/re"})
        assert (allowed.status_code, allowed.json()) == (200, {"email": "KhanG@magnoleng.pc"})


# ---------------------------------------------------------------------------
# stage_reviewer: the one reviewer who accepted an IDR at the stage it is in
# ---------------------------------------------------------------------------

OTHER_REVIEWER = UUID("f0000000-0000-4000-8000-000000000007")


class TestStageReviewer:
    me = INSPECTOR_ROW["uuid"]

    def check(self, idr: dict, held: tuple = ("oe", "re"), user_row: dict = INSPECTOR_ROW) -> UserOut:
        """
        Run the dependency for a user against an IDR.
        Takes the IDR's fields over ROLE_IDR_ROW, the roles the user holds on its project and the user's row.
        Returns what the dependency returns (the user), or raises its HTTPException.
        """
        row = {**ROLE_IDR_ROW, "stage1_reviewer_uuid": None, "re_reviewer_uuid": None, "deleted_at": None, **idr}
        with patch(IDRS_QUERY, return_value=[row]), patch(PROJECTS_QUERY, return_value=role_rows(*held)):
            return stage_reviewer(ROLE_IDR_ID, UserOut.model_validate(user_row))

    def refused(self, idr: dict, **kwargs) -> tuple:
        """
        Run the dependency expecting a refusal.
        Takes what check takes.
        Returns (status code, detail).
        """
        with pytest.raises(HTTPException) as raised:
            self.check(idr, **kwargs)
        return raised.value.status_code, raised.value.detail

    def test_the_stage_one_reviewer_passes_in_stage_one_review(self):
        for held in (("oe",), ("re",), ("inspector", "oe")):
            user = self.check({"status": "stage1_review", "stage1_reviewer_uuid": self.me}, held=held)
            assert user.uuid == self.me

    def test_the_re_reviewer_passes_in_stage_two_review(self):
        idr = {"status": "stage2_review", "stage1_reviewer_uuid": OTHER_REVIEWER, "re_reviewer_uuid": self.me}
        assert self.check(idr, held=("re",)).uuid == self.me

    def test_holding_the_role_is_not_enough(self):
        # unlike require_project_role: another OE or RE on the project is refused
        for idr in ({"status": "stage1_review", "stage1_reviewer_uuid": OTHER_REVIEWER},
                    {"status": "stage2_review", "re_reviewer_uuid": OTHER_REVIEWER},
                    {"status": "stage2_review", "re_reviewer_uuid": None}):
            assert self.refused(idr) == (403, "Only the reviewer who accepted this IDR can edit it")

    def test_each_stage_looks_at_its_own_reviewer(self):
        # the Stage 1 reviewer can't edit once the IDR is with the RE, nor the RE reviewer of an IDR sent back to Stage 1
        assert self.refused({"status": "stage2_review", "stage1_reviewer_uuid": self.me, "re_reviewer_uuid": OTHER_REVIEWER})[0] == 403
        assert self.refused({"status": "stage1_review", "stage1_reviewer_uuid": OTHER_REVIEWER, "re_reviewer_uuid": self.me})[0] == 403

    def test_a_reviewer_who_lost_the_role_is_refused(self):
        assert self.refused({"status": "stage1_review", "stage1_reviewer_uuid": self.me}, held=("inspector",))[0] == 403
        assert self.refused({"status": "stage1_review", "stage1_reviewer_uuid": self.me}, held=())[0] == 403
        # Stage 2 is the RE's: an OE role doesn't carry over
        assert self.refused({"status": "stage2_review", "re_reviewer_uuid": self.me}, held=("oe",))[0] == 403

    @pytest.mark.parametrize("status", ["draft", "submitted", "approved", "deleted", "returned"])
    def test_an_idr_that_isnt_in_review_is_400_for_everyone(self, status):
        detail = "Only an IDR in review can be edited by a reviewer"
        mine = {"status": status, "stage1_reviewer_uuid": self.me, "re_reviewer_uuid": self.me}
        assert self.refused(mine) == (400, detail)
        assert self.refused(mine, user_row=REZA_ROW) == (400, detail)  # an admin too: there is no stage to edit in

    def test_a_deleted_idr_is_400_whatever_its_status_says(self):
        deleted = {"status": "stage1_review", "stage1_reviewer_uuid": self.me, "deleted_at": "2026-10-06T14:00:00Z"}
        assert self.refused(deleted)[0] == 400

    def test_an_admin_stands_in_for_the_reviewer_without_a_role_lookup(self):
        admin = UserOut.model_validate(REZA_ROW)
        for status in ("stage1_review", "stage2_review"):
            row = {**ROLE_IDR_ROW, "status": status, "stage1_reviewer_uuid": OTHER_REVIEWER,
                   "re_reviewer_uuid": OTHER_REVIEWER, "deleted_at": None}
            with patch(IDRS_QUERY, return_value=[row]), patch(PROJECTS_QUERY) as projects:
                assert stage_reviewer(ROLE_IDR_ID, admin) is admin
            projects.assert_not_called()

    def test_an_idr_that_doesnt_exist_is_404(self):
        with patch(IDRS_QUERY, return_value=[]), patch(PROJECTS_QUERY) as projects:
            with pytest.raises(HTTPException) as raised:
                stage_reviewer(ROLE_IDR_ID, UserOut.model_validate(INSPECTOR_ROW))
        assert (raised.value.status_code, raised.value.detail) == (404, "IDR not found")
        projects.assert_not_called()

    def test_a_demo_user_is_never_a_reviewer(self):
        assert self.refused({"status": "stage1_review", "stage1_reviewer_uuid": OTHER_REVIEWER},
                            held=("inspector",), user_row=DEMO_USER_ROW)[0] == 403

    def test_it_works_as_a_route_dependency(self):
        from fastapi import Depends, FastAPI
        from starlette.testclient import TestClient

        app = FastAPI()

        @app.patch("/idrs/{idr_id}/field")
        def edit(user: UserOut = Depends(stage_reviewer)) -> dict:
            """
            A stand-in edit route.
            Takes the user the dependency lets through.
            Returns their email.
            """
            return {"email": user.email}

        mine = {**ROLE_IDR_ROW, "status": "stage1_review", "stage1_reviewer_uuid": self.me, "re_reviewer_uuid": None,
                "deleted_at": None}
        headers = bearer(token(self.me))
        with TestClient(app) as test_client, patch(QUERY, return_value=[INSPECTOR_ROW]), \
                patch(PROJECTS_QUERY, return_value=role_rows("oe")):
            with patch(IDRS_QUERY, return_value=[mine]):
                allowed = test_client.patch(f"/idrs/{ROLE_IDR_ID}/field", headers=headers)
            with patch(IDRS_QUERY, return_value=[{**mine, "stage1_reviewer_uuid": OTHER_REVIEWER}]):
                refused = test_client.patch(f"/idrs/{ROLE_IDR_ID}/field", headers=headers)
            assert test_client.patch(f"/idrs/{ROLE_IDR_ID}/field").status_code == 401
        assert (allowed.status_code, allowed.json()) == (200, {"email": "KhanG@magnoleng.pc"})
        assert refused.status_code == 403


class TestProvider:
    def test_the_app_uses_the_local_provider_behind_the_interface(self):
        assert isinstance(auth_provider, LocalAuthProvider) and isinstance(auth_provider, AuthProvider)
        assert AuthProvider.__abstractmethods__ == {"verify_credentials", "issue_token", "create_demo_user"}
        with pytest.raises(TypeError):
            AuthProvider()  # abstract: a provider must supply both methods

    def test_verify_credentials_returns_the_user_or_none(self):
        with patch(QUERY, return_value=[REZA_AUTH_ROW]):
            assert auth_provider.verify_credentials("reza@icid.local", PASSWORD) == UserOut.model_validate(REZA_ROW)
            assert auth_provider.verify_credentials("reza@icid.local", "wrong horse") is None


class TestUserQueries:
    def test_only_the_auth_lookup_selects_the_password_hash(self):
        with patch(QUERY, return_value=[REZA_ROW]) as run:
            assert get_user_by_email("Reza@ICID.local") == REZA_ROW
            assert get_user_by_uuid(REZA_ROW["uuid"]) == REZA_ROW
        for call in run.call_args_list:
            assert "password_hash" not in call.args[0] and "FROM icid.users u" in call.args[0]
        assert run.call_args_list[0].args[1] == ("reza@icid.local",)
        with patch(QUERY, return_value=[REZA_AUTH_ROW]) as run:
            assert get_user_for_auth("reza@icid.local") == REZA_AUTH_ROW
        assert "u.password_hash" in run.call_args.args[0] and "u.is_demo," in run.call_args.args[0]

    def test_no_match_is_none(self):
        with patch(QUERY, return_value=[]):
            assert (get_user_by_email("x@y.z"), get_user_for_auth("x@y.z"), get_user_by_uuid(REZA_ROW["uuid"])) == (
                None, None, None)


class TestFixtures:
    def test_admin_token_names_the_test_admin(self, admin_token):
        claims = jwt.decode(admin_token, JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        assert claims["sub"] == str(ADMIN_USER_ROW["uuid"])

    def test_admin_client_is_signed_in_as_an_admin(self, admin_client):
        response = admin_client.get("/v1/auth/me")
        assert response.status_code == 200
        assert (response.json()["email"], response.json()["role"]) == ("admin@icid.local", "admin")


# ---------------------------------------------------------------------------
# Every /v1 route needs a signed-in user, except signing in and out
# ---------------------------------------------------------------------------

PUBLIC_ROUTES = {("POST", "/v1/auth/login"), ("POST", "/v1/auth/logout"), ("POST", "/v1/auth/demo"), ("GET", "/status")}
PATH_VALUES = {"idr_id": "9b2d4f6a-8c1e-4a3b-9d5f-7e1a2b3c4d5e", "report_id": "e6f7a8b9-c0d1-4e2f-9a3b-4c5d6e7f8091",
               "attachment_id": "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d", "project_id": "HWS0023",
               "pay_item_id": "3f2a1b4c-5d6e-4f70-8a9b-0c1d2e3f4a5b",
               "user_id": "b0000000-0000-4000-8000-000000000002",
               "pay_item_uuid": "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4e",
               "property_id": "9c1d2e3f-4a5b-4c6d-8e7f-0a1b2c3d4e5f",
               "task_order_id": "5e6f7a8b-9c0d-4e1f-8a2b-3c4d5e6f7a8b",
               "pir_id": "6f7a8b9c-0d1e-4f2a-8b3c-4d5e6f7a8b9c",
               "flag_id": "7a8b9c0d-1e2f-4a3b-8c4d-5e6f7a8b9c0d",
               "pir_page_id": "8b9c0d1e-2f3a-4b4c-8d5e-6f7a8b9c0d1e",
               "non_assessable_area_id": "9c0d1e2f-3a4b-4c5d-8e6f-7a8b9c0d1e2f",
               "feature_id": "0d1e2f3a-4b5c-4d6e-8f7a-8b9c0d1e2f3a",
               "segment_id": "1e2f3a4b-5c6d-4e7f-8a8b-9c0d1e2f3a4b",
               "match_line_id": "2e2f3a4b-5c6d-4e7f-8a8b-9c0d1e2f3a4b",
               "corner_id": "3e2f3a4b-5c6d-4e7f-8a8b-9c0d1e2f3a4b",
               "inspection_id": "4f3a4b5c-6d7e-4f8a-9b0c-1d2e3f4a5b6c",
               "tif_id": "5a4b5c6d-7e8f-4a9b-8c0d-2e3f4a5b6c7d",
               "photo_id": "7c6d7e8f-9a0b-4c1d-8e3f-4a5b6c7d8e9f",
               "site_id": "8d7e8f9a-0b1c-4d2e-9f4a-5b6c7d8e9f0a",
               "item_id": "9e8f9a0b-1c2d-4e3f-8a5b-6c7d8e9f0a1b",
               "measurement_id": "af9a0b1c-2d3e-4f4a-8b6c-7d8e9f0a1b2c",
               "template_id": "bf9a0b1c-2d3e-4f4a-8b6c-7d8e9f0a1b2c"}


def api_routes() -> list[tuple[str, str]]:
    """
    List the app's own routes (not the generated docs).
    Takes nothing.
    Returns (method, path template) pairs, sorted.
    """
    from fastapi.routing import APIRoute
    from api.index import app
    return sorted((method, route.path) for route in app.routes if isinstance(route, APIRoute)
                  for method in route.methods)


PROTECTED_ROUTES = [route for route in api_routes() if route not in PUBLIC_ROUTES]


class TestEveryRouteNeedsSignIn:
    def test_the_protected_routes_are_the_ones_expected(self):
        assert all(path.startswith("/v1/") for _, path in PROTECTED_ROUTES)
        assert [route for route in api_routes() if route[1].startswith("/v1/") and route in PUBLIC_ROUTES] == [
            ("POST", "/v1/auth/demo"), ("POST", "/v1/auth/login"), ("POST", "/v1/auth/logout")]
        assert len(PROTECTED_ROUTES) == 212
        for route in (("GET", "/v1/projects/{project_id}/flag-templates"),
                      ("POST", "/v1/projects/{project_id}/flag-templates"),
                      ("PATCH", "/v1/flag-templates/{template_id}"), ("DELETE", "/v1/flag-templates/{template_id}"),
                      ("PATCH", "/v1/pirs/{pir_id}/flags/bulk"), ("POST", "/v1/pir-pages/{pir_page_id}/flags/bulk")):
            assert route in PROTECTED_ROUTES  # Slice Bulk Measurement B's
        for route in (("POST", "/v1/flags/{flag_id}/confirm"),
                      ("GET", "/v1/projects/{project_id}/ped-ramp-corners"),
                      ("POST", "/v1/projects/{project_id}/ped-ramp-corners"), ("GET", "/v1/ped-ramp-corners/{corner_id}"),
                      ("POST", "/v1/projects/{project_id}/pedramp-sites"),
                      ("GET", "/v1/ped-ramp-corners/{corner_id}/inspection"),
                      ("POST", "/v1/ped-ramp-corners/{corner_id}/inspection/start"),
                      ("GET", "/v1/ped-ramp-inspections/{inspection_id}"),
                      ("PATCH", "/v1/ped-ramp-inspections/{inspection_id}"),
                      ("POST", "/v1/ped-ramp-inspections/{inspection_id}/submit"),
                      ("POST", "/v1/ped-ramp-inspections/{inspection_id}/return"),
                      ("POST", "/v1/ped-ramp-inspections/{inspection_id}/approve"),
                      ("GET", "/v1/ped-ramp-inspections/{inspection_id}/dot-pdf"),
                      ("POST", "/v1/ped-ramp-inspections/{inspection_id}/admin/unlock"),
                      ("GET", "/v1/idrs/{idr_id}/reports/{report_id}/sites"),
                      ("POST", "/v1/idrs/{idr_id}/reports/{report_id}/sites"),
                      ("PATCH", "/v1/idrs/{idr_id}/reports/{report_id}/sites/{site_id}"),
                      ("DELETE", "/v1/idrs/{idr_id}/reports/{report_id}/sites/{site_id}"),
                      ("GET", "/v1/idrs/{idr_id}/reports/{report_id}/sites/{site_id}/pay-items"),
                      ("POST", "/v1/idrs/{idr_id}/reports/{report_id}/sites/{site_id}/pay-items"),
                      ("PATCH", "/v1/idrs/{idr_id}/reports/{report_id}/sites/{site_id}/pay-items/{item_id}"),
                      ("DELETE", "/v1/idrs/{idr_id}/reports/{report_id}/sites/{site_id}/pay-items/{item_id}"),
                      ("GET", "/v1/idrs/{idr_id}/pay-item-sources"),
                      ("GET", "/v1/properties/{property_id}/work-history"),
                      ("GET", "/v1/properties/{property_id}/pay-item-summary"),
                      ("GET", "/v1/ped-ramp-inspections/{inspection_id}/tifs"),
                      ("POST", "/v1/ped-ramp-inspections/{inspection_id}/ramps/{property_id}/tif"),
                      ("GET", "/v1/ped-ramp-tifs/{tif_id}"), ("PATCH", "/v1/ped-ramp-tifs/{tif_id}"),
                      ("POST", "/v1/ped-ramp-tifs/{tif_id}/approve"), ("DELETE", "/v1/ped-ramp-tifs/{tif_id}"),
                      ("GET", "/v1/ped-ramp-tifs/{tif_id}/dot-pdf"),
                      ("POST", "/v1/ped-ramp-inspections/{inspection_id}/photos/upload-request"),
                      ("POST", "/v1/ped-ramp-inspections/{inspection_id}/photos"),
                      ("GET", "/v1/ped-ramp-inspections/{inspection_id}/photos"),
                      ("POST", "/v1/ped-ramp-tifs/{tif_id}/photos/upload-request"),
                      ("POST", "/v1/ped-ramp-tifs/{tif_id}/photos"), ("GET", "/v1/ped-ramp-tifs/{tif_id}/photos"),
                      ("PATCH", "/v1/ped-ramp-photos/{photo_id}"), ("DELETE", "/v1/ped-ramp-photos/{photo_id}"),
                      ("GET", "/v1/projects/{project_id}/ped-ramp-inspections"),
                      ("POST", "/v1/projects/{project_id}/ped-ramp-inspections/bulk-download"),
                      ("PATCH", "/v1/ped-ramp-corners/{corner_id}"), ("DELETE", "/v1/ped-ramp-corners/{corner_id}"),
                      ("GET", "/v1/ped-ramp-corners/{corner_id}/inspection-report"),
                      ("GET", "/v1/ped-ramp-corners/{corner_id}/inspection-report.pdf"),
                      ("GET", "/v1/properties/{property_id}/ped-ramp-attributes"),
                      ("PUT", "/v1/properties/{property_id}/ped-ramp-attributes"),
                      ("DELETE", "/v1/properties/{property_id}/ped-ramp-attributes")):
            assert route in PROTECTED_ROUTES  # pedramp 2a's
        for route in (("GET", "/v1/pirs/{pir_id}/match-lines"), ("GET", "/v1/pir-pages/{pir_page_id}/match-lines"),
                      ("POST", "/v1/pir-pages/{pir_page_id}/match-lines"), ("GET", "/v1/match-lines/{match_line_id}"),
                      ("PATCH", "/v1/match-lines/{match_line_id}"), ("DELETE", "/v1/match-lines/{match_line_id}")):
            assert route in PROTECTED_ROUTES  # R1h.1a's
        for route in (("PUT", "/v1/pir-pages/{pir_page_id}/sidewalk-strip"),
                      ("GET", "/v1/properties/{property_id}/tax-map-pdf"),
                      ("POST", "/v1/properties/{property_id}/admin/refresh-tax-map-pdf"),
                      ("POST", "/v1/properties/{property_id}/admin/tax-map-pdf/upload-request"),
                      ("POST", "/v1/properties/{property_id}/admin/tax-map-pdf/upload-complete")):
            assert route in PROTECTED_ROUTES  # Slice Y1.5's
        assert ("POST", "/v1/properties/{property_id}/admin/re-clip-approvals") in PROTECTED_ROUTES  # Slice Y2's
        for route in (("POST", "/v1/pir-pages/{pir_page_id}/measurements/bundle"),
                      ("GET", "/v1/measurements/{measurement_id}"), ("DELETE", "/v1/measurements/{measurement_id}"),
                      ("PATCH", "/v1/measurements/{measurement_id}")):
            assert route in PROTECTED_ROUTES  # Slice Y3b-2's
        for expected in (("GET", "/v1/projects/"), ("GET", "/v1/idrs/"), ("POST", "/v1/idrs/"),
                         ("GET", "/v1/idrs/{idr_id}/attributed-flags"),
                         ("POST", "/v1/idrs/{idr_id}/attributed-flags/{flag_id}/exclude"),
                         ("POST", "/v1/idrs/{idr_id}/attributed-flags/{flag_id}/include"),
                         ("GET", "/v1/idrs/{idr_id}/attributed-segments"),
                         ("POST", "/v1/idrs/{idr_id}/attributed-segments/{segment_id}/exclude"),
                         ("POST", "/v1/idrs/{idr_id}/attributed-segments/{segment_id}/include"),
                         ("GET", "/v1/idrs/{idr_id}/attributed-features"),
                         ("POST", "/v1/idrs/{idr_id}/attributed-features/{feature_id}/exclude"),
                         ("POST", "/v1/idrs/{idr_id}/attributed-features/{feature_id}/include"),
                         ("GET", "/v1/idrs/{idr_id}"), ("POST", "/v1/idrs/{idr_id}/submit"),
                         ("GET", "/v1/idrs/{idr_id}/export"), ("GET", "/v1/users/"), ("GET", "/v1/contract_items/"),
                         ("POST", "/v1/idrs/{idr_id}/reports/{report_id}/attachments/upload-request"),
                         ("POST", "/v1/signatures/upload-request"), ("POST", "/v1/signatures/confirm"),
                         ("GET", "/v1/admin/cleanup-demos"), ("POST", "/v1/admin/cleanup-demos"),
                         ("GET", "/v1/admin/users"), ("POST", "/v1/admin/users"),
                         ("PATCH", "/v1/admin/users/{user_id}"), ("POST", "/v1/admin/users/{user_id}/password"),
                         ("POST", "/v1/admin/users/{user_id}/delete"), ("POST", "/v1/admin/users/{user_id}/undelete"),
                         ("DELETE", "/v1/admin/users/{user_id}/permanent"),
                         ("POST", "/v1/users/me/password"),
                         ("GET", "/v1/admin/projects"), ("POST", "/v1/admin/projects"),
                         ("GET", "/v1/admin/projects/{project_id}/pay-items"),
                         ("POST", "/v1/admin/projects/{project_id}/pay-items"),
                         ("DELETE", "/v1/admin/projects/{project_id}/pay-items"),
                         ("PATCH", "/v1/admin/projects/{project_id}/pay-items/{pay_item_uuid}"),
                         ("DELETE", "/v1/admin/projects/{project_id}/pay-items/{pay_item_uuid}"),
                         ("POST", "/v1/admin/projects/{project_id}/pay-items/import/preview"),
                         ("POST", "/v1/admin/projects/{project_id}/pay-items/import/commit"),
                         ("GET", "/v1/projects/{project_id}/roles"), ("POST", "/v1/projects/{project_id}/roles"),
                         ("GET", "/v1/projects/{project_id}/quantities"),
                         ("GET", "/v1/projects/{project_id}/properties"),
                         ("POST", "/v1/projects/{project_id}/properties"),
                         ("GET", "/v1/properties/{property_id}"), ("PATCH", "/v1/properties/{property_id}"),
                         ("POST", "/v1/properties/{property_id}/admin/soft-delete"),
                         ("POST", "/v1/properties/{property_id}/admin/undelete"),
                         ("POST", "/v1/properties/{property_id}/admin/refresh-tax-map"),
                         ("GET", "/v1/projects/{project_id}/task-orders"),
                         ("POST", "/v1/projects/{project_id}/task-orders"),
                         ("GET", "/v1/task-orders/{task_order_id}"), ("PATCH", "/v1/task-orders/{task_order_id}"),
                         ("GET", "/v1/projects/{project_id}/progress-rollup"),
                         ("GET", "/v1/properties/{property_id}/construction-report"),
                         ("GET", "/v1/idrs/{idr_id}/construction-reports"),
                         ("GET", "/v1/projects/{project_id}/assessment-summary.xlsx"),
                         ("GET", "/v1/projects/{project_id}/assessment-summary"),
                         ("GET", "/v1/projects/{project_id}/assessment-summary/tailored.xlsx"),
                         ("PATCH", "/v1/pirs/{pir_id}/title-block"),
                         ("GET", "/v1/task-orders/{task_order_id}/progress-rollup"),
                         ("POST", "/v1/task-orders/{task_order_id}/admin/soft-delete"),
                         ("POST", "/v1/task-orders/{task_order_id}/admin/undelete"),
                         ("POST", "/v1/task-orders/{task_order_id}/properties/{property_id}"),
                         ("DELETE", "/v1/task-orders/{task_order_id}/properties/{property_id}"),
                         ("GET", "/v1/properties/{property_id}/pir"), ("POST", "/v1/properties/{property_id}/pir"),
                         ("GET", "/v1/properties/{property_id}/pirs"),
                         ("GET", "/v1/pirs/{pir_id}"), ("PATCH", "/v1/pirs/{pir_id}"),
                         ("POST", "/v1/pirs/{pir_id}/admin/soft-delete"), ("POST", "/v1/pirs/{pir_id}/admin/undelete"),
                         ("GET", "/v1/pirs/{pir_id}/flags"), ("POST", "/v1/pirs/{pir_id}/flags"),
                         ("POST", "/v1/pirs/{pir_id}/image/upload-request"),
                         ("POST", "/v1/pirs/{pir_id}/image/complete"), ("GET", "/v1/pirs/{pir_id}/image"),
                         ("PATCH", "/v1/pirs/{pir_id}/image"), ("DELETE", "/v1/pirs/{pir_id}/image"),
                         ("GET", "/v1/pirs/{pir_id}/pages"), ("DELETE", "/v1/pirs/{pir_id}/pages"),
                         ("PATCH", "/v1/pir-pages/{pir_page_id}/scale"),
                         ("PATCH", "/v1/pir-pages/{pir_page_id}/rotation"),
                         ("GET", "/v1/pir-pages/{pir_page_id}/flags"), ("POST", "/v1/pir-pages/{pir_page_id}/flags"),
                         ("DELETE", "/v1/flags/{flag_id}"),
                         ("GET", "/v1/flags/{flag_id}"), ("PATCH", "/v1/flags/{flag_id}"),
                         ("POST", "/v1/flags/{flag_id}/admin/soft-delete"),
                         ("POST", "/v1/flags/{flag_id}/admin/undelete"),
                         ("GET", "/v1/flags/{flag_id}/non-assessable-areas"),
                         ("POST", "/v1/flags/{flag_id}/non-assessable-areas"),
                         ("GET", "/v1/non-assessable-areas/{non_assessable_area_id}"),
                         ("PATCH", "/v1/non-assessable-areas/{non_assessable_area_id}"),
                         ("DELETE", "/v1/non-assessable-areas/{non_assessable_area_id}"),
                         ("GET", "/v1/pir-pages/{pir_page_id}/features"),
                         ("POST", "/v1/pir-pages/{pir_page_id}/features"),
                         ("GET", "/v1/pirs/{pir_id}/features"), ("GET", "/v1/features/{feature_id}"),
                         ("PATCH", "/v1/features/{feature_id}"), ("DELETE", "/v1/features/{feature_id}"),
                         ("GET", "/v1/pir-pages/{pir_page_id}/segments"),
                         ("POST", "/v1/pir-pages/{pir_page_id}/segments"),
                         ("GET", "/v1/pirs/{pir_id}/segments"), ("GET", "/v1/segments/{segment_id}"),
                         ("PATCH", "/v1/segments/{segment_id}"), ("DELETE", "/v1/segments/{segment_id}"),
                         ("GET", "/v1/pir-pages/{pir_page_id}/annotations"),
                         ("PUT", "/v1/pir-pages/{pir_page_id}/annotations"),
                         ("POST", "/v1/pirs/{pir_id}/import"),
                         ("PATCH", "/v1/admin/projects/{project_id}/assessment-rates"),
                         ("GET", "/v1/idrs/queue"), ("POST", "/v1/idrs/{idr_id}/accept-stage1"),
                         ("POST", "/v1/idrs/{idr_id}/approve-stage1"), ("POST", "/v1/idrs/{idr_id}/accept-stage2"),
                         ("POST", "/v1/idrs/{idr_id}/approve-stage2"), ("POST", "/v1/idrs/{idr_id}/return"),
                         ("POST", "/v1/idrs/{idr_id}/admin/unlock"), ("POST", "/v1/idrs/{idr_id}/admin/delete"),
                         ("PATCH", "/v1/idrs/{idr_id}/field"), ("POST", "/v1/idrs/{idr_id}/pay-items/add"),
                         ("POST", "/v1/idrs/{idr_id}/reports/{report_id}/trucks/add"),
                         ("POST", "/v1/idrs/{idr_id}/pay-items/{pay_item_id}/revise"),
                         ("POST", "/v1/idrs/{idr_id}/pay-items/{pay_item_id}/approve"),
                         ("POST", "/v1/idrs/{idr_id}/admin/undelete"),
                         ("DELETE", "/v1/idrs/{idr_id}/admin/permanent")):
            assert expected in PROTECTED_ROUTES

    @pytest.mark.parametrize("method,path", PROTECTED_ROUTES)
    def test_no_token_is_401_before_anything_is_read(self, client, method, path):
        with patch("api.db.runner.get_connection") as connect:
            response = client.request(method, path.format(**PATH_VALUES))
        assert response.status_code == 401 and response.json() == {"detail": "Not authenticated"}
        connect.assert_not_called()

    @pytest.mark.parametrize("method,path", PROTECTED_ROUTES)
    def test_a_garbage_token_is_401(self, client, method, path):
        with patch("api.db.runner.get_connection") as connect:
            response = client.request(method, path.format(**PATH_VALUES), headers=bearer("garbage"))
        assert response.status_code == 401 and response.json() == {"detail": "Invalid token"}
        connect.assert_not_called()

    @pytest.mark.parametrize("method,path", PROTECTED_ROUTES)
    def test_an_expired_token_is_401(self, client, method, path):
        with patch("api.db.runner.get_connection") as connect:
            response = client.request(method, path.format(**PATH_VALUES), headers=bearer(token(expires_in=-60)))
        assert response.status_code == 401 and response.json() == {"detail": "Token expired"}
        connect.assert_not_called()

    def test_the_old_user_id_query_parameter_doesnt_sign_anyone_in(self, client):
        # the hardcoded demo uuid the frontend used to send
        response = client.get("/v1/projects/?user_id=327d3ed2-a3d6-4235-9408-7fe721b12bed")
        assert response.status_code == 401

    def test_a_valid_token_for_a_user_who_is_gone_is_401_everywhere(self, client):
        with patch(QUERY, return_value=[]):
            response = client.get("/v1/idrs/", headers=bearer(token()))
        assert response.status_code == 401 and response.json() == {"detail": "Invalid token"}

    def test_status_stays_public(self, client):
        assert client.get("/status").status_code == 200

    def test_status_is_the_only_route_outside_v1(self):
        assert [route for route in api_routes() if not route[1].startswith("/v1/")] == [("GET", "/status")]

    def test_the_schema_debug_route_is_gone(self, client, admin_client):
        assert client.get("/debug/schema").status_code == 404
        assert admin_client.get("/debug/schema").status_code == 404


# ---------------------------------------------------------------------------
# Demo mode: POST /v1/auth/demo, the fences around a demo user, and their delete
# ---------------------------------------------------------------------------

CASCADE_ORDER = ["report_attachments", "idr_reports", "idrs", "project_users", "users"]
DEMO_OUT = {"uuid": str(DEMO_USER_ROW["uuid"]), "email": DEMO_USER_ROW["email"], "first_name": "Demo",
            "last_name": None, "role": None, "is_demo": True, "has_signature": False, "signature_set_at": None}
OTHER_DEMO_ROW = {**DEMO_USER_ROW, "uuid": UUID("d0000000-0000-4000-8000-000000000005"),
                  "email": "demo-d0000000-0000-4000-8000-000000000005@icid.local"}
SOMEONE_ELSES_IDR = {"idr_id": UUID(PATH_VALUES["idr_id"]), "reporter_uuid": REZA_ROW["uuid"]}
IDR_ROUTES = [route for route in PROTECTED_ROUTES if "{idr_id}" in route[1]]


def deleted_tables(sql: str) -> list[str]:
    """
    List the icid tables a statement (or a file's worth of them) deletes from, in the order written.
    Takes the SQL.
    Returns the table names.
    """
    return re.findall(r"DELETE FROM icid\.(\w+)", sql)


class TestStartDemo:
    def test_returns_a_token_and_the_new_demo_user(self, client):
        with patch(QUERY, return_value=[DEMO_USER_ROW]):
            response = client.post("/v1/auth/demo")
        assert response.status_code == 200
        body = response.json()
        assert body["token_type"] == "bearer" and body["expires_in"] == JWT_EXPIRY_SECONDS  # as for login
        assert body["user"] == DEMO_OUT
        assert re.fullmatch(r"demo-[0-9a-f-]{36}@icid\.local", body["user"]["email"])
        claims = jwt.decode(body["access_token"], JWT_SECRET_KEY, algorithms=[JWT_ALGORITHM])
        assert claims["sub"] == str(DEMO_USER_ROW["uuid"]) and claims["exp"] - claims["iat"] == JWT_EXPIRY_SECONDS
        assert "password_hash" not in response.text

    def test_needs_no_credentials_and_takes_no_body(self, client):
        with patch(QUERY, return_value=[DEMO_USER_ROW]):
            assert client.post("/v1/auth/demo").status_code == 200
            assert client.post("/v1/auth/demo", headers=bearer("garbage")).status_code == 200

    def test_the_user_and_the_demo01_assignment_are_one_statement(self, client):
        with patch(QUERY, return_value=[DEMO_USER_ROW]) as run:
            client.post("/v1/auth/demo")
        assert run.call_count == 1  # both rows or neither
        sql, params = run.call_args.args
        assert "INSERT INTO icid.users (uuid, email, first_name, client_id, is_demo)" in sql  # no password, no role
        assert "SELECT id.uuid, 'demo-' || id.uuid::text || '@icid.local', 'Demo', %s, true" in sql
        assert "uuid_generate_v4()" in sql
        assert "INSERT INTO icid.project_users (project_id, user_uuid, user_role)" in sql
        assert sql.index("INSERT INTO icid.users") < sql.index("INSERT INTO icid.project_users")
        assert params == ("C00001", "DEMO01", 200, "DEMO01", "Demo")

    def test_the_demo_user_can_use_their_token(self, client):
        with patch(QUERY, return_value=[DEMO_USER_ROW]):
            issued = client.post("/v1/auth/demo").json()
            response = client.get("/v1/auth/me", headers=bearer(issued["access_token"]))
        assert response.status_code == 200 and response.json() == DEMO_OUT

    def test_two_demos_are_two_users(self, client):
        with patch(QUERY, side_effect=[[DEMO_USER_ROW], [OTHER_DEMO_ROW]]) as run:
            first, second = client.post("/v1/auth/demo").json(), client.post("/v1/auth/demo").json()
        assert run.call_count == 2  # each call inserts its own user and its own DEMO01 assignment
        assert first["user"]["uuid"] != second["user"]["uuid"] and first["user"]["email"] != second["user"]["email"]
        assert first["access_token"] != second["access_token"]
        assert "%s" not in run.call_args.args[0].split("FROM (SELECT uuid_generate_v4()")[0].split("SELECT id.uuid")[0]

    def test_a_demo_user_cant_sign_in_with_a_password(self, client):
        with patch(QUERY, return_value=[{**DEMO_USER_ROW, "password_hash": None}]):
            response = client.post("/v1/auth/login", json={"email": DEMO_USER_ROW["email"], "password": PASSWORD})
        assert response.status_code == 401

    def test_503_when_the_demo_project_is_missing(self, client):
        with patch(QUERY, return_value=[]), patch("api.queries.projects.run_query", return_value=[]):
            response = client.post("/v1/auth/demo")
        assert response.status_code == 503 and response.json() == {"detail": "Demo mode is not set up"}

    def test_503_when_too_many_demo_users_exist(self, client):
        with patch(QUERY, return_value=[]) as run, \
                patch("api.queries.projects.run_query", return_value=[{"project_id": "DEMO01"}]):
            response = client.post("/v1/auth/demo")
        assert response.status_code == 503 and response.json() == {"detail": "Demo mode is busy, try again later"}
        assert "(SELECT count(*) FROM icid.users d WHERE d.is_demo = true) < %s" in run.call_args.args[0]

    def test_the_provider_raises_when_a_demo_user_cant_be_made(self):
        with patch(QUERY, return_value=[]), patch("api.queries.projects.run_query", return_value=[]):
            with pytest.raises(DemoUnavailableError):
                auth_provider.create_demo_user()
        with patch(QUERY, return_value=[DEMO_USER_ROW]):
            assert create_demo_user("C00001", "DEMO01", "Demo", 200) == DEMO_USER_ROW
            assert auth_provider.create_demo_user() == UserOut.model_validate(DEMO_USER_ROW)


class TestDemoFences:
    @pytest.mark.parametrize("method,path", IDR_ROUTES)
    def test_a_demo_user_cant_reach_someone_elses_idr(self, demo_client, method, path):
        with patch("api.queries.idrs.run_query", return_value=[SOMEONE_ELSES_IDR]) as idrs, \
                patch("api.queries.idr_reports.run_query") as reports, \
                patch("api.queries.report_attachments.run_query") as attachments:
            response = demo_client.request(method, path.format(**PATH_VALUES))
        assert response.status_code == 404 and response.json() == {"detail": "IDR not found"}
        assert idrs.call_count == 1  # the fence's own lookup; the route never ran
        reports.assert_not_called()
        attachments.assert_not_called()

    def test_the_fence_covers_every_route_under_an_idr(self):
        assert len(IDR_ROUTES) == 46
        assert ("POST", "/v1/idrs/{idr_id}/reports/{report_id}/sites/{site_id}/pay-items") in IDR_ROUTES  # Slice V1's
        assert ("GET", "/v1/idrs/{idr_id}/pay-item-sources") in IDR_ROUTES
        assert ("POST", "/v1/idrs/{idr_id}/reports/{report_id}/sites") in IDR_ROUTES  # Slice U's report sites
        assert ("GET", "/v1/idrs/{idr_id}/attributed-segments") in IDR_ROUTES  # curb billing's
        assert ("GET", "/v1/idrs/{idr_id}/attributed-features") in IDR_ROUTES  # pilot sweep #3 D's
        assert ("GET", "/v1/idrs/{idr_id}/attributed-flags") in IDR_ROUTES  # R1f's
        assert ("GET", "/v1/idrs/{idr_id}/construction-reports") in IDR_ROUTES  # R1h's
        assert ("POST", "/v1/idrs/{idr_id}/approve-stage2") in IDR_ROUTES  # the review routes too
        assert ("GET", "/v1/idrs/{idr_id}/export") in IDR_ROUTES
        assert ("GET", "/v1/idrs/{idr_id}/reports/{report_id}/attachments") in IDR_ROUTES

    def test_a_demo_user_reaches_their_own_idr(self, demo_client):
        own = {**SOMEONE_ELSES_IDR, "reporter_uuid": DEMO_USER_ROW["uuid"]}
        with patch("api.queries.idrs.run_query", return_value=[own]), \
                patch("api.queries.idr_reports.run_query", return_value=[]):
            response = demo_client.get(f"/v1/idrs/{PATH_VALUES['idr_id']}/reports/{PATH_VALUES['report_id']}/attachments")
        assert response.status_code == 404 and response.json() == {"detail": "Report not found in this IDR"}  # past the fence

    def test_an_idr_that_doesnt_exist_is_the_routes_own_404(self, demo_client):
        with patch("api.queries.idrs.run_query", return_value=[]):
            response = demo_client.get(f"/v1/idrs/{PATH_VALUES['idr_id']}")
        assert response.status_code == 404 and response.json() == {"detail": "IDR not found"}

    def test_a_malformed_idr_id_is_still_422(self, demo_client):
        with patch("api.queries.idrs.run_query") as idrs:
            assert demo_client.get("/v1/idrs/not-a-uuid").status_code == 422
        idrs.assert_not_called()

    def test_other_users_are_not_fenced(self, admin_client):
        with patch("api.queries.idrs.run_query", return_value=[]) as idrs:
            response = admin_client.get(f"/v1/idrs/{PATH_VALUES['idr_id']}")
        assert response.status_code == 404 and idrs.call_count == 1  # the route's lookup only, no fence query

    def test_a_demo_user_cant_list_users(self, demo_client):
        with patch(QUERY) as run:
            response = demo_client.get("/v1/users/")
        assert response.status_code == 403 and response.json() == {"detail": "Demo mode: not available"}
        run.assert_not_called()

    @pytest.mark.parametrize("url", ["/v1/projects/HWS0023", "/v1/contract_items/?project_id=HWS0023"])
    def test_a_demo_user_cant_reach_a_project_they_arent_on(self, demo_client, url):
        with patch("api.queries.projects.run_query", return_value=[]) as projects, \
                patch("api.queries.contract_items.run_query") as items:
            response = demo_client.get(url)
        assert response.status_code == 404 and response.json() == {"detail": "Project not found"}
        sql, params = projects.call_args.args
        assert "icid.project_users" in sql and params == (DEMO_USER_ROW["uuid"], "HWS0023")
        assert projects.call_count == 1
        items.assert_not_called()

    def test_a_demo_user_reaches_their_own_projects_contract_items(self, demo_client):
        with patch("api.queries.projects.run_query", return_value=[{"?column?": 1}]), \
                patch("api.queries.contract_items.run_query", return_value=[]):
            response = demo_client.get("/v1/contract_items/?project_id=DEMO01")
        assert response.status_code == 200 and response.json()["data"] == []

    def test_a_demo_user_lists_their_projects_without_a_fence_query(self, demo_client):
        with patch("api.queries.projects.run_query", return_value=[]) as projects:
            response = demo_client.get("/v1/projects/")
        assert response.status_code == 200 and projects.call_count == 1
        assert projects.call_args.args[1] == (DEMO_USER_ROW["uuid"],)

    def test_an_admin_reaches_any_project(self, admin_client):
        with patch("api.queries.projects.run_query", return_value=[]) as projects, \
                patch("api.queries.contract_items.run_query", return_value=[]):
            assert admin_client.get("/v1/contract_items/?project_id=HWS0023").status_code == 200
        projects.assert_not_called()


class TestDemoDependencies:
    def test_require_full_user_passes_everyone_but_demo_users(self):
        for row in (REZA_ROW, INSPECTOR_ROW):
            user = UserOut.model_validate(row)
            assert require_full_user(user) is user
        with pytest.raises(HTTPException) as raised:
            require_full_user(UserOut.model_validate(DEMO_USER_ROW))
        assert (raised.value.status_code, raised.value.detail) == (403, "Demo mode: submit is disabled")

    def test_optional_user_is_the_user_or_none(self):
        with patch(QUERY, return_value=[REZA_ROW]):
            assert optional_user(f"Bearer {token()}") == UserOut.model_validate(REZA_ROW)
        assert optional_user(None) is None and optional_user("Bearer garbage") is None
        assert optional_user(f"Bearer {token(expires_in=-60)}") is None


class TestDemoDelete:
    def test_the_delete_is_one_statement_children_first_and_only_ever_a_demo_user(self):
        with patch(QUERY, return_value=[{"uuid": DEMO_USER_ROW["uuid"]}]) as run:
            assert delete_demo_user_rows(DEMO_USER_ROW["uuid"]) == [{"uuid": DEMO_USER_ROW["uuid"]}]
        assert run.call_count == 1
        sql, params = run.call_args.args
        assert params == (DEMO_USER_ROW["uuid"],) and sql.count("%s") == 1
        assert deleted_tables(sql) == CASCADE_ORDER
        # every delete hangs off the one row picked here, so a user who isn't a demo user loses nothing
        assert "SELECT u.uuid FROM icid.users u WHERE u.uuid = %s AND u.is_demo = true" in sql
        assert "DELETE FROM icid.users u WHERE u.uuid IN (SELECT uuid FROM demo) AND u.is_demo = true" in sql
        assert sql.count("FROM demo") >= 4

    def test_the_file_listing_is_only_ever_a_demo_users(self):
        with patch("api.queries.report_attachments.run_query", return_value=[]) as run:
            assert list_storage_paths_for_demo_user(DEMO_USER_ROW["uuid"]) == []
        sql, params = run.call_args.args
        assert "JOIN icid.users u ON u.uuid = %s AND u.is_demo = true" in sql and params == (DEMO_USER_ROW["uuid"],)

    def test_cascade_reports_whether_a_demo_user_went(self):
        with patch("api.queries.report_attachments.run_query", return_value=[]), \
                patch(QUERY, return_value=[{"uuid": DEMO_USER_ROW["uuid"]}]):
            assert delete_demo_user_cascade(DEMO_USER_ROW["uuid"]) is True
        with patch("api.queries.report_attachments.run_query", return_value=[]), patch(QUERY, return_value=[]):
            assert delete_demo_user_cascade(REZA_ROW["uuid"]) is False  # not a demo user: nothing matched

    def test_rows_still_go_when_the_files_cant_be_listed_or_removed(self):
        with patch("api.queries.report_attachments.run_query", return_value=None), \
                patch(QUERY, return_value=[{"uuid": DEMO_USER_ROW["uuid"]}]) as users, \
                patch("api.services.attachments.remove_files") as remove:
            assert delete_demo_user_cascade(DEMO_USER_ROW["uuid"]) is True
        remove.assert_not_called()
        assert users.call_count == 1
        with patch("api.queries.report_attachments.run_query", return_value=[{"storage_path": "r1/a.jpg"}]), \
                patch(QUERY, return_value=[{"uuid": DEMO_USER_ROW["uuid"]}]), \
                patch("api.services.attachments.remove_files", side_effect=RuntimeError("storage down")):
            assert delete_demo_user_cascade(DEMO_USER_ROW["uuid"]) is True

    def test_the_daily_cleanup_deletes_in_the_same_order(self):
        migration = (Path(__file__).resolve().parents[2] / "migrations" / "014_demo_cleanup.sql").read_text("utf-8")
        body = migration[migration.index("CREATE OR REPLACE FUNCTION"):migration.index("COMMIT;")]
        assert deleted_tables(body) == CASCADE_ORDER
