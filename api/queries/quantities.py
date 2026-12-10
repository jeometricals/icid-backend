"""
SQL for icid.quantities, the pay-item quantities of approved IDRs.

list_quantities reads a project's rows for the quantities endpoint.

An IDR's rows change with the IDR, never on their own: there are no multi-statement transactions, so the delete and
the inserts ride along in the statement that approves, unlocks or deletes it, as data-modifying CTEs. The CTEs here
are the one source of them; replace_quantities runs them on their own, for an IDR that is already approved.

A row's source is 'manual' (a pay item of one of the IDR's reports, handed over as JSON), 'from_flags' (the flags
the IDR claimed at approval, summed per pay item in the statement itself; migration 037), 'from_segments' (its curb
segments, likewise; 044), 'from_features' (its detectable warning units, likewise; 066) or 'from_sites' (the pay items
entered on its sites, per report and pay item; idr_report_site_pay_items.insert_site_quantities_cte, 054).
"""

from datetime import date
from typing import Any, Optional
from uuid import UUID

from psycopg.types.json import Jsonb

from api.db.runner import run_query
from api.queries.flags import FLAG_AMOUNT, FLAG_UNIT, QUANTITY_LATERALS
from api.queries.idr_report_site_pay_items import overridden_sql

# What one quantity row carries besides its IDR, as the statement reads it out of the JSON it is handed
QUANTITY_FIELDS = """
                project_id text,
                report_date date,
                reporter_uuid uuid,
                report_type text,
                pay_item_ref text,
                budget_code text,
                description text,
                amount numeric,
                unit text
"""


def delete_quantities_cte(idrs: str, manual_only: bool = False) -> str:
    """
    Write the CTE that deletes the quantity rows of the IDR a statement is working on: every one, or only its reports' (manual) ones.
    Takes the name of a CTE defined earlier in that statement (written here, never from a request) whose idr_id column holds the IDR: "moved" in a statement that moves an IDR, so nothing is deleted unless the IDR did move; and whether to leave its from_flags rows alone.
    Returns the CTE, to append to the statement's WITH list; it takes no parameters.
    """
    manual = " AND source = 'manual'" if manual_only else ""
    return f"""
        deleted_quantities AS (
            DELETE FROM icid.quantities
            WHERE idr_id IN (SELECT idr_id FROM {idrs}){manual}
        )"""


def insert_quantities_cte(idrs: str) -> str:
    """
    Write the CTE that inserts an IDR's quantity rows from a JSON array, each row taking the IDR the statement is working on.
    Takes the name of a CTE defined earlier in that statement (see delete_quantities_cte): when it holds no IDR, nothing is inserted.
    Returns the CTE, to append to the statement's WITH list; it takes one parameter, the rows (see quantity_rows_json).
    """
    return f"""
        inserted_quantities AS (
            INSERT INTO icid.quantities (
                project_id, idr_id, report_date, reporter_uuid, report_type, pay_item_ref, budget_code, description,
                amount, unit
            )
            SELECT q.project_id, i.idr_id, q.report_date, q.reporter_uuid, q.report_type, q.pay_item_ref,
                   q.budget_code, q.description, q.amount, q.unit
            FROM jsonb_to_recordset(%s) AS q({QUANTITY_FIELDS})
            CROSS JOIN {idrs} i
            RETURNING quantity_id
        )"""


def replace_quantities_ctes(idrs: str, manual_only: bool = False) -> str:
    """
    Write the two CTEs that replace an IDR's quantity rows: every row it has (or only its manual ones) goes, and the rows handed over come in.
    Takes the name of a CTE defined earlier in the statement (see delete_quantities_cte) and whether to leave its from_flags rows alone.
    Returns the CTEs, comma-separated, to append to the statement's WITH list; they take one parameter, the rows.
    """
    return f"{delete_quantities_cte(idrs, manual_only)},{insert_quantities_cte(idrs)}"


