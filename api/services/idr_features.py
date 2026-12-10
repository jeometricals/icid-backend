"""
An IDR's detectable warning units (DWUs, pilot sweep #3 D'): which it lists and in what state, what they roll up to per
pay item, and the pay items they make off-limits to manual entry, as idr_segments does for curb segments.

Before approval the list and the rollup are live, read from the features as they are; once approved they are frozen:
the features it claimed, and the from_features quantity rows it wrote.
"""

from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from api.queries.idr_features import list_idr_features
from api.queries.quantities import list_source_quantities
from api.services.idr_flags import CENT, is_frozen


class IdrFeatureError(Exception):
    """An IDR's features couldn't be read."""


def _features(idr: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Read the features an IDR lists (see list_idr_features).
    Takes the IDR dict.
    Returns the feature rows; raises IdrFeatureError when they can't be read.
    """
    rows = list_idr_features(idr["idr_id"], is_frozen(idr))
    if rows is None:
        raise IdrFeatureError("Failed to load the IDR's features")
    return rows


def _counted(feature: dict[str, Any]) -> bool:
    """
    Whether a feature counts for its IDR: attributed to it before approval, claimed by it after.
    Takes the feature row.
    Returns True when it counts.
    """
    return feature["state"] in ("attributed", "claimed")


def _rollup(features: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Sum the DWUs that count per pay item, in SF, rounded to 2 decimal places (halves up), as approval sums them; a
    DWU whose site overrides its pay item (overridden) adds nothing, the override billing instead.
    Takes the feature rows.
    Returns one line per pay item (pay_item_id, pay_item_ref, budget_code, description, unit, amount, feature_count), by item number then budget code.
    """
    lines: dict[UUID, dict[str, Any]] = {}
    for feature in features:
        if not _counted(feature) or feature["amount"] is None or feature.get("overridden"):
            continue
        line = lines.setdefault(feature["pay_item_id"], {
            "pay_item_id": feature["pay_item_id"], "pay_item_ref": feature["pay_item_ref"],
            "budget_code": feature["budget_code"], "description": feature["pay_item_description"],
            "unit": feature["unit"], "amount": Decimal(0), "feature_count": 0,
        })
        line["amount"] += Decimal(feature["amount"])
        line["feature_count"] += 1
    for line in lines.values():
        line["amount"] = line["amount"].quantize(CENT, rounding=ROUND_HALF_UP)
    return sorted(lines.values(), key=lambda line: (line["pay_item_ref"] or "", line["budget_code"] or ""))


def feature_pay_items(idr: dict[str, Any], features: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    An IDR's feature rollup: live before approval, the frozen from_features rows after.
    Takes the IDR dict and its feature rows (unused once it is approved).
    Returns the lines (see _rollup); raises IdrFeatureError when the frozen rows can't be read.
    """
    if not is_frozen(idr):
        return _rollup(features)
    rows = list_source_quantities(idr["idr_id"], "from_features")
    if rows is None:
        raise IdrFeatureError("Failed to load the IDR's feature quantities")
    return rows


def idr_features(idr: dict[str, Any]) -> dict[str, Any]:
    """
    Gather what an IDR's features panel shows: the features with their states, the counts, the rollup and how many counted features add nothing to it.
    Takes the IDR dict.
    Returns the dict an IdrFeatures is made of; raises IdrFeatureError when anything can't be read.
    """
    features = _features(idr)
    states = [feature["state"] for feature in features]
    return {
        "idr_id": idr["idr_id"], "status": idr["status"], "task_order_id": idr.get("task_order_id"),
        "frozen": is_frozen(idr),
        "counts": {
            "attributed": sum(_counted(feature) for feature in features), "excluded": states.count("excluded"),
            "claimed_elsewhere": states.count("claimed_elsewhere"), "total": len(features),
        },
        "features": features,
        "pay_items": feature_pay_items(idr, features),
        "unmapped": sum(_counted(feature) and feature["amount"] is None for feature in features),
    }


def attributed_feature_ids(idr: dict[str, Any]) -> list[UUID]:
    """
    List the features an IDR would claim if it were approved now: those attributed to it.
    Takes the IDR dict (not approved).
    Returns their uuids; raises IdrFeatureError when they can't be read.
    """
    return [feature["feature_id"] for feature in _features(idr) if feature["state"] == "attributed"]


def feature_pay_item_keys(idr: dict[str, Any]) -> set[tuple[str, str]]:
    """
    List the pay items an IDR's features fill, which its reports can't also hold: the item number and budget code of every pay item of a feature that counts for it.
    Takes the IDR dict.
    Returns the (item number, budget code) pairs; raises IdrFeatureError when the features can't be read.
    """
    return {(feature["pay_item_ref"], feature["budget_code"]) for feature in _features(idr)
            if _counted(feature) and feature["pay_item_id"] is not None}


def manual_feature_conflicts(idr: dict[str, Any], pay_items: Any) -> list[str]:
    """
    Find the pay items a report would hold by hand that the IDR's detectable warning units already fill (item number and budget code matched exactly, spaces around them ignored).
    Takes the IDR dict and the report's payItems as sent (anything that isn't a list counts as none).
    Returns a message per such item, in the report's order (empty when there is none); raises IdrFeatureError when the features can't be read.
    """
    entries = [item for item in pay_items if isinstance(item, dict)] if isinstance(pay_items, list) else []
    if not entries:
        return []
    filled = feature_pay_item_keys(idr)
    conflicts = []
    for item in entries:
        key = (str(item.get("itemNo") or "").strip(), str(item.get("budgetCode") or "").strip())
        if key in filled:
            conflicts.append(f"Pay item {key[0]} ({key[1]}) comes from this IDR's detectable warning units; "
                             "remove it from the report, or exclude its DWUs from the IDR")
    return conflicts


def feature_rollup(idr: dict[str, Any]) -> list[dict[str, Any]]:
    """
    An IDR's DWU rollup per pay item: live before approval, the frozen from_features rows after.
    Takes the IDR dict.
    Returns the lines (pay_item_ref, budget_code, description, unit, amount); raises IdrFeatureError when they can't be read.
    """
    return feature_pay_items(idr, [] if is_frozen(idr) else _features(idr))


def export_feature_lines(idr: dict[str, Any]) -> list[dict[str, Any]]:
    """
    Lay an IDR's feature rollup out as pay items for the export, one row per pay item (item number, budget code, amount, unit, description), to print after the curb segments' lines.
    Takes the IDR dict.
    Returns the rows, as a report's payItems are; empty when the rollup is; raises IdrFeatureError when it can't be read.
    """
    lines = feature_rollup(idr)
    return [
        {"itemNo": line["pay_item_ref"], "budgetCode": line["budget_code"],
         "payQuantity": f"{Decimal(line['amount']).quantize(CENT, rounding=ROUND_HALF_UP):f}", "unit": line["unit"],
         "description": line["description"]}
        for line in lines
    ]
