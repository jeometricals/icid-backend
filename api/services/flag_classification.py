"""
What a flag is (Simplified Smart PIR), and what a person's change to it means: its classification (constructed_4,
constructed_7, existing or tree; the database works the column out), the pay item a change of classification swaps, an OE,
RE or admin's override of its assessability, a flag added in the field and its confirmation, and how far a bundle's share
of a flag is from the size it was first saved with. The rules only: the routes read and write.
"""

from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Optional
from uuid import UUID

from api.queries.flags import OVERRIDE_TYPES
from api.queries.projects import get_user_roles_on_project
from api.schemas.auth import UserOut
from api.schemas.flag import CONSTRUCTED, FlagCreate
from api.services.flag_area import compute_area
from api.services.flag_pay_items import default_pay_item_id

# Who overrides a flag's assessability and confirms a flag an inspector added (or an admin)
OFFICE_ROLES = ("oe", "re")
# The roles as an added flag records them, the one that counts first
_ROLE_ORDER = ("re", "oe", "inspector")
# A mark that crosses a flag out on the survey: not assessable
CROSS_MARKS = ("cross", "cross_with_number")
# How far a bundle's share of a flag may be from its original size before it warns, in percent
DRIFT_LIMIT_PCT = 25

NOT_OVERRIDABLE = "An existing flag, a tree and a corner quadrant are never assessed: there is nothing to override"
OVERRIDDEN = "Its assessability is overridden: clear the override to change it"
_NO_OVERRIDE = dict.fromkeys(OVERRIDE_TYPES)


def role_on_project(user: UserOut, project_id: str) -> Optional[str]:
    """
    The role a user acts in on a project: admin, or the highest they hold there (re, oe, inspector).
    Takes the signed-in user and the project's id.
    Returns the role, or None for a user who holds none.
    """
    if user.role == "admin":
        return "admin"
    held = get_user_roles_on_project(user.uuid, project_id)
    return next((role for role in _ROLE_ORDER if role in held), None)


def is_office(role: Optional[str]) -> bool:
    """
    Whether a role stands behind a flag by itself, so a flag it adds needs no confirming.
    Takes the role (role_on_project).
    Returns True for an OE, an RE or an admin.
    """
    return role == "admin" or role in OFFICE_ROLES


def added_state(added_in_field: bool, role: Optional[str]) -> dict[str, Any]:
    """
    What a flag records of who added it in the field.
    Takes whether it was added in the field and the role of whoever is adding it.
    Returns {added_by_role, added_flag_confirmed}: None and False for a flag that wasn't.
    """
    if not added_in_field:
        return {"added_by_role": None, "added_flag_confirmed": False}
    return {"added_by_role": role, "added_flag_confirmed": is_office(role)}


def restored_assessability(found: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    """
    The assessability of a flag that stops being existing or a tree (both store it non-assessable): the survey's again,
    not assessable when it is crossed out, assessable otherwise, unless the change says.
    Takes the flag as it is and the changes sent (its classification among them).
    Returns the fields to add to the changes; {} for any other change.
    """
    if changes.get("classification") not in CONSTRUCTED or not (found["is_existing"] or found.get("is_tree")):
        return {}
    if "surveyed_is_assessable" in changes:
        if changes["surveyed_is_assessable"] and "surveyed_non_assessable_reason" not in changes:
            return {"surveyed_non_assessable_reason": None}
        return {}
    crossed = changes.get("surveyed_mark", found["surveyed_mark"]) in CROSS_MARKS
    return {"surveyed_is_assessable": not crossed, "surveyed_non_assessable_reason": "other" if crossed else None}


def swapped_pay_item(found: dict[str, Any], merged: FlagCreate,
                     default: Callable[[str, Optional[str]], Optional[UUID]] = default_pay_item_id) -> Optional[UUID]:
    """
    The pay item of a constructed flag after a change of classification: its new thickness's default when it has none or
    still has its old thickness's default; a pay item somebody picked stays.
    Takes the flag as it was and as it will be, and what looks a thickness's default up (default_pay_item_id, or a request's own that asks once).
    Returns the pay item's id, or None when the project has no one default for it.
    """
    held = found["pay_item_id"]
    if held is not None:
        # A 7" assessed as 4" took the 4" item before the Simplified Smart PIR
        old = {found["surveyed_thickness"], *(("4in",) if found["surveyed_thickness"] == "7in_as_4in" else ())}
        if held not in {default(found["project_id"], thickness) for thickness in old}:
            return held
    return default(found["project_id"], merged.surveyed_thickness)


def kept_override(found: dict[str, Any]) -> dict[str, Any]:
    """
    A flag's override as it stands, to write back with its record.
    Takes the flag.
    Returns its six override columns.
    """
    return {column: found.get(column) for column in OVERRIDE_TYPES}


def no_override() -> dict[str, Any]:
    """
    The six override columns of a flag without one.
    Takes nothing.
    Returns them, each None.
    """
    return dict(_NO_OVERRIDE)


def new_override(found: dict[str, Any], assessable: bool, reason: str, user_id: UUID) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Override a flag's assessability: the value it takes, and what it replaces (the first one's, when it was overridden
    already), for when it is cleared.
    Takes the flag as it is, whether it is assessable now, why (trimmed) and the user's uuid.
    Returns (the assessability and reason it takes, the six override columns).
    """
    if found.get("is_assessable_override") is None:
        before = (found["surveyed_is_assessable"], found["surveyed_non_assessable_reason"])
    else:
        before = (found["assessable_before_override"], found["non_assessable_reason_before_override"])
    taken = {"surveyed_is_assessable": assessable,
             "surveyed_non_assessable_reason": None if assessable else before[1] or "other"}
    return taken, {
        "is_assessable_override": assessable, "is_assessable_override_reason": reason,
        "is_assessable_override_by": user_id, "is_assessable_override_at": datetime.now(timezone.utc),
        "assessable_before_override": before[0], "non_assessable_reason_before_override": before[1],
    }


def cleared_override(found: dict[str, Any]) -> dict[str, Any]:
    """
    What a flag goes back to when its override is cleared.
    Takes the flag.
    Returns the assessability and reason the override replaced; {} for a flag without one.
    """
    if found.get("is_assessable_override") is None:
        return {}
    return {"surveyed_is_assessable": found["assessable_before_override"],
            "surveyed_non_assessable_reason": found["non_assessable_reason_before_override"]}


def share_drift(outer_area: Any, member: dict[str, Any]) -> dict[str, Any]:
    """
    How far a bundle's share of a flag, before deductions, is from the area it was first saved with. A flag from before
    its original dimensions were kept has none, and never warns.
    Takes the bundle's outer area and the member (area_share_fraction, original_dimensions).
    Returns {original_area_sf, drift_pct, drift_warning}: the first two None when not known.
    """
    original = member.get("original_dimensions")
    area = compute_area(original["shape"], original["dimensions"]) if original else Decimal(0)
    if area <= 0:
        return {"original_area_sf": None, "drift_pct": None, "drift_warning": False}
    share = Decimal(str(outer_area)) * Decimal(str(member["area_share_fraction"]))
    drift = (share - area) / area * 100
    return {"original_area_sf": area, "drift_pct": drift.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP),
            "drift_warning": abs(drift) > DRIFT_LIMIT_PCT}
