"""
SQL for a flag's edit history, icid.flag_edits (Slice Y1.5): one row per change of a flag's surveyed_is_assessable or
surveyed_non_assessable_reason, and, since the Simplified Smart PIR, of its classification, the override of its
assessability and its confirmation, written in the same statement as the change. Rows are only ever added.
"""

# The fields whose changes the sidewalk strip's auto-flip keeps, each with the column its CTE has the old value under
ASSESSMENT_FIELDS = {"surveyed_is_assessable": "old_assessable", "surveyed_non_assessable_reason": "old_reason"}
# Every field whose changes are kept, as a flag's own edit keeps them
EDITED_FIELDS = {**ASSESSMENT_FIELDS, "classification": "old_classification",
                 "is_assessable_override": "old_override", "added_flag_confirmed": "old_confirmed"}


def flag_edit_rows_cte(changed: str, fields: dict[str, str] = ASSESSMENT_FIELDS) -> str:
    """
    The INSERT, for a data-modifying CTE, that adds a flag_edits row for each audited field a write changed. The CTE it
    reads has a row per flag written: id, the fields as they now are, and as they were (under the columns given).
    Values are kept as JSON (a cleared one as JSON null). It takes two parameters, in order: the reason (the words,
    or None) and the editor's uuid (None for a change the system makes).
    Takes the name of the CTE of flags written and the fields to record ({field: its old value's column}; written here,
    never from a request).
    Returns the INSERT ... RETURNING edit_id.
    """
    values = ",\n                ".join(
        f"('{field}', COALESCE(to_jsonb(c.{old}), 'null'::jsonb), COALESCE(to_jsonb(c.{field}), 'null'::jsonb))"
        for field, old in fields.items())
    return f"""INSERT INTO icid.flag_edits (flag_id, field_path, old_value, new_value, reason, editor_uuid)
            SELECT c.id, v.field_path, v.old_value, v.new_value, %s, %s::uuid
            FROM {changed} c
            CROSS JOIN LATERAL (VALUES
                {values}
            ) AS v(field_path, old_value, new_value)
            WHERE v.old_value IS DISTINCT FROM v.new_value
            RETURNING edit_id"""
