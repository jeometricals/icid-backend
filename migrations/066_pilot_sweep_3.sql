-- migrations/066_pilot_sweep_3.sql
--
-- Pilot sweep #3.
--
-- 1. Existing flags (B): flags.is_existing marks a flag of sidewalk that stays as it is, drawn for context. It is never
--    billed or assessed: no pay item, not assessable (stored as non-assessable, reason existing_sidewalk, so a reader
--    that forgets the flag still doesn't assess it), and never a corner quadrant. IDR scope, Progress and bundling
--    leave it out (the code); the CHECKs hold the rest.
-- 2. Corner quadrants (A, Y5.1): always non-assessable, for the new reason 'corner_quadrant', thickness 4in (stored,
--    never shown), and 4.13 AAS when the project has exactly one contract item under it in a flag unit (064's rule).
--    The reason CHECK is widened, and the corner-quadrant flags drawn before this are backfilled. Claimed flags are
--    left alone: their IDR's quantities were written at approval.
-- 3. Detectable warnings (D): ped_ramp_attributes.dw_width_ft, the DW's width in feet as the inspector entered it
--    (its depth is always 2 ft). Data only: nothing renders or bills it yet.
--
-- As of 2026-12-10 on prod: 0 corner-quadrant flags, live or deleted, so the backfill reports 0 rows.
-- Safe to run twice: IF NOT EXISTS / DROP ... IF EXISTS, and the backfill finds nothing left to change.
--
-- Rollback: DROP TABLE icid.idr_feature_attributions; ALTER TABLE icid.features DROP COLUMN claimed_by_idr_id, DROP
-- COLUMN constructed_on; restore chk_quantities_source without 'from_features' (after deleting those rows); clear the
-- legacy DWU's deleted_at (feature b456852a-...); ALTER TABLE icid.flags DROP COLUMN is_existing; ALTER TABLE
-- icid.ped_ramp_attributes DROP COLUMN dw_width_ft; restore chk_flags_non_assessable_reason without 'corner_quadrant' after setting the backfilled flags'
-- surveyed_is_assessable, reason, thickness and pay item back (listed by the backfill's result).

ALTER TABLE icid.flags ADD COLUMN IF NOT EXISTS is_existing BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE icid.flags DROP CONSTRAINT IF EXISTS chk_flags_existing_unbilled;
ALTER TABLE icid.flags ADD CONSTRAINT chk_flags_existing_unbilled
    CHECK (NOT is_existing OR (pay_item_id IS NULL AND surveyed_is_assessable = false AND claimed_by_idr_id IS NULL));
ALTER TABLE icid.flags DROP CONSTRAINT IF EXISTS chk_flags_existing_not_corner_quadrant;
ALTER TABLE icid.flags ADD CONSTRAINT chk_flags_existing_not_corner_quadrant
    CHECK (NOT (is_existing AND shape = 'corner_quadrant'));

ALTER TABLE icid.flags DROP CONSTRAINT IF EXISTS chk_flags_non_assessable_reason;
ALTER TABLE icid.flags ADD CONSTRAINT chk_flags_non_assessable_reason CHECK (surveyed_non_assessable_reason IS NULL OR
    surveyed_non_assessable_reason IN ('tree_damage', 'city_tree', 'transition', 'no_driveway', 'hydrant',
                                       'fronting_city', 'utility', 'settlement', 'other',
                                       'tree', 'driveway', 'grass', 'dirt', 'existing_sidewalk', 'asphalt',
                                       'tree_pit', 'landmark', 'vault', 'subway', 'scaffolding',
                                       'other_perm_obstruction', 'other_temp_obstruction',
                                       'outside_property_line', 'corner_quadrant'));

ALTER TABLE icid.ped_ramp_attributes ADD COLUMN IF NOT EXISTS dw_width_ft NUMERIC(10,2);
ALTER TABLE icid.ped_ramp_attributes DROP CONSTRAINT IF EXISTS chk_ped_ramp_attributes_dw_width;
ALTER TABLE icid.ped_ramp_attributes ADD CONSTRAINT chk_ped_ramp_attributes_dw_width
    CHECK (dw_width_ft IS NULL OR dw_width_ft >= 0);

-- 4. Detectable warning units on a sidewalk PIR (D'): a detectable_warning feature bills to the contractor under its pay
--    item (4.13 DE), as flags and curb segments do. An IDR covers the DWUs on the sites its reports imported, changed by
--    per-IDR overrides (idr_feature_attributions, as idr_flag_attributions); approval claims them (claimed_by_idr_id,
--    constructed_on) and writes one from_features quantity row per pay item; unlock and delete release them.
ALTER TABLE icid.features ADD COLUMN IF NOT EXISTS claimed_by_idr_id UUID REFERENCES icid.idrs(idr_id);
ALTER TABLE icid.features ADD COLUMN IF NOT EXISTS constructed_on DATE;
ALTER TABLE icid.features DROP CONSTRAINT IF EXISTS chk_features_claim_consistent;
ALTER TABLE icid.features ADD CONSTRAINT chk_features_claim_consistent
    CHECK ((claimed_by_idr_id IS NULL) = (constructed_on IS NULL));
CREATE INDEX IF NOT EXISTS idx_features_claimed_by_idr ON icid.features (claimed_by_idr_id)
    WHERE claimed_by_idr_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS icid.idr_feature_attributions (
    idr_id      UUID NOT NULL REFERENCES icid.idrs(idr_id) ON DELETE CASCADE,
    feature_id  UUID NOT NULL REFERENCES icid.features(feature_id) ON DELETE CASCADE,
    action      TEXT NOT NULL CHECK (action IN ('exclude', 'include')),
    set_by      UUID REFERENCES icid.users(uuid) ON DELETE SET NULL,
    set_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (idr_id, feature_id)
);
CREATE INDEX IF NOT EXISTS idx_idr_feature_attributions_feature ON icid.idr_feature_attributions (feature_id);

ALTER TABLE icid.quantities DROP CONSTRAINT IF EXISTS chk_quantities_source;
ALTER TABLE icid.quantities ADD CONSTRAINT chk_quantities_source
    CHECK (source IN ('manual', 'from_flags', 'from_segments', 'from_sites', 'from_features'));

-- The 5-sided polygon DWU drawn on 313 38 Street's PIR page 2 before the template (19.28 SF, unbilled, marker only):
-- soft-deleted, so the inspector places a template DWU in its place. Matches nothing on dev, or on a second run.
UPDATE icid.features
SET deleted_at = now(), updated_at = now()
WHERE feature_id = 'b456852a-74ac-4bdc-8fb8-730d9519e214'
  AND feature_type = 'detectable_warning'
  AND pir_page_id = '544ad3b3-2afe-41ed-af74-c5fd12fa9cf1'
  AND deleted_at IS NULL;

-- The corner-quadrant flags drawn before this, classified as the code now classifies them
WITH sole AS (
    -- Each project's one contract item under 4.13 AAS, in a unit a flag is measured in
    SELECT ci.project_id, (array_agg(ci.contract_item_id))[1] AS contract_item_id
    FROM icid.contract_items ci
    WHERE ci.item_no = '4.13 AAS'
    GROUP BY ci.project_id
    HAVING count(*) = 1
       AND upper(replace(replace(min(ci.unit), '.', ''), ' ', '')) IN ('SF', 'SY', 'CY', 'EA', 'EACH')
),
fixed AS (
    UPDATE icid.flags f
    SET surveyed_is_assessable = false,
        surveyed_non_assessable_reason = 'corner_quadrant',
        surveyed_thickness = '4in',
        pay_item_id = COALESCE(f.pay_item_id, s.contract_item_id),
        updated_at = now()
    FROM icid.pirs pir
    JOIN icid.properties p ON p.id = pir.property_id
    LEFT JOIN sole s ON s.project_id = p.project_id
    WHERE pir.id = f.pir_id AND f.shape = 'corner_quadrant' AND f.claimed_by_idr_id IS NULL
      AND (f.surveyed_is_assessable IS DISTINCT FROM false
           OR f.surveyed_non_assessable_reason IS DISTINCT FROM 'corner_quadrant'
           OR f.surveyed_thickness IS DISTINCT FROM '4in'
           OR (f.pay_item_id IS NULL AND s.contract_item_id IS NOT NULL))
    RETURNING f.id, p.project_id, f.pay_item_id
)
SELECT id AS flag_id, project_id, pay_item_id FROM fixed;
