"""
What a flag template may hold (Slice Bulk Measurement B): some of a flag PATCH's fields, checked as a flag of its own would be.
"""

from typing import Any

from pydantic import ValidationError

from api.schemas.flag import FlagCreate

# The only fields a template writes: what a flag is and what the survey says of it, never its place, number, pay item,
# reported quantity or override
TEMPLATE_FIELDS = ("shape", "dimensions", "classification", "surveyed_thickness", "surveyed_mark",
                   "surveyed_is_assessable", "surveyed_non_assessable_reason", "defect_codes")
# The flag a template is tried on: a plain surveyed one
_PLAIN_FLAG = {"display_order": 0, "shape": "rectangle", "dimensions": {"L": 5, "W": 5}, "surveyed_mark": "number_only",
               "surveyed_is_assessable": True, "surveyed_thickness": "4in"}


class TemplateError(ValueError):
    """A template's patch that can't be saved; the message says why."""


def clean_template_patch(patch: dict[str, Any]) -> dict[str, Any]:
    """
    Check a template's patch: only TEMPLATE_FIELDS, a shape and its dimensions together, never a corner quadrant (which has its own editor) nor the mark 'none' (an added flag's), and a plain flag it is laid over still a valid one. One that makes a flag assessable clears its non-assessable reason too, so it applies to any flag.
    Takes the patch as sent.
    Returns the fields it writes, as parsed, ready for JSON; raises TemplateError otherwise.
    """
    if not patch:
        raise TemplateError("A template needs at least one field")
    for field in patch:
        if field not in TEMPLATE_FIELDS:
            raise TemplateError(f"Field {field} cannot be in a template")
    for field, value in patch.items():
        if value is None and field != "surveyed_non_assessable_reason":
            raise TemplateError(f"{field} cannot be empty in a template")
    if ("shape" in patch) != ("dimensions" in patch):
        raise TemplateError("A template's shape and dimensions go together")
    if patch.get("shape") == "corner_quadrant":
        raise TemplateError("A corner quadrant can't be a template: measure each one in its editor")
    if patch.get("surveyed_mark") == "none":
        raise TemplateError("surveyed_mark 'none' is only for a flag added in the field: it can't be in a template")
    if patch.get("surveyed_is_assessable") is True:
        patch = {"surveyed_non_assessable_reason": None, **patch}
    try:
        flag = FlagCreate.model_validate({**_PLAIN_FLAG, **patch})
    except ValidationError as exc:
        problem = exc.errors()[0]
        where = ".".join(str(part) for part in problem["loc"])
        raise TemplateError((f"{where}: " if where else "") + problem["msg"].removeprefix("Value error, ")) from exc
    parsed = flag.model_dump(mode="json")
    return {field: parsed[field] for field in TEMPLATE_FIELDS if field in patch}
