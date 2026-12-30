"""
SQL for which detectable warning units (DWUs, pilot sweep #3 D') an IDR covers: its attribution
(icid.idr_feature_attributions, the overrides) and its claims (features.claimed_by_idr_id, set when it is approved), as
idr_segments is for curb segments.

A DWU is a detectable_warning feature on a sidewalk PIR's page; no other feature type bills. An IDR's DWUs by default are
the live ones on the sites its reports imported (icid.idr_report_sites; none without one); an override excludes one of
those or includes one from elsewhere in its project. Approval claims them: the statement that approves the IDR marks them
constructed, and the one that unlocks or deletes it releases them, as data-modifying CTEs built here. A DWU bills to the
contractor only: the Assessment Summary and the Construction Report's measure never read it.
"""

from typing import Any, Optional
from uuid import UUID

from api.db.runner import run_query
from api.queries.flags import FLAG_UNIT
from api.queries.idr_report_site_pay_items import overridden_sql

# The one feature type that bills (a DWU), as SQL reading a feature ft
IS_DWU = "ft.feature_type = 'detectable_warning'"
# A DWU's quantity in its pay item's unit (ci, its contract item): for a pay item in SF, its reported quantity when it has
# one, else its shape's area (width x depth for a template's rectangle); NULL for any other unit, or without a shape
FEATURE_AMOUNT = f"(CASE WHEN {FLAG_UNIT} = 'SF' THEN COALESCE(ft.reported_quantity, ft.computed_quantity) END)"
# A DWU whose site overrides its pay item in the IDR (Slice X.1), as idr_segments has it for curb segments
_OVERRIDDEN = overridden_sql("i.idr_id", "p.id", "ft.pay_item_id")
# A DWU as an IDR lists it: where it is (its property, and its page), its shape and size, what it is mapped to and what
# it comes to in that unit, whose it is (state: attributed, excluded, claimed by this IDR, or by another) and whether its
# site overrides its pay item (overridden)
_FEATURE_COLUMNS = f"""
            ft.feature_id, pg.pir_id, ft.pir_page_id, pg.page_number, ft.feature_type, ft.shape, ft.dimensions,
            ft.computed_quantity, ft.reported_quantity, ft.label,
            p.id AS property_id, p.kind::text AS property_kind, p.boro::text AS boro, p.block, p.lot, p.address,
            p.intersection_street_1, p.intersection_street_2, p.quadrant::text AS quadrant,
            p.facing_street::text AS facing_street,
            ft.pay_item_id, ci.item_no AS pay_item_ref, ci.budget_code, ci.description AS pay_item_description,
            CASE WHEN ci.contract_item_id IS NULL THEN NULL ELSE {FLAG_UNIT} END AS unit,
            CASE WHEN ci.contract_item_id IS NULL THEN NULL ELSE {FEATURE_AMOUNT} END AS amount,
            a.action AS override, (rs.property_id IS NOT NULL) AS on_imported_site,
            ft.claimed_by_idr_id, claimer.idr_number AS claimed_by_idr_number, ft.constructed_on, ft.deleted_at,
            {_OVERRIDDEN} AS overridden,
            CASE
                WHEN ft.claimed_by_idr_id = i.idr_id THEN 'claimed'
                WHEN ft.claimed_by_idr_id IS NOT NULL THEN 'claimed_elsewhere'
                WHEN a.action = 'exclude' THEN 'excluded'
                ELSE 'attributed'
            END AS state"""
# From an IDR (i) to every DWU of its project, with what an IDR's list reads of each
_FROM = f"""
        FROM icid.idrs i
        JOIN icid.properties p ON p.project_id = i.project_id
        JOIN icid.pirs pir ON pir.property_id = p.id
        JOIN icid.pir_pages pg ON pg.pir_id = pir.id
        JOIN icid.features ft ON ft.pir_page_id = pg.pir_page_id AND {IS_DWU}
        LEFT JOIN icid.idr_feature_attributions a ON a.idr_id = i.idr_id AND a.feature_id = ft.feature_id
        LEFT JOIN icid.idr_report_sites rs ON rs.idr_id = i.idr_id AND rs.property_id = p.id
        LEFT JOIN icid.contract_items ci ON ci.contract_item_id = ft.pay_item_id
        LEFT JOIN icid.idrs claimer ON claimer.idr_id = ft.claimed_by_idr_id"""
