from datetime import date
from typing import Any, Optional, Union
from uuid import UUID

from psycopg.errors import UniqueViolation

from api.db.runner import run_query
from api.queries.idr_audit import AUDIT_CTE
from api.queries.assessment_clip_audits import clips_json, delete_clips_cte, replace_clips_ctes
from api.queries.idr_features import (
    claim_features_cte,
    insert_feature_quantities_cte,
    reclaim_feature_ids_sql,
    release_features_cte,
)
from api.queries.idr_flags import claim_flags_cte, reclaim_ids_sql, release_flags_cte, released_note
from api.queries.idr_segments import (
    claim_segments_cte,
    insert_segment_quantities_cte,
    reclaim_segment_ids_sql,
    release_segments_cte,
)
from api.queries.idr_report_site_pay_items import dropped_overrides_cte, insert_site_quantities_cte
from api.queries.idr_reports import REPORT_DATA_WITH_IDS
from api.queries.quantities import (
    delete_quantities_cte,
    insert_flag_quantities_cte,
    quantity_rows_json,
    replace_quantities_ctes,
)

IDR_COLUMNS = """
    idr_id,
    project_id,
    reporter_uuid,
    report_date,
    work_start_time,
    work_end_time,
    inspector_start_time,
    inspector_end_time,
    temp_low,
    temp_high,
    weather_am,
    weather_pm,
    total_pages,
    has_dismissed_auto_general,
    status,
    submitted_at,
    created_at,
    updated_at,
    inspector_signature_path,
    inspector_signed_at,
    idr_number,
    stage1_reviewer_uuid,
    stage1_accepted_at,
    stage1_reviewed_at,
    re_reviewer_uuid,
    stage2_accepted_at,
    re_signature_path,
    re_signed_at,
    return_reason,
    returned_from,
    deleted_at,
    deleted_by,
    task_order_id,
    last_unlocked_at,
    last_unlocked_by
"""

# What the IDR lists add to each row (FROM icid.idrs i): its report count, whether it holds a General, the types of
# its reports (each once) and the names of its inspector, its reviewers and the admin who last unlocked it
IDR_LIST_EXTRAS = """
            ARRAY(
                SELECT DISTINCT r.report_type
                FROM icid.idr_reports r
                WHERE r.idr_id = i.idr_id
            ) AS report_types,
            (
                SELECT COUNT(*)
                FROM icid.idr_reports r
                WHERE r.idr_id = i.idr_id
            ) AS report_count,
            EXISTS (
                SELECT 1
                FROM icid.idr_reports r
                WHERE r.idr_id = i.idr_id AND r.report_type = 'GEN' AND r.is_addendum = false
            ) AS has_general,
            (
                SELECT NULLIF(concat_ws(' ', u.first_name, u.last_name), '')
                FROM icid.users u
                WHERE u.uuid = i.reporter_uuid
            ) AS reporter_name,
            (
                SELECT NULLIF(concat_ws(' ', u.first_name, u.last_name), '')
                FROM icid.users u
                WHERE u.uuid = i.stage1_reviewer_uuid
            ) AS stage1_reviewer_name,
            (
                SELECT NULLIF(concat_ws(' ', u.first_name, u.last_name), '')
                FROM icid.users u
                WHERE u.uuid = i.re_reviewer_uuid
            ) AS re_reviewer_name,
            (
                SELECT NULLIF(concat_ws(' ', u.first_name, u.last_name), '')
                FROM icid.users u
                WHERE u.uuid = i.last_unlocked_by
            ) AS last_unlocked_by_name
"""

# The project roles that see each review queue
QUEUE_ROLES = {"submitted": ["oe", "re"], "stage1_review": ["oe", "re"], "stage2_review": ["re"]}


class IdrNumberTakenError(Exception):
    """The IDR number is already used by another IDR on the project that isn't deleted."""


class IdrSlotTakenError(Exception):
    """A deleted IDR can't come back: another IDR now holds its day (project, reporter and date) or its IDR number."""


