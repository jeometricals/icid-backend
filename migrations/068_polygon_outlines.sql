-- migrations/068_polygon_outlines.sql
--
-- Phase 2b, polygon + arc bundle outlines. In one transaction:
--   * flag_measurements.outer_shape takes 'polygon_with_arcs' (chk_flag_measurements_outer_shape, every value it had
--     kept), and chk_flag_measurements_polygon_with_arcs holds such an outline's JSON: exactly {vertices, segments}, 3 to
--     50 vertices {x, y} in the page's native pixels, as many segments, each {from, to, kind} with kind 'line' or
--     'arc' and an arc's bulge a number (in page pixels too).
--   * flags.area_share_fraction goes from NUMERIC(5,4) to NUMERIC(9,8): a flag's share of a bundle to 8 places, so equal
--     ninths or fourteenths come back to each flag's own area to the cent. Every value is kept (0.1000 is 0.10000000).
--
-- Rows: 0 values change, in any table (checked here: a share that differs stops the migration). Postgres rewrites the
-- flags table for the new type. The code before Phase 2b runs unchanged after it; the Phase 2b code needs it. Run before
-- deploying the backend. Safe to run twice.
--
-- Rollback (after rolling the code back): refuse while a polygon outline exists, then put the constraints and type back.
-- The share's cast rounds to 4 places, so shares written meanwhile can lose their last places.
--   DO $$ BEGIN IF EXISTS (SELECT 1 FROM icid.flag_measurements WHERE outer_shape = 'polygon_with_arcs')
--         THEN RAISE EXCEPTION 'polygon outlines exist: break their bundles up and remove their rows first'; END IF; END $$;
--   ALTER TABLE icid.flag_measurements DROP CONSTRAINT chk_flag_measurements_polygon_with_arcs,
--         DROP CONSTRAINT chk_flag_measurements_outer_shape;
--   ALTER TABLE icid.flag_measurements ADD CONSTRAINT chk_flag_measurements_outer_shape CHECK (outer_shape IN (
--         'rectangle', 'trapezoid', 'triangle', 'polygon', 'arc', 'component_rectangles', 'corner_quadrant'));
--   ALTER TABLE icid.flags ALTER COLUMN area_share_fraction TYPE NUMERIC(5,4);

BEGIN;

CREATE TEMP TABLE shares_068 ON COMMIT DROP AS SELECT id, area_share_fraction AS share FROM icid.flags;

ALTER TABLE icid.flag_measurements DROP CONSTRAINT IF EXISTS chk_flag_measurements_outer_shape;
ALTER TABLE icid.flag_measurements ADD CONSTRAINT chk_flag_measurements_outer_shape
    CHECK (outer_shape IN ('rectangle', 'trapezoid', 'triangle', 'polygon', 'arc', 'component_rectangles',
                           'corner_quadrant', 'polygon_with_arcs'));

ALTER TABLE icid.flag_measurements DROP CONSTRAINT IF EXISTS chk_flag_measurements_polygon_with_arcs;
ALTER TABLE icid.flag_measurements ADD CONSTRAINT chk_flag_measurements_polygon_with_arcs
    CHECK (outer_shape <> 'polygon_with_arcs' OR COALESCE(
        outer_dimensions - 'vertices' - 'segments' = '{}'::jsonb
        AND CASE WHEN jsonb_typeof(outer_dimensions -> 'vertices') = 'array'
                      AND jsonb_typeof(outer_dimensions -> 'segments') = 'array'
                 THEN jsonb_array_length(outer_dimensions -> 'vertices') BETWEEN 3 AND 50
                      AND jsonb_array_length(outer_dimensions -> 'segments')
                          = jsonb_array_length(outer_dimensions -> 'vertices')
                 ELSE false END
        AND NOT jsonb_path_exists(outer_dimensions,
            '$.vertices[*] ? (!(@.type() == "object" && @.x.type() == "number" && @.y.type() == "number"))')
        AND NOT jsonb_path_exists(outer_dimensions,
            '$.segments[*] ? (!(@.type() == "object" && @.from.type() == "number" && @.to.type() == "number"
                                && (@.kind == "line" || (@.kind == "arc" && @.bulge.type() == "number"))))'),
        false));

ALTER TABLE icid.flags ALTER COLUMN area_share_fraction TYPE NUMERIC(9,8);

DO $$
DECLARE changed INT;
BEGIN
    SELECT count(*) INTO changed
    FROM icid.flags f FULL JOIN shares_068 s ON s.id = f.id
    WHERE f.area_share_fraction IS DISTINCT FROM s.share;
    IF changed <> 0 THEN
        RAISE EXCEPTION '068: % share(s) changed; nothing committed', changed;
    END IF;
END $$;

COMMIT;