# A DWU drawn now: it, its page, its PIR and its property are live
_LIVE = "ft.deleted_at IS NULL AND pg.deleted_at IS NULL AND pir.deleted_at IS NULL AND p.deleted_at IS NULL"
# Which of an IDR's project's DWUs it lists: before approval, the live ones on the sites its reports imported or
# included; once approved, those it claimed (whatever has happened to them since)
_IN_SCOPE = f"({_LIVE} AND (rs.property_id IS NOT NULL OR a.action = 'include'))"
_CLAIMED = "ft.claimed_by_idr_id = i.idr_id"
_ORDER = """
        ORDER BY COALESCE(p.address, p.intersection_street_1 || ' & ' || p.intersection_street_2), p.quadrant,
                 pg.page_number, ft.created_at, ft.feature_id"""
# A DWU drawn now, for a statement elsewhere reading ft, pg, pir and p as this module does
LIVE_FEATURE = f"({IS_DWU} AND {_LIVE})"
# The DWUs of a project an open IDR has attributed to it and none has claimed, each once: in its scope and not excluded.
# A subquery, its one parameter the project id (the progress rollup's in flight).
IN_FLIGHT_FEATURE_IDS = (
    "\n        SELECT DISTINCT ft.feature_id" + _FROM
    + "\n        WHERE i.project_id = %s AND i.deleted_at IS NULL"
    + " AND i.status IN ('draft', 'submitted', 'stage1_review', 'stage2_review')"
    + f"\n          AND {_IN_SCOPE} AND a.action IS DISTINCT FROM 'exclude' AND ft.claimed_by_idr_id IS NULL"
)
# One property's DWUs by IDR, as idr_segments.PROPERTY_SEGMENT_LINES lists its curb segments (overridden ones left out).
# A subquery, its one parameter the property's id.
PROPERTY_FEATURE_LINES = (
    "\n        SELECT i.idr_id, 'features' AS source, ft.feature_id AS element_id, ci.contract_item_id, ci.item_no,"
    + f" ci.budget_code, ci.description, {FLAG_UNIT} AS unit, {FEATURE_AMOUNT} AS amount" + _FROM
    + f"\n        WHERE p.id = %s AND i.deleted_at IS NULL AND ci.contract_item_id IS NOT NULL AND NOT {_OVERRIDDEN}"
    + f"\n          AND ((i.status = 'approved' AND {_CLAIMED})"
    + "\n               OR (i.status IN ('draft', 'submitted', 'stage1_review', 'stage2_review')"
    + f" AND {_IN_SCOPE} AND a.action IS DISTINCT FROM 'exclude' AND ft.claimed_by_idr_id IS NULL))"
)


def list_idr_features(idr_id: UUID, claimed_only: bool) -> Optional[list[dict[str, Any]]]:
    """
    Fetch the DWUs an IDR lists: before approval, the live DWUs in its scope (on the sites its reports imported, or included by an override), each with its state; once approved, the DWUs it claimed.
    Takes the IDR's uuid and whether to list only the DWUs it claimed (an approved IDR).
    Returns the DWU dicts (see _FEATURE_COLUMNS) by site, page and drawing order; [] for an unknown IDR; None on failure.
    """
    sql = (
        "\n        SELECT" + _FEATURE_COLUMNS + _FROM
        + f"\n        WHERE i.idr_id = %s AND {_CLAIMED if claimed_only else _IN_SCOPE}"
        + _ORDER + ";"
    )
    return run_query(sql, (idr_id,))


def get_project_feature(feature_id: UUID) -> Optional[dict[str, Any]]:
    """
    Fetch a feature as an IDR's override checks it: its type, its project, its claim and whether it or anything above it is deleted.
    Takes the feature's uuid.
    Returns {feature_id, feature_type, project_id, claimed_by_idr_id, claimed_by_idr_number, deleted (bool)}, or None when there is no such feature.
    """
    sql = """
        SELECT ft.feature_id, ft.feature_type, p.project_id, ft.claimed_by_idr_id, c.idr_number AS claimed_by_idr_number,
               (ft.deleted_at IS NOT NULL OR pg.deleted_at IS NOT NULL OR pir.deleted_at IS NOT NULL
                OR p.deleted_at IS NOT NULL) AS deleted
        FROM icid.features ft
        JOIN icid.pir_pages pg ON pg.pir_page_id = ft.pir_page_id
        JOIN icid.pirs pir ON pir.id = pg.pir_id
        JOIN icid.properties p ON p.id = pir.property_id
        LEFT JOIN icid.idrs c ON c.idr_id = ft.claimed_by_idr_id
        WHERE ft.feature_id = %s;
    """
    rows = run_query(sql, (feature_id,))
    return rows[0] if rows else None


