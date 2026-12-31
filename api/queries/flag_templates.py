"""
SQL for flag templates (Slice Bulk Measurement B): what a person saves to apply to flags, their own or shared with a project.
"""

from typing import Any, Optional
from uuid import UUID

from psycopg.types.json import Jsonb

from api.db.runner import run_query

# A template as every function here returns it, from a row source named t
_COLUMNS = """
            t.template_id, t.project_id, t.user_id, t.name, t.patch, t.created_by, t.created_at, t.updated_at, t.deleted_at,
            (SELECT NULLIF(btrim(concat_ws(' ', u.first_name, u.last_name)), '') FROM icid.users u
             WHERE u.uuid = t.created_by) AS created_by_name"""


def list_flag_templates(project_id: str, user_id: UUID) -> Optional[list[dict[str, Any]]]:
    """
    Fetch the live templates a person can apply on a project: their own, on any project, then those shared with it.
    Takes the project's id and the user's uuid.
    Returns the template dicts, their own first, each part by name; or None on failure.
    """
    sql = f"""
        SELECT{_COLUMNS}
        FROM icid.flag_templates t
        WHERE t.deleted_at IS NULL AND (t.user_id = %s OR t.project_id = %s)
        ORDER BY (t.project_id IS NOT NULL), lower(t.name), t.template_id;
    """
    return run_query(sql, (user_id, project_id))


def get_flag_template(template_id: UUID) -> Optional[dict[str, Any]]:
    """
    Fetch one live template.
    Takes the template's id.
    Returns the template dict, or None when there is none or it is deleted.
    """
    sql = f"""
        SELECT{_COLUMNS}
        FROM icid.flag_templates t
        WHERE t.template_id = %s AND t.deleted_at IS NULL;
    """
    rows = run_query(sql, (template_id,))
    return rows[0] if rows else None


def create_flag_template(project_id: Optional[str], user_id: Optional[UUID], name: str, patch: dict[str, Any],
                         created_by: UUID) -> Optional[dict[str, Any]]:
    """
    Save a template, unless its owner already has a live one of that name (whatever its capitals).
    Takes the project it is shared with or the user it is personal to (one of the two, the other None), its name, its checked patch and the uuid of the user saving it.
    Returns the new template dict, or None when the name is taken.
    """
    sql = f"""
        WITH t AS (
            INSERT INTO icid.flag_templates (project_id, user_id, name, patch, created_by)
            VALUES (%s::text, %s::uuid, %s, %s::jsonb, %s)
            ON CONFLICT DO NOTHING
            RETURNING *
        )
        SELECT{_COLUMNS}
        FROM t;
    """
    rows = run_query(sql, (project_id, user_id, name, Jsonb(patch), created_by))
    return rows[0] if rows else None


def update_flag_template(template_id: UUID, name: str, patch: dict[str, Any]) -> Optional[dict[str, Any]]:
    """
    Rename a live template and rewrite its patch, unless its owner has another live one of that name.
    Takes the template's id, its name and its checked patch, both as they will be.
    Returns the updated template dict, or None when it is gone or the name is taken.
    """
    sql = f"""
        WITH t AS (
            UPDATE icid.flag_templates ft
            SET name = %s, patch = %s::jsonb, updated_at = now()
            WHERE ft.template_id = %s AND ft.deleted_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM icid.flag_templates other
                  WHERE other.template_id <> ft.template_id AND other.deleted_at IS NULL AND lower(other.name) = lower(%s)
                    AND (other.project_id, other.user_id) IS NOT DISTINCT FROM (ft.project_id, ft.user_id))
            RETURNING ft.*
        )
        SELECT{_COLUMNS}
        FROM t;
    """
    rows = run_query(sql, (name, Jsonb(patch), template_id, name))
    return rows[0] if rows else None


def soft_delete_flag_template(template_id: UUID, deleted_by: UUID) -> bool:
    """
    Mark a template deleted, with when and by whom; its name is free again. Flags it was applied to are unchanged.
    Takes the template's id and the uuid of the user deleting it.
    Returns whether a live template was deleted.
    """
    sql = """
        UPDATE icid.flag_templates SET deleted_at = now(), deleted_by = %s, updated_at = now()
        WHERE template_id = %s AND deleted_at IS NULL
        RETURNING template_id;
    """
    return bool(run_query(sql, (deleted_by, template_id)))