def create_idr(
    project_id: str, reporter_uuid: UUID, report_date: date, task_order_id: Optional[UUID] = None
) -> Optional[list[dict[str, Any]]]:
    """
    Insert a new draft IDR unless one already exists for this project, reporter and date.
    Takes the project id, the reporter's user uuid, the report date and its task order (None for none; checked by the route to be a live one of the project).
    Returns a one-row list with the new IDR, an empty list if that day's IDR already exists, or None on failure.
    """
    sql = f"""
        INSERT INTO icid.idrs (project_id, reporter_uuid, report_date, task_order_id)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT DO NOTHING
        RETURNING {IDR_COLUMNS};
    """
    return run_query(sql, (project_id, reporter_uuid, report_date, task_order_id))


def get_idr_by_id(idr_id: UUID) -> Optional[dict[str, Any]]:
    """
    Fetch a single IDR with its header fields.
    Takes the IDR uuid.
    Returns the IDR dict, or None if no IDR matches.
    """
    sql = f"""
        SELECT {IDR_COLUMNS}
        FROM icid.idrs
        WHERE idr_id = %s;
    """
    rows = run_query(sql, (idr_id,))
    return rows[0] if rows else None


def get_idr_id_for_day(
    project_id: str, reporter_uuid: UUID, report_date: date
) -> Optional[UUID]:
    """
    Look up the IDR a reporter already has on a project for a given date, deleted IDRs left out (a deleted one no longer holds its day).
    Takes the project id, the reporter's user uuid and the report date.
    Returns that IDR's uuid, or None if there is none.
    """
    sql = """
        SELECT idr_id
        FROM icid.idrs
        WHERE project_id = %s AND reporter_uuid = %s AND report_date = %s AND deleted_at IS NULL;
    """
    rows = run_query(sql, (project_id, reporter_uuid, report_date))
    return rows[0]["idr_id"] if rows else None


def touch_idr(idr_id: UUID) -> None:
    """
    Set an IDR's updated_at to now.
    Takes the IDR uuid.
    Returns nothing.
    """
    sql = """
        UPDATE icid.idrs
        SET updated_at = now()
        WHERE idr_id = %s;
    """
    run_query(sql, (idr_id,))


def set_dismissed_auto_general(idr_id: UUID) -> None:
    """
    Mark an IDR as having its auto-generated General dismissed, blocking future auto-creation, and stamp updated_at.
    Takes the IDR uuid.
    Returns nothing.
    """
    sql = """
        UPDATE icid.idrs
        SET has_dismissed_auto_general = true, updated_at = now()
        WHERE idr_id = %s;
    """
    run_query(sql, (idr_id,))


HEADER_COLUMNS = (
    "work_start_time",
    "work_end_time",
    "inspector_start_time",
    "inspector_end_time",
    "temp_low",
    "temp_high",
    "weather_am",
    "weather_pm",
)


# What a draft's header form sets besides the header fields: its task order (a reviewer can't edit it)
DRAFT_COLUMNS = HEADER_COLUMNS + ("task_order_id",)


def update_idr_header(idr_id: UUID, fields: dict[str, Any]) -> Optional[list[dict[str, Any]]]:
    """
    Set the given header columns (and the task order) on a draft IDR and stamp updated_at; columns not in fields are untouched.
    Takes the IDR uuid and a dict of column -> value (None clears); keys must be in DRAFT_COLUMNS.
    Returns a one-row list with the updated IDR, an empty list if the IDR is not a draft, or None on failure.
    """
    unknown = set(fields) - set(DRAFT_COLUMNS)
    if unknown:
        raise ValueError(f"Not header columns: {sorted(unknown)}")

    columns = [column for column in DRAFT_COLUMNS if column in fields]
    assignments = [f"{column} = %s" for column in columns] + ["updated_at = now()"]

    sql = f"""
        UPDATE icid.idrs
        SET {", ".join(assignments)}
        WHERE idr_id = %s AND status = 'draft'
        RETURNING {IDR_COLUMNS};
    """
    return run_query(sql, (*[fields[column] for column in columns], idr_id))


def _starts_with(text: str) -> str:
    """
    Build the LIKE pattern for values that start with a text, its own % and _ matched as written.
    Takes the text.
    Returns the pattern, for a LIKE or ILIKE parameter.
    """
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}%"