def feature_in_default_scope(idr_id: UUID, feature_id: UUID) -> Optional[bool]:
    """
    Whether a DWU is on one of the sites an IDR's reports imported, so the IDR holds it without an override.
    Takes the IDR's and the feature's uuids.
    Returns True or False, or None on failure.
    """
    sql = """
        SELECT EXISTS (
            SELECT 1
            FROM icid.idr_report_sites rs
            JOIN icid.pirs pir ON pir.property_id = rs.property_id
            JOIN icid.pir_pages pg ON pg.pir_id = pir.id
            JOIN icid.features ft ON ft.pir_page_id = pg.pir_page_id
            WHERE rs.idr_id = %s AND ft.feature_id = %s
        ) AS in_scope;
    """
    rows = run_query(sql, (idr_id, feature_id))
    return rows[0]["in_scope"] if rows else None


def set_feature_attribution(idr_id: UUID, feature_id: UUID, action: str, set_by: UUID) -> Optional[dict[str, Any]]:
    """
    Record an override of an IDR's attribution of a DWU, replacing any it had.
    Takes the IDR's and the feature's uuids, the action ('exclude' or 'include') and the uuid of the user setting it.
    Returns the override row, or None on failure.
    """
    sql = """
        INSERT INTO icid.idr_feature_attributions (idr_id, feature_id, action, set_by)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (idr_id, feature_id) DO UPDATE
        SET action = EXCLUDED.action, set_by = EXCLUDED.set_by, set_at = now()
        RETURNING idr_id, feature_id, action, set_by, set_at;
    """
    rows = run_query(sql, (idr_id, feature_id, action, set_by))
    return rows[0] if rows else None


def clear_feature_attribution(idr_id: UUID, feature_id: UUID) -> Optional[int]:
    """
    Drop an IDR's override of a DWU, so its default holds again.
    Takes the IDR's and the feature's uuids.
    Returns how many overrides were dropped (0 or 1), or None on failure.
    """
    sql = """
        WITH dropped AS (
            DELETE FROM icid.idr_feature_attributions
            WHERE idr_id = %s AND feature_id = %s
            RETURNING 1
        )
        SELECT count(*) AS dropped FROM dropped;
    """
    rows = run_query(sql, (idr_id, feature_id))
    return rows[0]["dropped"] if rows else None


def claimed_feature_ids(idr_id: UUID) -> Optional[list[UUID]]:
    """
    List the DWUs an IDR has claimed.
    Takes the IDR's uuid.
    Returns their uuids (empty when it has none), or None on failure.
    """
    rows = run_query("SELECT feature_id FROM icid.features WHERE claimed_by_idr_id = %s ORDER BY feature_id;", (idr_id,))
    return None if rows is None else [row["feature_id"] for row in rows]


# The feature uuids an admin_delete note lists, from a SQL expression holding the note (text, or NULL)
RELEASED_FEATURE_IDS = (
    "SELECT jsonb_array_elements_text(COALESCE({note}, '{{}}')::jsonb -> 'released_feature_ids')::uuid"
)


def released_feature_claims(idr_id: UUID) -> Optional[dict[str, Any]]:
    """
    Read which DWUs a deleted IDR's delete released (its latest admin_delete audit row's note: {"released_feature_ids": [...]}), and which of those another IDR has claimed since.
    Takes the IDR's uuid.
    Returns {released (uuids), taken: [{feature_id, claimed_by_idr_id, claimed_by_idr_number}]}; both empty when there is no record; None on failure.
    """
    sql = f"""
        WITH record AS (
            SELECT a.note
            FROM icid.idr_audit a
            WHERE a.idr_id = %s AND a.action = 'admin_delete' AND a.from_status <> 'deleted'
            ORDER BY a.created_at DESC
            LIMIT 1
        ),
        released AS (
            {RELEASED_FEATURE_IDS.format(note="(SELECT note FROM record)")} AS feature_id
        )
        SELECT
            ARRAY(SELECT feature_id FROM released) AS released,
            COALESCE((
                SELECT jsonb_agg(jsonb_build_object(
                    'feature_id', ft.feature_id, 'claimed_by_idr_id', ft.claimed_by_idr_id,
                    'claimed_by_idr_number', c.idr_number))
                FROM released r
                JOIN icid.features ft ON ft.feature_id = r.feature_id
                JOIN icid.idrs c ON c.idr_id = ft.claimed_by_idr_id
                WHERE ft.claimed_by_idr_id <> %s
            ), '[]'::jsonb) AS taken;
    """
    rows = run_query(sql, (idr_id, idr_id))
    return rows[0] if rows else None


