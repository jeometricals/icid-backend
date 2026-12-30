-- migrations/067_simplified_smart_pir.sql
--
-- Simplified Smart PIR (Phase 2a): a flag's classification, trees, added flags, assessability overrides and the
-- original dimensions a bundle's shares are compared with.
--
-- 1. flags.is_tree: the whole flag is a tree. Never billed, assessed, claimed or bundled, as an existing flag isn't
--    (stored non-assessable, reason 'tree', no pay item). No flag is made one here: people do, on site.
-- 2. flags.classification: constructed_4, constructed_7, existing or tree. A GENERATED column, worked out by Postgres
--    from is_tree, is_existing and surveyed_thickness, so it can't disagree with them and nothing has to write it:
--    is_tree -> tree; is_existing -> existing; 7in and 7in_as_4in -> constructed_7; else constructed_4.
-- 3. An OE, RE or admin's override of a flag's assessability: is_assessable_override and its reason, who and when, and
--    the assessability it replaced (restored when it is cleared). surveyed_is_assessable stays what every reader reads.
-- 4. Added flags (added_in_field, already there): added_by_role, and added_flag_confirmed. One an inspector added
--    doesn't bill until an OE, RE or admin confirms it.
-- 5. flags.original_dimensions: the shape and dimensions a flag was first saved with. NULL (not known) for every flag
--    already there, so none of them warns.
-- 6. flag_edits may also record classification, is_assessable_override and added_flag_confirmed.
--
-- ROW COUNTS. This migration changes no value of any row: every column is new, and no flag is deleted, reclassified by
-- hand, re-assessed or given another pay item. Adding a generated column rewrites the table, so every row of icid.flags
-- gets its classification. As of 2026-12-30:
--    prod: 455 rows (283 live): 439 constructed_4 (272 live), 13 constructed_7 (8 live), 3 existing (3 live), 0 tree
--    dev:   49 rows (31 live):   44 constructed_4 (27 live),  5 constructed_7 (4 live), 0 existing,         0 tree
-- Expected of icid.features, icid.flag_measurements, icid.quantities and every other table: 0 rows touched.
-- The SELECT at the end reports the counts to compare; the DO block before it stops the migration when a rule is broken.
--
-- Safe to run twice (IF NOT EXISTS / DROP ... IF EXISTS). Run before the code is deployed; the code before it keeps
-- working after it (every new column has a default, is nullable or is generated).
--
-- Rollback: ALTER TABLE icid.flags DROP COLUMN classification, then is_tree, original_dimensions, added_by_role,
-- added_flag_confirmed and the six override columns (once overrides are cleared); restore chk_flag_edits_field without the three new names after
-- deleting those flag_edits rows.

ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS is_tree BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS classification TEXT NOT NULL GENERATED ALWAYS AS (
    CASE WHEN is_tree THEN 'tree'
         WHEN is_existing THEN 'existing'
         WHEN surveyed_thickness IN ('7in', '7in_as_4in') THEN 'constructed_7'
         ELSE 'constructed_4' END) STORED;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS original_dimensions JSONB;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS added_by_role TEXT;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS added_flag_confirmed BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS is_assessable_override BOOLEAN;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS is_assessable_override_reason TEXT;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS is_assessable_override_by UUID REFERENCES icid.users(uuid);
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS is_assessable_override_at TIMESTAMPTZ;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS assessable_before_override BOOLEAN;
ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS non_assessable_reason_before_override TEXT;

ALTER TABLE icid.flags DROP CONSTRAINT IF EXISTS chk_flags_tree_unbilled;
ALTER TABLE icid.flags ADD CONSTRAINT chk_flags_tree_unbilled
    CHECK (NOT is_tree OR (pay_item_id IS NULL AND surveyed_is_assessable = false AND claimed_by_idr_id IS NULL
                           AND NOT is_existing AND shape <> 'corner_quadrant'));
ALTER TABLE icid.flags DROP CONSTRAINT IF EXISTS chk_flags_added;
ALTER TABLE icid.flags ADD CONSTRAINT chk_flags_added
    CHECK ((added_by_role IS NULL OR added_by_role IN ('inspector', 'oe', 're', 'admin'))
           AND (added_in_field OR (added_by_role IS NULL AND NOT added_flag_confirmed)));
ALTER TABLE icid.flags DROP CONSTRAINT IF EXISTS chk_flags_assessable_override;
ALTER TABLE icid.flags ADD CONSTRAINT chk_flags_assessable_override CHECK (
    (is_assessable_override IS NULL AND is_assessable_override_reason IS NULL AND is_assessable_override_by IS NULL
     AND is_assessable_override_at IS NULL AND assessable_before_override IS NULL
     AND non_assessable_reason_before_override IS NULL)
    OR (is_assessable_override IS NOT NULL AND btrim(is_assessable_override_reason) <> ''
        AND is_assessable_override_reason IS NOT NULL AND is_assessable_override_by IS NOT NULL
        AND is_assessable_override_at IS NOT NULL AND assessable_before_override IS NOT NULL
        AND surveyed_is_assessable = is_assessable_override
        AND NOT is_existing AND NOT is_tree AND shape <> 'corner_quadrant'));

ALTER TABLE icid.flag_edits DROP CONSTRAINT IF EXISTS chk_flag_edits_field;
ALTER TABLE icid.flag_edits ADD CONSTRAINT chk_flag_edits_field
    CHECK (field_path IN ('surveyed_is_assessable', 'surveyed_non_assessable_reason', 'classification',
                          'is_assessable_override', 'added_flag_confirmed'));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM icid.flags WHERE (classification = 'existing') <> (is_existing AND NOT is_tree)
               OR (classification = 'tree') <> is_tree) THEN
        RAISE EXCEPTION '067: a flag''s classification disagrees with is_existing or is_tree';
    END IF;
END $$;

SELECT classification, count(*) AS flags, count(*) FILTER (WHERE deleted_at IS NULL) AS live,
       count(*) FILTER (WHERE claimed_by_idr_id IS NOT NULL) AS claimed,
       count(*) FILTER (WHERE is_assessable_override IS NOT NULL) AS overridden,
       count(*) FILTER (WHERE original_dimensions IS NOT NULL) AS with_original_dimensions
FROM icid.flags
GROUP BY classification
ORDER BY classification;