def list_idrs(
    viewer_uuid: UUID,
    project_id: Optional[str] = None,
    status: Optional[str] = None,
    reporter_uuid: Optional[UUID] = None,
    include_deleted: bool = False,
    include_all_drafts: bool = False,
    idr_number: Optional[str] = None,
    work_date: Optional[date] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    report_types: Optional[list[str]] = None,
) -> Optional[list[dict[str, Any]]]:
    """
    List IDRs, most recently edited first, each with its report count, whether it holds a General, its report types and the names of its inspector and reviewers. Deleted IDRs are left out, and so are other people's drafts, unless asked for.
    Takes the uuid of the user the list is for; optional project id, status and reporter uuid filters; whether to include deleted IDRs and other people's drafts (the endpoint allows an admin only); and optional filters on the start of the IDR number (any case), the work date (one day, or from and to, inclusive) and the report types (an IDR with a report of any of them). A filter left as None is not applied.
    Returns a list of IDR dicts with the extra columns (empty if none match), or None on failure.
    """
    conditions: list[str] = []
    params: list[Any] = []

    if project_id is not None:
        conditions.append("i.project_id = %s")
        params.append(project_id)

    if status is not None:
        conditions.append("i.status = %s")
        params.append(status)

    if reporter_uuid is not None:
        conditions.append("i.reporter_uuid = %s")
        params.append(reporter_uuid)

    if idr_number:
        conditions.append("i.idr_number ILIKE %s")
        params.append(_starts_with(idr_number))

    if work_date is not None:
        conditions.append("i.report_date = %s")
        params.append(work_date)

    if date_from is not None:
        conditions.append("i.report_date >= %s")
        params.append(date_from)

    if date_to is not None:
        conditions.append("i.report_date <= %s")
        params.append(date_to)

    if report_types is not None:
        conditions.append("""EXISTS (
                SELECT 1
                FROM icid.idr_reports r
                WHERE r.idr_id = i.idr_id AND r.report_type = ANY(%s)
            )""")
        params.append(report_types)

    if not include_deleted:
        conditions.append("i.deleted_at IS NULL")

    if not include_all_drafts:
        conditions.append("(i.status <> 'draft' OR i.reporter_uuid = %s)")
        params.append(viewer_uuid)

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    sql = f"""
        SELECT
            {IDR_COLUMNS},
            {IDR_LIST_EXTRAS}
        FROM icid.idrs i
        {where}
        ORDER BY i.updated_at DESC, i.created_at DESC, i.idr_id;
    """
    return run_query(sql, tuple(params))


def list_review_queue(status: str, user_uuid: UUID, is_admin: bool) -> Optional[list[dict[str, Any]]]:
    """
    List the IDRs waiting in one review queue, oldest submission first, with the same extra columns as list_idrs.
    Takes the queue's status (a key of QUEUE_ROLES), the user's uuid and whether they are an admin. An admin sees every project; anyone else sees the projects where they hold a role that works that queue.
    Returns a list of IDR dicts (empty if none), or None on failure.
    """
    conditions = ["i.status = %s", "i.deleted_at IS NULL"]
    params: list[Any] = [status]

    if not is_admin:
        conditions.append("""EXISTS (
                SELECT 1
                FROM icid.project_users pu
                WHERE pu.project_id = i.project_id AND pu.user_uuid = %s AND pu.role = ANY(%s)
            )""")
        params.extend([user_uuid, QUEUE_ROLES[status]])

    sql = f"""
        SELECT
            {IDR_COLUMNS},
            {IDR_LIST_EXTRAS}
        FROM icid.idrs i
        WHERE {' AND '.join(conditions)}
        ORDER BY i.submitted_at ASC NULLS LAST, i.created_at, i.idr_id;
    """
    return run_query(sql, tuple(params))


