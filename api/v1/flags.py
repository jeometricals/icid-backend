from functools import cache
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.exceptions import RequestValidationError

from api.queries.flags import (
    confirm_flag,
    create_flag,
    create_flags,
    get_flag,
    list_flags,
    list_flags_by_id,
    list_flags_for_page,
    soft_delete_flag,
    undelete_flag,
    update_flag,
    update_flags,
)
from api.queries.flag_measurements import list_remesh_neighbours
from api.queries.pir_pages import list_pages_for_pir
from api.schemas.auth import UserOut
from api.schemas.flag import (
    CONSTRUCTED,
    FlagBulkCreate,
    FlagBulkUpdate,
    FlagCreate,
    FlagListResponse,
    FlagOut,
    FlagResponse,
    FlagUpdate,
)
from api.services.auth import (
    current_admin,
    current_user,
    flag_member,
    no_demo_flag_writes,
    pir_member,
    pir_page_member,
)
from api.queries.contract_items import get_project_pay_item
from api.services.corner_quadrant import CORNER_QUADRANT, NOT_BUNDLED_MESSAGE
from api.services.flag_area import compute_area
from api.services.flag_classification import (
    NOT_OVERRIDABLE,
    OFFICE_ROLES,
    OVERRIDDEN,
    added_state,
    cleared_override,
    is_office,
    kept_override,
    new_override,
    no_override,
    restored_assessability,
    role_on_project,
    swapped_pay_item,
)
from api.services.flag_pay_items import default_pay_item_id, takes_default_pay_item
from api.services.measurement_bundles import classification, join_target
from api.services.pay_item_units import FLAG_UNITS, flag_unit
from api.v1._shared import (
    PAGE_CHAIN,
    PAGE_DELETED,
    PAGE_PARENTS,
    PAY_ITEM_ELSEWHERE,
    changes_sent,
    check_pay_item,
    refuse_deleted_chain,
    refuse_deleted_for_member,
    refuse_deleted_pir_for_member,
    require_dimensions_with_shape,
    require_roles,
    validated,
)

# A second router under /v1/pirs (a PIR's flags across its pages), one under /v1/pir-pages (a page's flags), and
# one flag by its id. pir_member and pir_page_member keep demo users to their own project.
pir_router = APIRouter(prefix="/v1/pirs", tags=["Flags"], dependencies=[Depends(current_user)])
page_router = APIRouter(prefix="/v1/pir-pages", tags=["Flags"], dependencies=[Depends(current_user)])
router = APIRouter(prefix="/v1/flags", tags=["Flags"], dependencies=[Depends(current_user)])

# The fields a PATCH can clear with a null; for any other, a null counts as not sent
CLEARABLE = {
    "sketch_x", "sketch_y", "surveyed_non_assessable_reason", "pay_item_id", "reported_quantity", "quantity_delta_reason",
    "is_assessable_override",
}
# A flag an approved IDR claimed is billed: it can't become existing (pilot sweep #3)
EXISTING_CLAIMED = "A claimed flag can't be marked existing; unlock its IDR first"
# Nor can what it is, or whether it is assessed, be changed from the picker (Simplified Smart PIR)
CLAIMED = "This flag is claimed; unlock its IDR first"
CONFIRM_FIRST = "Only an OE, an RE or an admin can take an added flag nobody confirmed as surveyed"
# A flag is the admin's once its page, PIR or property is soft-deleted
FLAG_PARENTS = PAGE_PARENTS


def _flag_writer_on_pir(found: dict = Depends(pir_member), user: UserOut = Depends(no_demo_flag_writes)) -> dict:
    """
    FastAPI dependency for the deprecated way of adding a flag, to a PIR: the signed-in user must be on its property's project (or an admin), and not a demo user.
    Takes the PIR (loaded and checked by pir_member, so 404 and 403 come first) and the user (refused when a demo user).
    Returns the PIR dict; raises 403 for a demo user.
    """
    return found


