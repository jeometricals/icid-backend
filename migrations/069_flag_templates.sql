-- migrations/069_flag_templates.sql
--
-- Slice Bulk Measurement B: icid.flag_templates, the flag templates people save: a personal one (user_id set) or one
-- shared with a project (project_id set), never both. patch is what "Apply template" writes on a flag, a flag PATCH body
-- of the eight fields the API allows. Soft-deleted; a name is taken once among a person's live templates, and once among
-- a project's, whatever its capitals. The three built-in templates stay in the frontend: they have no row here.
--
-- Rows: 0. Additive: a new, empty table; no existing table, row or value changes. The code before Slice B runs
-- unchanged after it; the Slice B backend needs it (its template routes, and a user's permanent delete, which counts
-- these rows). Run before deploying the backend. Safe to run twice.
--
-- Three foreign keys to users (user_id, created_by, deleted_by: 52 -> 55; count_user_references counts them).
--
-- Rollback (after rolling the code back; drops any template saved meanwhile): DROP TABLE icid.flag_templates;

BEGIN;

CREATE TABLE IF NOT EXISTS icid.flag_templates (
    template_id  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id   TEXT REFERENCES icid.projects(project_id),
    user_id      UUID REFERENCES icid.users(uuid),
    name         TEXT NOT NULL,
    patch        JSONB NOT NULL,
    created_by   UUID NOT NULL REFERENCES icid.users(uuid),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at   TIMESTAMPTZ,
    deleted_by   UUID REFERENCES icid.users(uuid) ON DELETE SET NULL,
    CONSTRAINT chk_flag_templates_scope CHECK ((project_id IS NULL) <> (user_id IS NULL)),
    CONSTRAINT chk_flag_templates_name CHECK (name = btrim(name) AND length(name) BETWEEN 1 AND 80),
    CONSTRAINT chk_flag_templates_patch CHECK (jsonb_typeof(patch) = 'object' AND patch <> '{}'::jsonb)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_flag_templates_user_name
    ON icid.flag_templates (user_id, lower(name)) WHERE user_id IS NOT NULL AND deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_flag_templates_project_name
    ON icid.flag_templates (project_id, lower(name)) WHERE project_id IS NOT NULL AND deleted_at IS NULL;

DO $$
BEGIN
    IF (SELECT count(*) FROM pg_constraint WHERE conrelid = 'icid.flag_templates'::regclass AND contype = 'c') < 3
       OR (SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND confrelid = 'icid.users'::regclass) <> 55 THEN
        RAISE EXCEPTION '069: flag_templates is not as declared (3 CHECKs, 55 foreign keys to users)';
    END IF;
END $$;

COMMIT;