def submit_idr(idr_id: UUID, signature_path: str, actor_uuid: UUID) -> Optional[list[dict[str, Any]]]:
    """
    Submit a draft IDR in one statement: lock it, number its reports, set total_pages, status, submitted_at and updated_at, give every pay item that has none an id, stamp the inspector's signature (its path, and now as when it was signed), clear any return, and log the submit in icid.idr_audit.
    Takes the IDR uuid, the object path of the IDR's own copy of the signature, and the uuid of the user submitting. Pages run General's group first, then other main reports by creation, each followed by its addendums, then standalone addendums.
    Returns a one-row list with the submitted IDR, an empty list if it is not a draft or has no reports, or None on failure.
    """
    sql = f"""
        WITH target AS (
            SELECT idr_id, status AS from_status
            FROM icid.idrs
            WHERE idr_id = %s AND status = 'draft' AND deleted_at IS NULL
            FOR UPDATE
        ),
        ordered AS (
            SELECT
                r.report_id,
                ROW_NUMBER() OVER (
                    ORDER BY
                        (r.is_addendum AND r.parent_report_id IS NULL),
                        (COALESCE(p.report_type, r.report_type) = 'GEN') DESC,
                        COALESCE(p.created_at, r.created_at),
                        COALESCE(p.report_id, r.report_id),
                        r.is_addendum,
                        r.created_at,
                        r.report_id
                ) AS page_number
            FROM icid.idr_reports r
            JOIN target t ON t.idr_id = r.idr_id
            LEFT JOIN icid.idr_reports p ON p.report_id = r.parent_report_id
        ),
        numbered AS (
            UPDATE icid.idr_reports r
            SET page_number = o.page_number, updated_at = now(),
                report_data = {REPORT_DATA_WITH_IDS}
            FROM ordered o
            WHERE r.report_id = o.report_id
        ),
        moved AS (
            UPDATE icid.idrs i
            SET status = 'submitted',
                submitted_at = now(),
                updated_at = now(),
                total_pages = (SELECT COUNT(*) FROM ordered),
                inspector_signature_path = %s,
                inspector_signed_at = now(),
                return_reason = NULL,
                returned_from = NULL
            WHERE i.idr_id IN (SELECT idr_id FROM target)
                AND EXISTS (SELECT 1 FROM ordered)
            RETURNING i.*
        ),
        {AUDIT_CTE}
        SELECT {IDR_COLUMNS}
        FROM moved;
    """
    return run_query(sql, (idr_id, signature_path, actor_uuid, "submit", None))


def _move_idr(
    idr_id: UUID,
    actor_uuid: UUID,
    action: str,
    from_status: Union[str, list[str], None],
    to_status: str,
    assignments: str,
    values: tuple = (),
    reviewer_column: Optional[str] = None,
    note: Optional[str] = None,
    also: str = "",
    also_values: tuple = (),
    also_columns: str = "",
) -> Optional[list[dict[str, Any]]]:
    """
    Move an IDR from one review status to another in one statement: lock it, set the status, updated_at and the given columns, and log the move in icid.idr_audit. What else must change with the move (its quantity rows, its flags' claims) rides along as more CTEs.
    Takes the IDR uuid, the acting user's uuid, the action to log, the status it must be in (one, a list of them, or None for any) and the one it moves to, the extra SET assignments (written here, never from a request) with their values, an optional reviewer column that must hold the actor, an optional note for the log, further CTEs to run in the statement (written here too; they read the moved CTE, so they do nothing when the IDR doesn't move) with their values, and further columns for the result (written here too, read off those CTEs).
    Returns a one-row list with the moved IDR (and the further columns), an empty list if it wasn't in that status (or the actor isn't that reviewer), or None on failure.
    """
    reviewer = f"AND {reviewer_column} = %s" if reviewer_column else ""
    if from_status is None:
        in_status, status_values = "", ()
    elif isinstance(from_status, str):
        in_status, status_values = "AND status = %s", (from_status,)
    else:
        in_status, status_values = "AND status = ANY(%s)", (list(from_status),)
    sql = f"""
        WITH target AS (
            SELECT idr_id, status AS from_status
            FROM icid.idrs
            WHERE idr_id = %s {in_status} AND deleted_at IS NULL {reviewer}
            FOR UPDATE
        ),
        moved AS (
            UPDATE icid.idrs i
            SET status = %s, updated_at = now(), {assignments}
            FROM target t
            WHERE i.idr_id = t.idr_id
            RETURNING i.*
        ),
        {AUDIT_CTE.rstrip()}{"," + also if also else ""}
        SELECT {IDR_COLUMNS}{"," + also_columns if also_columns else ""}
        FROM moved;
    """
    locked_by = (actor_uuid,) if reviewer_column else ()
    return run_query(sql, (idr_id, *status_values, *locked_by, to_status, *values, actor_uuid, action, note,
                           *also_values))