def _flag_writer_on_page(found: dict = Depends(pir_page_member), user: UserOut = Depends(no_demo_flag_writes)) -> dict:
    """
    FastAPI dependency for adding a flag to a page: the signed-in user must be on its project (or an admin), and not a demo user.
    Takes the page (loaded and checked by pir_page_member, so 404 and 403 come first) and the user (refused when a demo user).
    Returns the page dict; raises 403 for a demo user.
    """
    return found


class _PayItems:
    """What a request looks up of its project's pay items, each asked once however many flags it writes."""

    def __init__(self) -> None:
        """
        Start with nothing looked up.
        Takes nothing.
        Returns nothing.
        """
        self.default = cache(default_pay_item_id)
        self.item = cache(get_project_pay_item)


def _writable_flag(found: dict = Depends(flag_member), user: UserOut = Depends(no_demo_flag_writes)) -> dict:
    """
    FastAPI dependency for the writes to one flag: the signed-in user must be on its project (or an admin), and not a demo user.
    Takes the flag (loaded and checked by flag_member, so 404 and 403 come first) and the user (refused when a demo user).
    Returns the flag dict; raises 403 for a demo user.
    """
    return found


def _response(row: dict[str, Any], message: str) -> FlagResponse:
    """
    Wrap one flag in the response envelope.
    Takes the flag dict and the message.
    Returns the FlagResponse.
    """
    return FlagResponse(status="success", message=message, data=FlagOut.model_validate(row))


def _list_response(rows: Optional[list[dict[str, Any]]]) -> FlagListResponse:
    """
    Wrap a list of flags in the response envelope.
    Takes the flag dicts (None when they couldn't be read).
    Returns the FlagListResponse; raises 500 for None.
    """
    if rows is None:
        raise HTTPException(status_code=500, detail="Failed to fetch flags")
    return FlagListResponse(status="success", message="Flags retrieved", data=[FlagOut.model_validate(row) for row in rows])