def claim_features_cte(idrs: str, feature_ids: Optional[str] = None) -> str:
    """
    Write the CTE that claims DWUs for the IDR a statement approves: each still unclaimed is marked constructed, on the IDR's report_date. One another IDR claimed meanwhile is left alone, so a DWU is only ever claimed once; a feature that isn't a DWU is never claimed.
    Takes the name of a CTE defined earlier in the statement holding the IDR (idr_id, report_date; written here, never from a request), and the SQL that lists the features' uuids (written here too; None takes them as one uuid[] parameter).
    Returns the CTE (claimed_features, the uuids it claimed), to append to the statement's WITH list.
    """
    ids = "SELECT unnest(%s::uuid[])" if feature_ids is None else feature_ids
    return f"""
        claimed_features AS (
            UPDATE icid.features ft
            SET claimed_by_idr_id = i.idr_id, constructed_on = i.report_date
            FROM {idrs} i
            WHERE ft.feature_id IN ({ids}) AND ft.claimed_by_idr_id IS NULL AND {IS_DWU}
            RETURNING ft.feature_id
        )"""


def release_features_cte(idrs: str) -> str:
    """
    Write the CTE that releases every DWU claimed by the IDR a statement unlocks or deletes, so any IDR can be attributed them again.
    Takes the name of a CTE defined earlier in the statement holding the IDR (idr_id).
    Returns the CTE (released_features, the uuids it released), to append to the statement's WITH list; no parameters.
    """
    return f"""
        released_features AS (
            UPDATE icid.features ft
            SET claimed_by_idr_id = NULL, constructed_on = NULL
            FROM {idrs} i
            WHERE ft.claimed_by_idr_id = i.idr_id
            RETURNING ft.feature_id
        )"""


def reclaim_feature_ids_sql(target: str) -> str:
    """
    The SQL listing the DWUs an un-deleted IDR claims again: those its delete released, as its audit row recorded them.
    Takes the name of the statement's CTE holding the deleted IDR's audit note (column note_before).
    Returns the SELECT, for claim_features_cte.
    """
    return RELEASED_FEATURE_IDS.format(note=f"(SELECT note_before FROM {target})")


def insert_feature_quantities_cte(idrs: str, claimed: str = "claimed_features") -> str:
    """
    Write the CTE that inserts an IDR's from_features quantity rows: the DWUs it just claimed, their areas (a reported quantity over the drawn one) summed per pay item in SF and rounded to 2 decimal places, as report type PIR_FEATURES. A DWU without a pay item, with one in another unit, without a shape, or whose site overrides its pay item in the IDR (the override bills instead) adds nothing.
    Takes the names of two CTEs defined earlier in the statement (written here, never from a request): the one holding the IDR (idr_id, project_id, report_date, reporter_uuid) and the one listing the DWUs it claimed (feature_id).
    Returns the CTE (feature_quantities), to append to the statement's WITH list; no parameters.
    """
    return f"""
        feature_quantities AS (
            INSERT INTO icid.quantities (
                project_id, idr_id, report_date, reporter_uuid, report_type, pay_item_ref, budget_code, description,
                amount, unit, source
            )
            SELECT i.project_id, i.idr_id, i.report_date, i.reporter_uuid, 'PIR_FEATURES', ci.item_no, ci.budget_code,
                   ci.description, round(sum({FEATURE_AMOUNT}), 2), 'SF', 'from_features'
            FROM {idrs} i
            JOIN icid.features ft ON ft.feature_id IN (SELECT feature_id FROM {claimed})
            JOIN icid.pir_pages pg ON pg.pir_page_id = ft.pir_page_id
            JOIN icid.pirs pir ON pir.id = pg.pir_id
            JOIN icid.contract_items ci ON ci.contract_item_id = ft.pay_item_id
            WHERE {FEATURE_AMOUNT} IS NOT NULL AND NOT {overridden_sql("i.idr_id", "pir.property_id", "ft.pay_item_id")}
            GROUP BY i.project_id, i.idr_id, i.report_date, i.reporter_uuid, ci.contract_item_id
            RETURNING quantity_id
        )"""