def find_idr_by_number(project_id: str, idr_number: str, except_idr_id: UUID) -> Optional[UUID]:
    """
    Look up the IDR on a project that already uses an IDR number, deleted IDRs left out.
    Takes the project id, the IDR number and the uuid of the IDR asking (never returned).
    Returns that other IDR's uuid, or None when the number is free.
    """
    sql = """
        SELECT idr_id
        FROM icid.idrs
        WHERE project_id = %s AND idr_number = %s AND deleted_at IS NULL AND idr_id <> %s
        LIMIT 1;
    """
    rows = run_query(sql, (project_id, idr_number, except_idr_id))
    return rows[0]["idr_id"] if rows else None


def accept_stage1(idr_id: UUID, actor_uuid: UUID, idr_number: Optional[str]) -> Optional[list[dict[str, Any]]]:
    """
    Pick a submitted IDR up for Stage 1: move it to stage1_review with the actor as its Stage 1 reviewer, stamp stage1_accepted_at, clear stage2_accepted_at, and give it the IDR number unless it already has one (a number is kept across resubmits).
    Takes the IDR uuid, the reviewer's uuid and the IDR number to set (ignored when the IDR has one).
    Returns a one-row list with the IDR, an empty list if it isn't submitted, or None on failure; raises IdrNumberTakenError when another IDR on the project holds the number.
    """
    assignments = ("stage1_reviewer_uuid = %s, stage1_reviewed_at = NULL, stage1_accepted_at = now(), "
                   "stage2_accepted_at = NULL, idr_number = COALESCE(i.idr_number, %s)")
    try:
        return _move_idr(idr_id, actor_uuid, "accept_stage1", "submitted", "stage1_review", assignments,
                         (actor_uuid, idr_number))
    except UniqueViolation as exc:
        raise IdrNumberTakenError(idr_number) from exc


def approve_stage1(idr_id: UUID, actor_uuid: UUID, as_reviewer: bool) -> Optional[list[dict[str, Any]]]:
    """
    Pass an IDR from Stage 1 to Stage 2: move it to stage2_review, stamp stage1_reviewed_at and clear any return.
    Takes the IDR uuid, the acting user's uuid, and whether they must be the IDR's Stage 1 reviewer (False for an admin).
    Returns a one-row list with the IDR, an empty list if it isn't in Stage 1 review under that reviewer, or None on failure.
    """
    assignments = "stage1_reviewed_at = now(), return_reason = NULL, returned_from = NULL"
    return _move_idr(idr_id, actor_uuid, "approve_stage1", "stage1_review", "stage2_review", assignments,
                     reviewer_column="stage1_reviewer_uuid" if as_reviewer else None)


def accept_stage2(idr_id: UUID, actor_uuid: UUID) -> Optional[list[dict[str, Any]]]:
    """
    Pick an IDR up for Stage 2: it stays in stage2_review, the actor becomes its RE reviewer (the last to accept wins) and stage2_accepted_at is stamped. stage1_accepted_at is left alone.
    Takes the IDR uuid and the RE's uuid.
    Returns a one-row list with the IDR, an empty list if it isn't in Stage 2 review, or None on failure.
    """
    return _move_idr(idr_id, actor_uuid, "accept_stage2", "stage2_review", "stage2_review",
                     "re_reviewer_uuid = %s, stage2_accepted_at = now()", (actor_uuid,))