def _load_flag(flag_id: UUID) -> dict[str, Any]:
    """
    Fetch a flag for an admin route.
    Takes the flag's id.
    Returns the flag dict; raises 404 when there is none.
    """
    found = get_flag(flag_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Flag not found")
    return found


def _check_flag_pay_item(project_id: str, pay_item_id: Optional[UUID], items: _PayItems, new: bool = True) -> None:
    """
    Refuse a pay item a flag can't take: one that isn't the project's, or, when it is newly given, one in a unit a flag can't be measured in (see FLAG_UNITS: an IDR's rollup counts a flag in its pay item's unit).
    Takes the project id, the pay item's id (None for none), the request's lookups and whether the flag is newly given it (a flag keeping its pay item keeps it whatever its unit).
    Returns nothing; raises 400 for another project's pay item and 422 for a unit a flag can't be measured in.
    """
    if pay_item_id is None:
        return
    pay_item = items.item(project_id, pay_item_id)
    if pay_item is None:
        raise HTTPException(status_code=400, detail=PAY_ITEM_ELSEWHERE)
    if new and flag_unit(pay_item["unit"]) is None:
        raise HTTPException(
            status_code=422,
            detail=f"A flag can't be measured in {pay_item['unit']}: give it a pay item in {', '.join(FLAG_UNITS)}",
        )


def _new_flag(page: dict[str, Any], body: FlagCreate, user: UserOut, items: _PayItems) -> dict[str, Any]:
    """
    Work out what a flag being added to a page writes. A non-assessable flag sent without a pay_item_id, a corner quadrant without one, and a flag sent with a classification and no pay_item_id take their thickness's (default_pay_item_id), or none. One added in the field records the user's role, and is confirmed when that is an OE, an RE or an admin (Simplified Smart PIR).
    Takes the page dict, the checked flag, the user and the request's pay-item lookups.
    Returns the values keyed by column, its area under computed_quantity; raises 400 for a pay item of another project and 422 for one in a unit a flag can't be measured in.
    """
    if takes_default_pay_item(body, "pay_item_id" in body.model_fields_set):
        body = body.model_copy(update={"pay_item_id": items.default(page["project_id"], body.surveyed_thickness)})
    _check_flag_pay_item(page["project_id"], body.pay_item_id, items)
    role = role_on_project(user, page["project_id"]) if body.added_in_field else None
    return {**body.model_dump(), **added_state(body.added_in_field, role),
            "computed_quantity": compute_area(body.shape, body.dimensions)}


def _create_on_page(page: dict[str, Any], body: FlagCreate, user: UserOut) -> FlagResponse:
    """
    Add a flag to a live page, created by the user, its area computed from its shape (_new_flag).
    Takes the page dict, the checked flag and the user.
    Returns the FlagResponse; raises as _new_flag does, 400 for a page replaced meanwhile, and 500 if the statement fails otherwise.
    """
    values = _new_flag(page, body, user, _PayItems())
    row = create_flag(page["pir_page_id"], user.uuid, values, values["computed_quantity"])

    if row is None:
        # The page was replaced, or the pay item deleted or moved, between the checks and the statement
        check_pay_item(page["project_id"], values["pay_item_id"])
        raise HTTPException(status_code=400, detail=PAGE_DELETED)

    return _response(row, "Flag created")


@pir_router.get("/{pir_id}/flags", response_model=FlagListResponse)
def list_pir_flags(
    include_deleted: bool = False, found: dict = Depends(pir_member), user: UserOut = Depends(current_user)
) -> FlagListResponse:
    """
    List a PIR's flags across its live pages, by display order; for an admin who asks, every flag it has had (include_deleted from anyone else is ignored). For a user on its project, or an admin.
    Takes the include_deleted flag, the PIR (loaded and checked by pir_member) and the signed-in user.
    Returns a FlagListResponse; raises 403 for a user who isn't on its project, 404 for an unknown PIR and 500 if the list can't be read.
    """
    return _list_response(list_flags(found["id"], include_deleted and user.role == "admin"))


@pir_router.post("/{pir_id}/flags", response_model=FlagResponse, status_code=201, deprecated=True)
def create_pir_flag(
    body: FlagCreate, pir: dict = Depends(_flag_writer_on_pir), user: UserOut = Depends(current_user)
) -> FlagResponse:
    """
    DEPRECATED (R1e, remove in R1f): add a flag to a PIR, which puts it on the PIR's page 1. Use POST /v1/pir-pages/{id}/flags. For a user on the PIR's project, or an admin; not a demo user. Only an admin adds to a soft-deleted PIR, or to a PIR of a soft-deleted property.
    Takes the flag in the body (checked by FlagCreate), the PIR (loaded by _flag_writer_on_pir) and the user.
    Returns 201 with a FlagResponse; raises 400 "Upload the PIR image first" for a PIR without pages, and otherwise as the page route does.
    """
    refuse_deleted_pir_for_member(pir, user)
    pages = list_pages_for_pir(pir["id"])
    if pages is None:
        raise HTTPException(status_code=500, detail="Failed to fetch pages")
    if not pages:
        raise HTTPException(status_code=400, detail="Upload the PIR image first")
    return _create_on_page(pages[0], body, user)


@page_router.get("/{pir_page_id}/flags", response_model=FlagListResponse)
def list_page_flags(found: dict = Depends(pir_page_member)) -> FlagListResponse:
    """
    List the live flags drawn on one page, by display order. For a user on its project, or an admin.
    Takes the page (loaded and checked by pir_page_member from the pir_page_id path parameter).
    Returns a FlagListResponse; raises 403 for a user who isn't on its project, 404 for an unknown page and 500 if the list can't be read.
    """
    return _list_response(list_flags_for_page(found["pir_page_id"]))


@page_router.post("/{pir_page_id}/flags", response_model=FlagResponse, status_code=201)
def create_page_flag(
    body: FlagCreate, page: dict = Depends(_flag_writer_on_page), user: UserOut = Depends(current_user)
) -> FlagResponse:
    """
    Add a flag to a page, created by the signed-in user, its area computed from its shape; sketch_x / sketch_y / rotation are its place on the page. For a user on the page's project, or an admin; not a demo user. Nobody adds to a replaced page; only an admin adds to a page of a soft-deleted PIR or property.
    Takes the flag in the body (checked by FlagCreate), the page (loaded by _flag_writer_on_page) and the user.
    Returns 201 with a FlagResponse; raises 400 for a deleted page, PIR or property or a pay item of another project, 403 for a demo user or a user who isn't on the project, 404 for an unknown page and 422 for dimensions or values that break a rule.
    """
    if page["deleted_at"] is not None:
        raise HTTPException(status_code=400, detail=PAGE_DELETED)
    refuse_deleted_chain(page, user, PAGE_CHAIN)
    return _create_on_page(page, body, user)


@page_router.post("/{pir_page_id}/flags/bulk", response_model=FlagListResponse, status_code=201)
def create_page_flags(
    body: FlagBulkCreate, page: dict = Depends(_flag_writer_on_page), user: UserOut = Depends(current_user)
) -> FlagListResponse:
    """
    Add several flags to a page at once, each as POST .../flags adds one: all of them or none (Slice Bulk Measurement B; the workspace's Row and Area tools). For a user on the page's project, or an admin; not a demo user. Nobody adds to a replaced page; only an admin adds to a page of a soft-deleted PIR or property.
    Takes the flags in the body (1 to 100, each checked by FlagCreate), the page (loaded by _flag_writer_on_page) and the user.
    Returns 201 with a FlagListResponse of the new flags, by display order; raises what POST .../flags raises, naming the flag, with nothing added.
    """
    if page["deleted_at"] is not None:
        raise HTTPException(status_code=400, detail=PAGE_DELETED)
    refuse_deleted_chain(page, user, PAGE_CHAIN)
    items = _PayItems()
    rows = []
    for flag in body.flags:
        try:
            rows.append(_new_flag(page, flag, user, items))
        except HTTPException as exc:
            raise _about(flag.display_order, exc) from exc

    created = create_flags(page["pir_page_id"], user.uuid, rows)

    if created is None:
        raise HTTPException(status_code=500, detail="Failed to add the flags")
    if not created:
        # The page was replaced, or a pay item deleted or moved, between the checks and the statement
        for pay_item_id in {row["pay_item_id"] for row in rows}:
            check_pay_item(page["project_id"], pay_item_id)
        raise HTTPException(status_code=400, detail=PAGE_DELETED)

    return _bulk_response(created, "added")


def _about(display_order: int, exc: HTTPException | RequestValidationError) -> HTTPException:
    """
    Name the flag a refusal is about, on a route that writes several.
    Takes the flag's display order and the refusal: an HTTPException, or a 422 in FastAPI's own shape.
    Returns an HTTPException of the same status, its detail "Flag #7: ...".
    """
    if isinstance(exc, HTTPException):
        return HTTPException(status_code=exc.status_code, detail=f"Flag #{display_order}: {exc.detail}")
    problems = "; ".join(error["msg"].removeprefix("Value error, ") for error in exc.errors())
    return HTTPException(status_code=422, detail=f"Flag #{display_order}: {problems}")


def _bulk_response(rows: list[dict[str, Any]], done: str) -> FlagListResponse:
    """
    Wrap the flags a bulk write wrote in the response envelope.
    Takes the flag dicts and what was done to them ("added", "updated").
    Returns the FlagListResponse.
    """
    return FlagListResponse(status="success", message=f"{len(rows)} flag{'' if len(rows) == 1 else 's'} {done}",
                            data=[FlagOut.model_validate(row) for row in rows])


@pir_router.patch("/{pir_id}/flags/bulk", response_model=FlagListResponse)
def update_pir_flags(
    body: FlagBulkUpdate, pir: dict = Depends(_flag_writer_on_pir), user: UserOut = Depends(current_user)
) -> FlagListResponse:
    """
    Change several of a PIR's flags the same way at once, each as PATCH /v1/flags/{flag_id} changes one: all of them or none (Slice Bulk Measurement B; the workspace's templates). For a user on the PIR's project, or an admin; not a demo user. A flag added in the field keeps its mark: it carries none, whatever the patch marks the others.
    Takes the flags' ids (1 to 200) and the patch in the body (FlagBulkUpdate: a flag's own place, number, reported quantity and override are refused), the PIR (loaded by _flag_writer_on_pir) and the user.
    Returns a FlagListResponse of the flags as they now are, by page then display order; raises what the single PATCH raises, naming the flag, with nothing written, 404 for an id that isn't one of the PIR's flags, 400 for a deleted one, and 409 when one of them was changed meanwhile.
    """
    refuse_deleted_pir_for_member(pir, user)
    flag_ids = list(dict.fromkeys(body.flag_ids))
    found = list_flags_by_id(pir["id"], flag_ids)
    if found is None:
        raise HTTPException(status_code=500, detail="Failed to fetch flags")
    if len(found) != len(flag_ids):
        raise HTTPException(status_code=404, detail="Flag not found on this PIR")

    items = _PayItems()
    edits = []
    for flag in found:
        try:
            if flag["deleted_at"] is not None:
                raise HTTPException(status_code=400, detail="Flag is deleted")
            if flag["page_deleted_at"] is not None:
                raise HTTPException(status_code=400, detail=PAGE_DELETED)
            patch = body.patch.model_copy(update={"surveyed_mark": None}) if flag["added_in_field"] else body.patch
            values, _ = _edited(flag, patch, user, items)
        except (HTTPException, RequestValidationError) as exc:
            raise _about(flag["display_order"], exc) from exc
        edits.append((flag, values))

    # A flag of a new classification joins the one bundle open to it, if any; those moving with it don't count
    moving = frozenset(flag["id"] for flag, values in edits if classification(values) != classification(flag))
    neighbours = {}
    for page_id in {flag["pir_page_id"] for flag, _ in edits if flag["id"] in moving}:
        neighbours[page_id] = list_remesh_neighbours(page_id)
        if neighbours[page_id] is None:
            raise HTTPException(status_code=500, detail="Failed to read the page's flags")
    rows = [{**values, "id": flag["id"], "read_at": flag["updated_at"], "target_id": join_target(
        {**values, "id": flag["id"]}, neighbours[flag["pir_page_id"]], moving) if flag["id"] in moving else None}
        for flag, values in edits]

    updated = update_flags(rows, user.uuid)

    if updated is None:
        raise HTTPException(status_code=500, detail="Failed to update the flags")
    if not updated:
        raise HTTPException(status_code=409, detail="One of the flags was changed meanwhile: nothing was updated. Try again.")

    return _bulk_response(updated, "updated")


@router.get("/{flag_id}", response_model=FlagResponse)
def get_flag_record(found: dict = Depends(flag_member)) -> FlagResponse:
    """
    Fetch one flag, soft-deleted or not. For a user on its project, or an admin.
    Takes the flag (loaded and checked by flag_member from the flag_id path parameter).
    Returns a FlagResponse; raises 403 for a user who isn't on its project and 404 for an unknown flag.
    """
    return _response(found, "Flag retrieved")


def _override_change(found: dict[str, Any], changes: dict[str, Any], user: UserOut) -> tuple[dict[str, Any], dict[str, Any], Optional[str]]:
    """
    Read what a PATCH does to a flag's assessability override, taking its two fields out of the changes: set it (with a reason), clear it (null), or leave it.
    Takes the flag, the changes (changed in place) and the user.
    Returns (the assessability fields it adds to the changes, the six override columns, the reason for its flag_edits rows); raises 403 for a user who isn't an OE, RE or admin, 409 for a claimed flag and 422 without a reason, with the survey's assessability sent too, or for a flag never assessed.
    """
    reason = (changes.pop("is_assessable_override_reason", None) or "").strip() or None
    if "is_assessable_override" not in changes:
        if reason is not None:
            raise HTTPException(status_code=422, detail="Send is_assessable_override with its reason")
        return {}, kept_override(found), None
    wanted = changes.pop("is_assessable_override")
    require_roles(found["project_id"], user, OFFICE_ROLES)
    if found["claimed_by_idr_id"] is not None:
        raise HTTPException(status_code=409, detail=f"{CLAIMED}: IDR {found['claimed_by_idr_number']}")
    if "surveyed_is_assessable" in changes or "surveyed_non_assessable_reason" in changes:
        raise HTTPException(status_code=422, detail="Send the survey's assessability or an override of it, not both")
    if wanted is None:
        return cleared_override(found), no_override(), reason
    if changes.get("classification", found["classification"]) not in CONSTRUCTED or found["shape"] == CORNER_QUADRANT:
        raise HTTPException(status_code=422, detail=NOT_OVERRIDABLE)
    if reason is None:
        raise HTTPException(status_code=422, detail="An override needs a reason")
    taken, columns = new_override(found, wanted, reason, user.uuid)
    return taken, columns, reason


def _edited(found: dict[str, Any], body: FlagUpdate, user: UserOut, items: _PayItems) -> tuple[dict[str, Any], Optional[str]]:
    """
    Work out what a PATCH writes: its body merged over the stored flag, checked as a new flag is, with the pay item, override and confirmation that follow (update_flag_record says how).
    Takes the flag, the body, the user and the request's pay-item lookups.
    Returns (the values keyed by column, its area under computed_quantity; the reason for its flag_edits rows, or None); raises as update_flag_record does.
    """
    changes = changes_sent(body, CLEARABLE)
    require_dimensions_with_shape(changes, found["shape"])

    if "reported_quantity" in changes and changes["reported_quantity"] is None:
        changes["quantity_delta_reason"] = None  # back to the computed quantity: no override left to explain

    taken, override, reason = _override_change(found, changes, user)
    changes = {**changes, **taken, **restored_assessability(found, changes)}
    # The stored classification is left out: what the flag is comes from the fields that carry it, or the one sent
    stored = {field: found.get(field, False) if field == "is_tree" else found[field]
              for field in FlagCreate.model_fields if field != "classification"}
    merged = validated(FlagCreate, {**stored, **changes})
    unbilled = merged.is_existing or merged.is_tree
    if unbilled or merged.shape == CORNER_QUADRANT:
        override = no_override()  # never assessed: nothing to override
    elif override["is_assessable_override"] is not None and merged.surveyed_is_assessable != override["is_assessable_override"]:
        raise HTTPException(status_code=409, detail=OVERRIDDEN)
    if merged.shape == CORNER_QUADRANT and found.get("bundled"):
        raise HTTPException(status_code=422, detail=f"{NOT_BUNDLED_MESSAGE}: break up its bundle first")
    if merged.is_existing and not found["is_existing"] and found["claimed_by_idr_id"] is not None:
        raise HTTPException(status_code=409, detail=f"{EXISTING_CLAIMED}: IDR {found['claimed_by_idr_number']}")
    reclassified = merged.classification is not None and merged.classification != found["classification"]
    if reclassified and found["claimed_by_idr_id"] is not None:
        raise HTTPException(status_code=409, detail=f"{CLAIMED}: IDR {found['claimed_by_idr_number']}")
    if unbilled and found.get("bundled") and merged.pay_item_id == found["pay_item_id"]:
        # Without a pay item to lose, the remesh wouldn't take it out of its bundle
        raise HTTPException(status_code=422, detail="Break up its bundle first")
    if reclassified and not unbilled and "pay_item_id" not in changes:
        merged = merged.model_copy(update={"pay_item_id": swapped_pay_item(found, merged, items.default)})
    if merged.pay_item_id is None and not unbilled and (
            merged.shape == CORNER_QUADRANT
            or (found["surveyed_is_assessable"] and not merged.surveyed_is_assessable and "pay_item_id" not in changes)):
        # A corner quadrant without a pay item (pilot sweep #3), or marked non-assessable without one (pilot sweep #2):
        # the one of its thickness
        merged = merged.model_copy(
            update={"pay_item_id": items.default(found["project_id"], merged.surveyed_thickness)}
        )
    _check_flag_pay_item(found["project_id"], merged.pay_item_id, items, new=merged.pay_item_id != found["pay_item_id"])

    values = {**merged.model_dump(), **override, **_added(found, merged, user),
              "computed_quantity": compute_area(merged.shape, merged.dimensions)}
    return values, reason


@router.patch("/{flag_id}", response_model=FlagResponse)
def update_flag_record(
    flag_id: UUID, body: FlagUpdate, found: dict = Depends(_writable_flag), user: UserOut = Depends(current_user)
) -> FlagResponse:
    """
    Change some of a flag. For a user on its project, or an admin; not a demo user. Only an admin changes a soft-deleted flag, or a flag of a soft-deleted page, PIR or property. The body is merged over the stored flag and the whole is checked as a new flag is; the area is computed again. A null clears sketch_x, sketch_y, surveyed_non_assessable_reason, pay_item_id or quantity_delta_reason; on reported_quantity it reverts to the computed quantity and clears quantity_delta_reason; on anything else it counts as not sent. Its measurement follows it in the same statement (Slice Y3b-1); a change of its thickness, assessment or pay item reads its page's flags first, for a bundle it joins. A flag marked non-assessable keeps its pay item; without one, and with no pay_item_id sent, it takes its thickness's (default_pay_item_id), or none; so does a corner quadrant without one. A corner quadrant's classification is forced, and an existing flag's or a tree's (FlagCreate).
    A classification (Simplified Smart PIR) says what the flag is: it swaps the pay item only while that is the old thickness's default (or there is none), never one somebody picked, and a flag that stops being existing or a tree takes the survey's assessability back (crossed out or not). is_assessable_override, for an OE, an RE or an admin, with a reason, says whether it is assessed over the survey, and null gives the survey's value back; while it stands the survey's can't be changed.
    Takes the flag's id as a path parameter, the fields to change in the body, the flag (loaded by _writable_flag) and the user.
    Returns a FlagResponse with the flag as it now is; raises 400 when nothing is sent, the flag or its page, PIR or property is deleted (a user who isn't an admin) or the pay item is another project's, 403 for a demo user or a user who isn't on its project, 404 for an unknown flag and 422 when the merged flag breaks a rule (a new shape needs its dimensions) or a bundled flag would become a corner quadrant (Slice Y5), and 409 for a claimed flag reclassified or overridden, or the survey's assessability changed under an override.
    """
    refuse_deleted_for_member(found, user, "Flag is deleted")
    refuse_deleted_chain(found, user, FLAG_PARENTS)

    values, reason = _edited(found, body, user, _PayItems())
    target = None
    if classification(values) != classification(found) and found["pir_page_id"] is not None:
        # A new classification: the bundle it joins, if exactly one is open to it (Slice Y3b-1)
        neighbours = list_remesh_neighbours(found["pir_page_id"])
        if neighbours is None:
            raise HTTPException(status_code=500, detail="Failed to read the page's flags")
        target = join_target({**values, "id": flag_id}, neighbours)

    row = update_flag(flag_id, values, values["computed_quantity"], user.uuid, target, reason)

    if row is None:
        # The pay item was deleted or moved between the check and the statement
        check_pay_item(found["project_id"], values["pay_item_id"])
        raise HTTPException(status_code=500, detail="Failed to update flag")

    return _response(row, "Flag updated")


def _added(found: dict[str, Any], merged: FlagCreate, user: UserOut) -> dict[str, Any]:
    """
    What a PATCH leaves a flag recording of who added it: kept, or, when it becomes one added in the field or stops being one, as if it were being added now.
    Takes the flag as it is, as it will be and the user.
    Returns {added_by_role, added_flag_confirmed}; raises 403 for a user who isn't an OE, RE or admin taking an unconfirmed one as surveyed (it would bill unconfirmed).
    """
    if merged.added_in_field == found["added_in_field"]:
        return {"added_by_role": found.get("added_by_role"), "added_flag_confirmed": found.get("added_flag_confirmed", False)}
    role = role_on_project(user, found["project_id"])
    if found["added_in_field"] and not found.get("added_flag_confirmed") and not is_office(role):
        raise HTTPException(status_code=403, detail=CONFIRM_FIRST)
    return added_state(merged.added_in_field, role)


@router.post("/{flag_id}/confirm", response_model=FlagResponse)
def confirm_flag_record(
    flag_id: UUID, found: dict = Depends(_writable_flag), user: UserOut = Depends(current_user)
) -> FlagResponse:
    """
    Confirm a flag an inspector added in the field, so it bills (Simplified Smart PIR), written to flag_edits. For an OE or RE on its project, or an admin; not a demo user. Confirming one already confirmed changes nothing.
    Takes the flag's id as a path parameter, the flag (loaded by _writable_flag) and the user.
    Returns a FlagResponse with the flag; raises 400 for a flag that wasn't added in the field, a deleted one or one of a deleted page, PIR or property, 403 for a demo user or a user without the role, 404 for an unknown flag and 409 when it changed meanwhile.
    """
    require_roles(found["project_id"], user, OFFICE_ROLES)
    if found["deleted_at"] is not None:
        raise HTTPException(status_code=400, detail="Flag is deleted")
    refuse_deleted_chain(found, user, FLAG_PARENTS)
    if not found["added_in_field"]:
        raise HTTPException(status_code=400, detail="Only a flag added in the field is confirmed")
    if found["added_flag_confirmed"]:
        return _response(found, "Flag was already confirmed")
    row = confirm_flag(flag_id, user.uuid)
    if row is None:
        raise HTTPException(status_code=409, detail="The flag changed meanwhile; read it again")
    return _response(row, "Flag confirmed")


@router.delete("/{flag_id}", status_code=204, response_class=Response)
def delete_flag_record(flag_id: UUID, found: dict = Depends(_writable_flag), user: UserOut = Depends(current_user)) -> None:
    """
    Delete a flag: a soft delete, with when and by whom (an admin can bring it back). For a user on its project, or an admin; not a demo user. Only an admin deletes a flag of a soft-deleted page, PIR or property. Deleting a flag that is already deleted succeeds and changes nothing.
    Takes the flag's id as a path parameter, the flag (loaded by _writable_flag) and the user.
    Returns nothing (204); raises 400 for a deleted page, PIR or property (a user who isn't an admin), 403 for a demo user or a user who isn't on its project, and 404 for an unknown flag.
    """
    refuse_deleted_chain(found, user, FLAG_PARENTS)
    if found["deleted_at"] is None:
        soft_delete_flag(flag_id, user.uuid)  # None: deleted by someone else meanwhile, the same outcome


@router.post("/{flag_id}/admin/soft-delete", response_model=FlagResponse)
def delete_flag(flag_id: UUID, admin: UserOut = Depends(current_admin)) -> FlagResponse:
    """
    Soft-delete a flag, returning it: as DELETE /v1/flags/{flag_id} does, for an admin. Admins only. Deleting a flag that is already deleted succeeds and changes nothing.
    Takes the flag's id as a path parameter and the signed-in admin.
    Returns a FlagResponse with the deleted flag; raises 403 for a user who isn't an admin and 404 for an unknown flag.
    """
    current = _load_flag(flag_id)

    if current["deleted_at"] is not None:
        return _response(current, "Flag was already deleted")

    row = soft_delete_flag(flag_id, admin.uuid)

    if row is None:
        # Deleted by someone else between the read and the statement: the same outcome
        return _response(_load_flag(flag_id), "Flag was already deleted")

    return _response(row, "Flag deleted")


@router.post("/{flag_id}/admin/undelete", response_model=FlagResponse, dependencies=[Depends(current_admin)])
def undelete_flag_record(flag_id: UUID) -> FlagResponse:
    """
    Bring a soft-deleted flag back, onto its page, which must still be live, with the non-assessable areas deleted with it. Admins only.
    Takes the flag's id as a path parameter.
    Returns a FlagResponse with the restored flag; raises 400 for a flag with no page (one from before pages) or whose page was replaced, 403 for a user who isn't an admin and 404 for an unknown flag or one that isn't deleted.
    """
    current = _load_flag(flag_id)

    if current["deleted_at"] is None:
        raise HTTPException(status_code=404, detail="Flag is not deleted")
    if current["pir_page_id"] is None:
        raise HTTPException(status_code=400, detail="This flag has no page; draw it again")
    if current["page_deleted_at"] is not None:
        raise HTTPException(status_code=400, detail="Its page was replaced")

    row = undelete_flag(flag_id)

    if row is None:
        # Restored by someone else, or its page replaced, meanwhile
        latest = _load_flag(flag_id)
        if latest["page_deleted_at"] is not None:
            raise HTTPException(status_code=400, detail="Its page was replaced")
        raise HTTPException(status_code=404, detail="Flag is not deleted")

    # Read again: the statement's own read sees the flag's areas as they were before it restored them
    return _response(_load_flag(flag_id), "Flag restored")
