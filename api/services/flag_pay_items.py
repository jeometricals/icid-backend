"""
The pay item a non-assessable flag takes by default (pilot sweep #2): the contractor builds a non-assessable flag like any
other, so it bills under the sidewalk item of its thickness. Every way a flag becomes non-assessable without a pay item
applies it: its create and PATCH (default_pay_item_id), the Smart PIR import and the sidewalk strip's auto-flip. A
corner quadrant, always non-assessable, takes it the same way (pilot sweep #3); an existing flag and a tree never have
one. A flag created with a classification takes it whether it is assessable or not, and a change of classification swaps
it (Simplified Smart PIR, flag_classification.swapped_pay_item).
Migration 064 gave the flags drawn before this theirs. A detectable warning unit (DWU, pilot sweep #3 D') takes its own item
the same way when it is created without one (default_dwu_pay_item_id).
"""

import logging
from typing import Any, Optional
from uuid import UUID

from api.queries.contract_items import list_project_pay_items_by_number
from api.services.pay_item_units import UnknownUnit, flag_unit, normalize_unit

logger = logging.getLogger(__name__)

# The DDC sidewalk item of each surveyed thickness; a 7" assessed as 4" is built 7", so it takes
# the 7" item (Simplified Smart PIR; the 4" one before)
THICKNESS_PAY_ITEMS = {"4in": "4.13 AAS", "7in": "4.13 BAS", "7in_as_4in": "4.13 BAS"}
# The DDC item a detectable warning unit bills under, and the one unit it is measured in (its area)
DWU_PAY_ITEM = "4.13 DE"
DWU_UNIT = "SF"


def dwu_unit(raw: Optional[str]) -> Optional[str]:
    """
    Tell whether a DWU can be measured in a pay item's unit: only in square feet.
    Takes the pay item's unit as stored (short form, or a seeded row's long one, e.g. "S.F.").
    Returns "SF" when it is that, else None.
    """
    try:
        return DWU_UNIT if normalize_unit(raw or "") == DWU_UNIT else None
    except UnknownUnit:
        return None


def takes_default_pay_item(flag: Any, sent: bool) -> bool:
    """
    Whether a flag being created takes its thickness's pay item: a corner quadrant without one, whatever was sent (pilot
    sweep #3), or, sent without a pay_item_id, a non-assessable flag (pilot sweep #2) or one sent with a classification
    (Simplified Smart PIR). Never an existing flag or a tree.
    Takes the checked flag (a FlagCreate) and whether pay_item_id was sent.
    Returns True or False.
    """
    if flag.is_existing or flag.is_tree or flag.pay_item_id is not None:
        return False
    return flag.shape == "corner_quadrant" or (
        not sent and (not flag.surveyed_is_assessable or flag.classification is not None))


def sole_pay_item(rows: list[dict[str, Any]], item_no: str) -> Optional[UUID]:
    """
    Pick a project's one contract item under an item number, whatever its budget code, in a unit a flag can be measured in.
    Takes the project's pay items (as list_project_pay_items returns them; others' item numbers are ignored) and the number.
    Returns its id, or None when the project has none under it, several, or one in a unit a flag can't be measured in.
    """
    matching = [row for row in rows if row["pay_item_ref"] == item_no]
    if len(matching) != 1 or flag_unit(matching[0]["unit"]) is None:
        return None
    return matching[0]["pay_item_uuid"]


def default_pay_items(rows: list[dict[str, Any]]) -> dict[str, UUID]:
    """
    The pay item a non-assessable flag of each thickness takes by default (sole_pay_item of THICKNESS_PAY_ITEMS).
    Takes all of a project's pay items (as list_project_pay_items returns them).
    Returns {thickness: pay item id}, a thickness left out when the project has no one item for it.
    """
    picked = {thickness: sole_pay_item(rows, item_no) for thickness, item_no in THICKNESS_PAY_ITEMS.items()}
    return {thickness: pay_item for thickness, pay_item in picked.items() if pay_item is not None}


def default_pay_item_id(project_id: str, thickness: Optional[str]) -> Optional[UUID]:
    """
    Find the pay item a non-assessable flag of a thickness takes by default: the project's one contract item under the
    thickness's item number (THICKNESS_PAY_ITEMS), whatever its budget code, in a unit a flag can be measured in.
    Takes the project id and the flag's surveyed thickness.
    Returns the pay item's id, or None when the project has none or several (the flag stays unmapped, and Progress counts
    it for the OE) or they can't be read.
    """
    item_no = THICKNESS_PAY_ITEMS.get(thickness or "")
    if item_no is None:
        return None
    rows = list_project_pay_items_by_number(project_id, item_no)
    if rows is None:
        logger.warning("Default pay item not read: project_id=%s item_no=%s", project_id, item_no)
        return None
    return sole_pay_item(rows, item_no)


def default_dwu_pay_item_id(project_id: str) -> Optional[UUID]:
    """
    Find the pay item a DWU takes by default: the project's one contract item under DWU_PAY_ITEM, whatever its budget
    code, in square feet.
    Takes the project id.
    Returns the pay item's id, or None when the project has none or several, it isn't in SF, or they can't be read.
    """
    rows = list_project_pay_items_by_number(project_id, DWU_PAY_ITEM)
    if rows is None:
        logger.warning("Default pay item not read: project_id=%s item_no=%s", project_id, DWU_PAY_ITEM)
        return None
    if len(rows) != 1 or dwu_unit(rows[0]["unit"]) is None:
        return None
    return rows[0]["pay_item_uuid"]