def insert_flag_quantities_cte(idrs: str, claimed: str = "claimed_flags") -> str:
    """
    Write the CTE that inserts an IDR's from_flags quantity rows: the flags it just claimed, summed per pay item in each pay item's unit (FLAG_AMOUNT) and rounded to 2 decimal places, as report type PIR_FLAGS. A flag without a pay item, one whose unit a flag can't measure, or one whose site overrides its pay item in the IDR (the override bills instead) adds nothing.
    Takes the names of two CTEs defined earlier in the statement (written here, never from a request): the one holding the IDR (idr_id, project_id, report_date, reporter_uuid) and the one listing the flags it claimed (id).
    Returns the CTE (flag_quantities), to append to the statement's WITH list; no parameters.
    """
    return f"""
        flag_quantities AS (
            INSERT INTO icid.quantities (
                project_id, idr_id, report_date, reporter_uuid, report_type, pay_item_ref, budget_code, description,
                amount, unit, source
            )
            SELECT i.project_id, i.idr_id, i.report_date, i.reporter_uuid, 'PIR_FLAGS', ci.item_no, ci.budget_code,
                   ci.description, round(sum({FLAG_AMOUNT}), 2), {FLAG_UNIT}, 'from_flags'
            FROM {idrs} i
            JOIN icid.flags f ON f.id IN (SELECT id FROM {claimed})
            JOIN icid.pirs fpir ON fpir.id = f.pir_id
            JOIN icid.contract_items ci ON ci.contract_item_id = f.pay_item_id{QUANTITY_LATERALS}
            WHERE {FLAG_AMOUNT} IS NOT NULL AND NOT {overridden_sql("i.idr_id", "fpir.property_id", "f.pay_item_id")}
            GROUP BY i.project_id, i.idr_id, i.report_date, i.reporter_uuid, ci.contract_item_id
            RETURNING quantity_id
        )"""


def quantity_rows_json(rows: list[dict[str, Any]]) -> Jsonb:
    """
    Ready quantity rows for the statement: as a JSON array, the date, the uuid and the amount as text.
    Takes the rows (each with project_id, report_date, reporter_uuid, report_type, pay_item_ref, budget_code,
    description, amount and unit).
    Returns the Jsonb parameter.
    """
    return Jsonb([
        {
            "project_id": row["project_id"],
            "report_date": row["report_date"].isoformat(),
            "reporter_uuid": str(row["reporter_uuid"]),
            "report_type": row["report_type"],
            "pay_item_ref": row["pay_item_ref"],
            "budget_code": row["budget_code"],
            "description": row["description"],
            "amount": str(row["amount"]),
            "unit": row["unit"],
        }
        for row in rows
    ])


def replace_quantities(idr_id: UUID, rows: list[dict[str, Any]]) -> Optional[int]:
    """
    Replace an IDR's manual quantity rows with a new set, in one statement: the rows its reports gave are deleted and the given ones inserted; its from_flags rows are left alone. Nothing about the IDR is checked: it is for an IDR already approved (the backfill).
    Takes the IDR uuid and the new rows (see quantity_rows_json); an empty list leaves the IDR with none.
    Returns how many rows were inserted, or None on failure.
    """
    sql = f"""
        WITH given AS (
            SELECT %s::uuid AS idr_id
        ),{replace_quantities_ctes("given", manual_only=True)}
        SELECT COUNT(*) AS inserted
        FROM inserted_quantities;
    """
    result = run_query(sql, (idr_id, quantity_rows_json(rows)))
    return result[0]["inserted"] if result else None


def list_source_quantities(idr_id: UUID, source: str) -> Optional[list[dict[str, Any]]]:
    """
    Fetch the pay-item rollup an approved IDR wrote from its drawings: its quantity rows of one source, as frozen at approval.
    Takes the IDR's uuid and the source ('from_flags', 'from_segments' or 'from_features').
    Returns the rows (pay_item_ref, budget_code, description, unit, amount) by item number then budget code; empty for an IDR without any; None on failure.
    """
    sql = """
        SELECT pay_item_ref, budget_code, description, unit, amount
        FROM icid.quantities
        WHERE idr_id = %s AND source = %s
        ORDER BY pay_item_ref NULLS LAST, budget_code;
    """
    return run_query(sql, (idr_id, source))


def list_flag_quantities(idr_id: UUID) -> Optional[list[dict[str, Any]]]:
    """
    Fetch the pay-item rollup an approved IDR wrote from its flags: its from_flags quantity rows, as frozen at approval.
    Takes the IDR's uuid.
    Returns the rows (see list_source_quantities); None on failure.
    """
    return list_source_quantities(idr_id, "from_flags")