def approve_stage2(
    idr_id: UUID, actor_uuid: UUID, signature_path: str, as_reviewer: bool, quantity_rows: list[dict[str, Any]],
    flag_ids: Optional[list[UUID]] = None, segment_ids: Optional[list[UUID]] = None,
    clips: Optional[list[dict[str, Any]]] = None, feature_ids: Optional[list[UUID]] = None,
) -> Optional[list[dict[str, Any]]]:
    """
    Approve an IDR for good: move it to approved, stamp the approver's signature (its path, and now as when it was signed), record them as its RE reviewer, clear any return, claim its attributed flags, curb segments and DWUs (constructed on its report date; one another IDR claimed meanwhile is left out), and write its quantities to icid.quantities in place of any it had: its reports' pay items (manual), the claimed flags summed per pay item (from_flags), the claimed segments' lengths (from_segments), the claimed DWUs' areas (from_features) and the pay items entered on its sites (from_sites). A site's override bills in place of its flags and segments of that pay item (claimed, adding nothing), only when this approval claims at least one of them; otherwise it is dropped and logged (site_override_dropped). The reviewer is set here so the name on the IDR is always the signer's, also when an admin approves in a reviewer's place. All of it is one statement: an IDR that isn't approved claims nothing and gets no quantities, and a quantity that can't be written stops the approval.
    Its claimed flags' assessment clips (Slice Y2) are written too, those of the clips given whose flag it claimed, in place of any it had.
    Takes the IDR uuid, the acting user's uuid, the object path of the IDR's own copy of their signature, whether they must already be the IDR's RE reviewer (False for an admin), the IDR's quantity rows from its reports (empty when it has no pay items), the uuids of its attributed flags and segments (none when None), their clips ({flag_id, pre_clip_sf, clipped_sf}, property_line.flag_clips; none when None) and the uuids of its attributed DWUs (none when None).
    Returns a one-row list with the IDR, flags_claimed, segments_claimed, features_claimed (how many of each it claimed), overrides_dropped, clips_written and clips_removed, an empty list if it isn't in Stage 2 review under that reviewer, or None on failure.
    """
    assignments = ("re_reviewer_uuid = %s, re_signature_path = %s, re_signed_at = now(), "
                   "return_reason = NULL, returned_from = NULL")
    also = (f"{replace_quantities_ctes('moved')},{claim_flags_cte('moved')},{insert_flag_quantities_cte('moved')},"
            f"{claim_segments_cte('moved')},{insert_segment_quantities_cte('moved')},{claim_features_cte('moved')},"
            f"{insert_feature_quantities_cte('moved')},{insert_site_quantities_cte('moved')},"
            f"{dropped_overrides_cte('moved', 'i.re_reviewer_uuid')},{replace_clips_ctes('moved')}")
    return _move_idr(idr_id, actor_uuid, "approve_stage2", "stage2_review", "approved", assignments,
                     (actor_uuid, signature_path), reviewer_column="re_reviewer_uuid" if as_reviewer else None,
                     also=also, also_values=(quantity_rows_json(quantity_rows), list(flag_ids or []),
                                             list(segment_ids or []), list(feature_ids or []), clips_json(clips or [])),
                     also_columns="(SELECT count(*) FROM claimed_flags) AS flags_claimed, "
                                  "(SELECT count(*) FROM claimed_segments) AS segments_claimed, "
                                  "(SELECT count(*) FROM claimed_features) AS features_claimed, "
                                  "(SELECT count(*) FROM dropped_overrides) AS overrides_dropped, "
                                  "(SELECT count(*) FROM written_clips) AS clips_written, "
                                  "(SELECT count(*) FROM stale_clips) AS clips_removed")


def return_idr(
    idr_id: UUID, actor_uuid: UUID, from_status: str, to: str, comment: str, as_reviewer: bool
) -> Optional[list[dict[str, Any]]]:
    """
    Send an IDR back from review with a comment: to its inspector (it becomes a draft again) or, from Stage 2, to the OE (back to stage1_review). Sets return_reason and returned_from, clears stage2_accepted_at (and stage1_accepted_at too when it goes to the inspector), clears the RE reviewer when it comes from Stage 2 so an RE has to accept it again, and logs the comment.
    Takes the IDR uuid, the acting user's uuid, the review status it is in ('stage1_review' or 'stage2_review'), who it goes to ('inspector' or 'oe'), the comment, and whether the actor must be that stage's reviewer (False for an admin).
    Returns a one-row list with the IDR, an empty list if it isn't in that status under that reviewer, or None on failure.
    """
    stage_two = from_status == "stage2_review"
    to_inspector = to == "inspector"
    accepted = "stage1_accepted_at = NULL, stage2_accepted_at = NULL" if to_inspector else "stage2_accepted_at = NULL"
    if stage_two:
        accepted += ", re_reviewer_uuid = NULL"
    return _move_idr(
        idr_id, actor_uuid, f"return_to_{to}", from_status, "draft" if to_inspector else "stage1_review",
        f"return_reason = %s, returned_from = %s, {accepted}", (comment, "stage2" if stage_two else "stage1"),
        reviewer_column=("re_reviewer_uuid" if stage_two else "stage1_reviewer_uuid") if as_reviewer else None,
        note=comment,
    )


