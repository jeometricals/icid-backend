from datetime import datetime
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel

# Whose a template is: the person's own, or shared with the project
TemplateScope = Literal["user", "project"]


class FlagTemplateCreate(BaseModel):
    """A template being saved: whose it is, its name and the patch it writes on a flag (checked by api.services.flag_templates)."""

    scope: TemplateScope
    name: str
    patch: dict[str, Any]


class FlagTemplateUpdate(BaseModel):
    """What is changing on a template: its name, its patch (whole), or both. A null counts as left out. Its scope never changes."""

    name: Optional[str] = None
    patch: Optional[dict[str, Any]] = None


class FlagTemplateOut(BaseModel):
    """A template: a row of icid.flag_templates, with its scope, who saved it and whether the signed-in user may change it."""

    template_id: UUID
    scope: TemplateScope
    project_id: Optional[str] = None
    name: str
    patch: dict[str, Any]
    created_by: UUID
    created_by_name: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    can_edit: bool


class FlagTemplateResponse(BaseModel):
    status: str
    message: str
    data: FlagTemplateOut


class FlagTemplateListResponse(BaseModel):
    status: str
    message: str
    data: list[FlagTemplateOut]