def list_quantities(
    project_id: str,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    pay_items: Optional[list[str]] = None,
    budget_codes: Optional[list[str]] = None,
    report_types: Optional[list[str]] = None,
    reporter_uuid: Optional[UUID] = None,
    limit: Optional[int] = None,
) -> Optional[list[dict[str, Any]]]:
    """
    List a project's quantity rows, newest work date first and by item number within a day, each with its IDR's number and its inspector's name. Rows of a deleted IDR are left out, should any remain.
    Takes the project id and the optional filters, all of which must hold (any left as None is not applied): the first and last work dates (inclusive), the item numbers, the budget codes and the report types (each matching any in its list), the inspector's uuid, and the most rows to return.
    Returns a list of row dicts (empty if none match), or None on failure.
    """
    conditions, params = _quantity_filters(
        project_id, date_from, date_to, pay_items, budget_codes, report_types, reporter_uuid
    )

    if limit is not None:
        params.append(limit)

    sql = f"""
        SELECT
            q.quantity_id,
            q.idr_id,
            i.idr_number,
            q.report_date,
            q.reporter_uuid,
            NULLIF(concat_ws(' ', u.first_name, u.last_name), '') AS reporter_name,
            q.report_type,
            q.pay_item_ref,
            q.budget_code,
            q.description,
            q.amount,
            q.unit
        FROM icid.quantities q
        JOIN icid.idrs i ON i.idr_id = q.idr_id
        LEFT JOIN icid.users u ON u.uuid = q.reporter_uuid
        WHERE {' AND '.join(conditions)}
        ORDER BY q.report_date DESC, q.pay_item_ref ASC NULLS LAST, q.quantity_id
        {'LIMIT %s' if limit is not None else ''};
    """
    return run_query(sql, tuple(params))


def list_quantities_with_budget(
    project_id: str,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    pay_items: Optional[list[str]] = None,
    budget_codes: Optional[list[str]] = None,
    report_types: Optional[list[str]] = None,
    reporter_uuid: Optional[UUID] = None,
) -> Optional[list[dict[str, Any]]]:
    """
    Sum a project's quantity rows per pay item and budget code, each with the contract item that has that key (its bid quantity and unit price), by budget code then item number. Rows no contract item matches are summed too, per unit, and marked unbudgeted.
    Takes the project id and list_quantities' filters, which narrow the rows summed (the contract items are never filtered).
    Returns a list of row dicts (pay_item_ref, budget_code, description, unit, actual_quantity, budgeted_quantity, unit_price, unbudgeted), empty if no row matches, or None on failure.
    """
    conditions, params = _quantity_filters(
        project_id, date_from, date_to, pay_items, budget_codes, report_types, reporter_uuid
    )

    sql = f"""
        SELECT
            q.pay_item_ref,
            q.budget_code,
            COALESCE(c.description, MAX(q.description)) AS description,
            COALESCE(c.unit, MAX(q.unit)) AS unit,
            SUM(q.amount) AS actual_quantity,
            c.bid_quantity AS budgeted_quantity,
            c.bid_unit_price AS unit_price,
            (c.contract_item_id IS NULL) AS unbudgeted
        FROM icid.quantities q
        JOIN icid.idrs i ON i.idr_id = q.idr_id
        LEFT JOIN icid.contract_items c
               ON c.project_id = q.project_id AND c.item_no = q.pay_item_ref AND c.budget_code = q.budget_code
        WHERE {' AND '.join(conditions)}
        GROUP BY q.pay_item_ref, q.budget_code, c.contract_item_id,
                 CASE WHEN c.contract_item_id IS NULL THEN q.unit END
        ORDER BY q.budget_code ASC NULLS LAST, q.pay_item_ref ASC NULLS LAST, unit ASC NULLS LAST;
    """
    return run_query(sql, tuple(params))


def _quantity_filters(
    project_id: str,
    date_from: Optional[date],
    date_to: Optional[date],
    pay_items: Optional[list[str]],
    budget_codes: Optional[list[str]],
    report_types: Optional[list[str]],
    reporter_uuid: Optional[UUID],
) -> tuple[list[str], list[Any]]:
    """
    Write the WHERE conditions that pick a project's quantity rows (q) of IDRs that aren't deleted (i).
    Takes the project id and the optional filters (see list_quantities); any left as None is not applied.
    Returns (the conditions, to join with AND, and their parameters in order).
    """
    conditions = ["q.project_id = %s", "i.deleted_at IS NULL"]
    params: list[Any] = [project_id]

    if date_from is not None:
        conditions.append("q.report_date >= %s")
        params.append(date_from)

    if date_to is not None:
        conditions.append("q.report_date <= %s")
        params.append(date_to)

    if pay_items is not None:
        conditions.append("q.pay_item_ref = ANY(%s)")
        params.append(list(pay_items))

    if budget_codes is not None:
        conditions.append("q.budget_code = ANY(%s)")
        params.append(list(budget_codes))

    if report_types is not None:
        conditions.append("q.report_type = ANY(%s)")
        params.append(list(report_types))

    if reporter_uuid is not None:
        conditions.append("q.reporter_uuid = %s")
        params.append(reporter_uuid)

    return conditions, params