# The statuses an admin can unlock an IDR from: approved, or already back with the RE
UNLOCKABLE_STATUSES = ["approved", "stage2_review"]


def admin_unlock_idr(idr_id: UUID, actor_uuid: UUID) -> Optional[list[dict[str, Any]]]:
    """
    Unlock an IDR for the RE to review again: move it to stage2_review, clear the RE's signature and its time, and clear the RE reviewer and stage2_accepted_at so an RE has to accept it again, and record the unlock (last_unlocked_at, last_unlocked_by). Its number, the inspector's signature and stage1_accepted_at stay. Its quantity rows and assessment clips (Slice Y2) are deleted and its flags', curb segments' and DWUs' claims released in the same statement: it is no longer approved, and approving it again claims and writes them afresh. Its attribution overrides stay.
    Takes the IDR uuid and the admin's uuid.
    Returns a one-row list with the IDR, flags_released, segments_released and features_released, an empty list if it isn't in one of UNLOCKABLE_STATUSES (or is deleted), or None on failure.
    """
    assignments = ("re_signature_path = NULL, re_signed_at = NULL, re_reviewer_uuid = NULL, stage2_accepted_at = NULL, "
                   "last_unlocked_at = now(), last_unlocked_by = %s")
    return _move_idr(idr_id, actor_uuid, "admin_unlock", UNLOCKABLE_STATUSES, "stage2_review", assignments, (actor_uuid,),
                     also=f"{delete_quantities_cte('moved')},{release_flags_cte('moved')},{release_segments_cte('moved')},"
                          f"{release_features_cte('moved')},{delete_clips_cte('moved')}",
                     also_columns="(SELECT count(*) FROM released_flags) AS flags_released, "
                                  "(SELECT count(*) FROM released_segments) AS segments_released, "
                                  "(SELECT count(*) FROM released_features) AS features_released")


def admin_delete_idr(
    idr_id: UUID, actor_uuid: UUID, claimed: Optional[list[UUID]] = None,
    claimed_segments: Optional[list[UUID]] = None, claimed_features: Optional[list[UUID]] = None,
) -> Optional[list[dict[str, Any]]]:
    """
    Soft-delete an IDR, whatever its status: mark it deleted with when and by whom. The row and everything under it are kept, but for its quantity rows and assessment clips (Slice Y2), which are deleted in the same statement, and its flags', curb segments' and DWUs' claims, which are released; its day and its IDR number become free again. The flags, segments and DWUs it had claimed are recorded in the audit row's note, for an un-delete to claim them again.
    Takes the IDR uuid, the admin's uuid and the flags, segments and DWUs it has claimed (read just before; none when None).
    Returns a one-row list with the IDR, flags_released, segments_released and features_released, an empty list if it was already deleted, or None on failure.
    """
    return _move_idr(idr_id, actor_uuid, "admin_delete", None, "deleted", "deleted_at = now(), deleted_by = %s",
                     (actor_uuid,), note=released_note(claimed or [], claimed_segments, claimed_features),
                     also=f"{delete_quantities_cte('moved')},{release_flags_cte('moved')},{release_segments_cte('moved')},"
                          f"{release_features_cte('moved')},{delete_clips_cte('moved')}",
                     also_columns="(SELECT count(*) FROM released_flags) AS flags_released, "
                                  "(SELECT count(*) FROM released_segments) AS segments_released, "
                                  "(SELECT count(*) FROM released_features) AS features_released")


