from typing import Any, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response

from api.queries.flag_templates import (
    create_flag_template,
    get_flag_template,
    list_flag_templates,
    soft_delete_flag_template,
    update_flag_template,
)
from api.queries.projects import get_user_roles_on_project
from api.schemas.auth import UserOut
from api.schemas.flag_template import (
    FlagTemplateCreate,
    FlagTemplateListResponse,
    FlagTemplateOut,
    FlagTemplateResponse,
    FlagTemplateUpdate,
)
from api.services.auth import current_user, no_demo_flag_writes, project_member
from api.services.flag_classification import OFFICE_ROLES
from api.services.flag_templates import TemplateError, clean_template_patch
from api.v1._shared import clean_text, require_roles

# The templates a person can apply on a project under /v1/projects, and one template by its id (Slice Bulk Measurement B)
project_router = APIRouter(prefix="/v1/projects", tags=["Flag templates"], dependencies=[Depends(current_user)])
router = APIRouter(prefix="/v1/flag-templates", tags=["Flag templates"], dependencies=[Depends(current_user)])

NAME_TAKEN = "A template of this name already exists in this scope"
NOT_YOURS = "Only its owner can change a personal template"
NOT_FOUND = "Template not found"
NAME_LENGTH = 80


def _checked_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """
    Check a template's patch off the request.
    Takes the patch as sent.
    Returns it as it is stored; raises 400 with what is wrong with it.
    """
    try:
        return clean_template_patch(patch)
    except TemplateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _out(row: dict[str, Any], user: UserOut, office: bool) -> FlagTemplateOut:
    """
    Shape one template for the signed-in user.
    Takes the template dict, the user and whether they may change the templates of the project it is shared with.
    Returns the FlagTemplateOut.
    """
    shared = row["project_id"] is not None
    return FlagTemplateOut.model_validate({**row, "scope": "project" if shared else "user",
                                           "can_edit": office if shared else row["user_id"] == user.uuid})


def _writable_template(template_id: UUID, user: UserOut = Depends(no_demo_flag_writes)) -> dict[str, Any]:
    """
    FastAPI dependency for the writes to one template: a personal one takes its owner, a shared one an OE or an RE on its project, or an admin; never a demo user.
    Takes the template_id path parameter and the user (refused when a demo user).
    Returns the template dict; raises 404 for a missing or deleted template and 403 for anyone else.
    """
    found = get_flag_template(template_id)
    if found is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if found["project_id"] is not None:
        require_roles(found["project_id"], user, OFFICE_ROLES)
    elif found["user_id"] != user.uuid:
        raise HTTPException(status_code=403, detail=NOT_YOURS)
    return found


@project_router.get("/{project_id}/flag-templates", response_model=FlagTemplateListResponse)
def list_project_flag_templates(project_id: str, user: UserOut = Depends(project_member)) -> FlagTemplateListResponse:
    """
    List the templates the signed-in user can apply on a project: their own, then those shared with it, by name. For a user on the project, or an admin. The three built-in ones are the frontend's and aren't here.
    Takes the project_id path parameter and the user (checked by project_member).
    Returns a FlagTemplateListResponse; raises 403 for a user who isn't on the project, 404 for an unknown project and 500 if the list can't be read.
    """
    rows = list_flag_templates(project_id, user.uuid)
    if rows is None:
        raise HTTPException(status_code=500, detail="Failed to fetch templates")
    office = user.role == "admin" or bool(get_user_roles_on_project(user.uuid, project_id) & set(OFFICE_ROLES))
    return FlagTemplateListResponse(status="success", message="Templates retrieved", data=[_out(row, user, office) for row in rows])


@project_router.post("/{project_id}/flag-templates", response_model=FlagTemplateResponse, status_code=201)
def create_project_flag_template(
    project_id: str, body: FlagTemplateCreate, user: UserOut = Depends(project_member),
    _writer: UserOut = Depends(no_demo_flag_writes),
) -> FlagTemplateResponse:
    """
    Save a flag template: a personal one (scope user), which its owner has on every project, for anyone on the project; or one shared with the project (scope project), for an OE or an RE on it. An admin either way; not a demo user.
    Takes the project_id path parameter, the scope, name (1 to 80 characters, trimmed) and patch in the body, and the user.
    Returns 201 with a FlagTemplateResponse; raises 400 for a blank or too long name or a patch that can't be a template, 403 for a demo user, a user who isn't on the project or one sharing without the role, 404 for an unknown project and 409 when the name is taken in that scope.
    """
    shared = body.scope == "project"
    if shared:
        require_roles(project_id, user, OFFICE_ROLES)
    name = clean_text(body.name, "name", NAME_LENGTH)
    patch = _checked_patch(body.patch)
    row = create_flag_template(project_id if shared else None, None if shared else user.uuid, name, patch, user.uuid)
    if row is None:
        raise HTTPException(status_code=409, detail=NAME_TAKEN)
    return FlagTemplateResponse(status="success", message="Template saved", data=_out(row, user, True))


@router.patch("/{template_id}", response_model=FlagTemplateResponse)
def update_flag_template_record(
    template_id: UUID, body: FlagTemplateUpdate, found: dict = Depends(_writable_template), user: UserOut = Depends(current_user)
) -> FlagTemplateResponse:
    """
    Rename a template, or replace its patch, or both. Flags it was applied to are unchanged. A personal one for its owner; a shared one for an OE or an RE on its project, or an admin; not a demo user.
    Takes the template_id path parameter, the fields to change in the body, the template (loaded by _writable_template) and the user.
    Returns a FlagTemplateResponse; raises 400 when nothing is sent or for a bad name or patch, 403 and 404 as _writable_template does, and 409 when the name is taken in its scope.
    """
    if body.name is None and body.patch is None:
        raise HTTPException(status_code=400, detail="Send at least one field to change")
    name = found["name"] if body.name is None else clean_text(body.name, "name", NAME_LENGTH)
    patch = found["patch"] if body.patch is None else _checked_patch(body.patch)
    row = update_flag_template(template_id, name, patch)
    if row is None:
        _gone_or_taken(template_id)
    return FlagTemplateResponse(status="success", message="Template updated", data=_out(row, user, True))


def _gone_or_taken(template_id: UUID) -> NoReturn:
    """
    Say why an update wrote nothing: the template was deleted meanwhile, or its new name is taken.
    Takes the template's id.
    Returns nothing; raises 404 or 409.
    """
    if get_flag_template(template_id) is None:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    raise HTTPException(status_code=409, detail=NAME_TAKEN)


@router.delete("/{template_id}", status_code=204, response_class=Response, dependencies=[Depends(_writable_template)])
def delete_flag_template_record(template_id: UUID, user: UserOut = Depends(current_user)) -> None:
    """
    Delete a template: a soft delete, its name free again; flags it was applied to are unchanged. A personal one for its owner; a shared one for an OE or an RE on its project, or an admin; not a demo user.
    Takes the template_id path parameter (checked by _writable_template) and the user.
    Returns nothing (204); raises 403 and 404 as _writable_template does.
    """
    soft_delete_flag_template(template_id, user.uuid)  # False: deleted meanwhile, the same outcome