def undelete_idr(
    idr_id: UUID, actor_uuid: UUID, quantity_rows: list[dict[str, Any]], clips: Optional[list[dict[str, Any]]] = None,
) -> Optional[list[dict[str, Any]]]:
    """
    Bring a soft-deleted IDR back in one statement: give it the status it had when it was deleted, clear deleted_at and deleted_by, and log it in icid.idr_audit as admin_undelete. The status is read off the IDR's latest admin_delete row in icid.idr_audit, which the delete wrote; an IDR with no such row comes back as a draft. One that comes back approved gets its quantity rows written in the same statement, as an approval writes them (its sites' pay items included, an override dropped as an approval drops it), and claims again the flags, curb segments and DWUs its delete released (as that row's note lists them; one another IDR claimed meanwhile is left out: the route refuses first), with their assessment clips (Slice Y2) as the strips now give them.
    Takes the IDR uuid, the admin's uuid, the IDR's quantity rows as its reports give them now and its released flags' clips (property_line.flag_clips; both used only when it comes back approved).
    Returns a one-row list with the IDR, status_on_record (False when it came back as a draft for want of a record), flags_claimed, segments_claimed and features_claimed, an empty list if it isn't deleted, or None on failure; raises IdrSlotTakenError when another IDR holds its day or its number.
    """
    sql = f"""
        WITH target AS (
            SELECT i.idr_id, i.status AS from_status, before.status AS status_before, before.note AS note_before
            FROM icid.idrs i
            LEFT JOIN LATERAL (
                SELECT a.from_status AS status, a.note
                FROM icid.idr_audit a
                WHERE a.idr_id = i.idr_id AND a.action = 'admin_delete' AND a.from_status <> 'deleted'
                ORDER BY a.created_at DESC
                LIMIT 1
            ) before ON true
            WHERE i.idr_id = %s AND i.deleted_at IS NOT NULL
            FOR UPDATE OF i
        ),
        moved AS (
            UPDATE icid.idrs i
            SET status = COALESCE(t.status_before, 'draft'), deleted_at = NULL, deleted_by = NULL, updated_at = now()
            FROM target t
            WHERE i.idr_id = t.idr_id
            RETURNING i.*
        ),
        {AUDIT_CTE.rstrip()},
        approved AS (
            SELECT * FROM moved WHERE status = 'approved'
        ),{replace_quantities_ctes("approved")},{claim_flags_cte("approved", reclaim_ids_sql("target"))},{
            insert_flag_quantities_cte("approved")},{
            claim_segments_cte("approved", reclaim_segment_ids_sql("target"))},{
            insert_segment_quantities_cte("approved")},{
            claim_features_cte("approved", reclaim_feature_ids_sql("target"))},{
            insert_feature_quantities_cte("approved")},{insert_site_quantities_cte("approved")},{
            dropped_overrides_cte("approved", "%s::uuid")},{replace_clips_ctes("approved")}
        SELECT {IDR_COLUMNS},
            (SELECT status_before IS NOT NULL FROM target) AS status_on_record,
            (SELECT count(*) FROM claimed_flags) AS flags_claimed,
            (SELECT count(*) FROM claimed_segments) AS segments_claimed,
            (SELECT count(*) FROM claimed_features) AS features_claimed,
            (SELECT count(*) FROM written_clips) AS clips_written
        FROM moved;
    """
    try:
        return run_query(sql, (idr_id, actor_uuid, "admin_undelete", None, quantity_rows_json(quantity_rows), actor_uuid,
                               clips_json(clips or [])))
    except UniqueViolation as exc:
        raise IdrSlotTakenError(str(idr_id)) from exc


def permanent_delete_idr(idr_id: UUID) -> bool:
    """
    Delete a soft-deleted IDR's row for good. Its reports, their attachments, its field edits, its audit rows and its quantity rows go with it (each foreign key is ON DELETE CASCADE). An IDR that isn't soft-deleted is left alone.
    Takes the IDR uuid.
    Returns True when the row was deleted, False when there is no such IDR or it isn't soft-deleted.
    """
    sql = """
        DELETE FROM icid.idrs
        WHERE idr_id = %s AND deleted_at IS NOT NULL
        RETURNING idr_id;
    """
    return bool(run_query(sql, (idr_id,)))


def list_approved_idrs() -> Optional[list[dict[str, Any]]]:
    """
    List every approved IDR that isn't deleted, oldest work date first.
    Takes nothing.
    Returns the IDR rows (empty when there are none), or None on failure.
    """
    sql = f"""
        SELECT {IDR_COLUMNS}
        FROM icid.idrs
        WHERE status = 'approved' AND deleted_at IS NULL
        ORDER BY report_date, idr_id;
    """
    return run_query(sql)
