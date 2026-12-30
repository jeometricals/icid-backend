from importlib import import_module
from unittest.mock import patch
from uuid import UUID

import pytest

# ---------------------------------------------------------------------------
# A list ordered by when its rows were made ends on their id: rows written in one statement (an import) share the
# moment, and without a last key PostgreSQL may return them in another order after any rewrite of the table
# ---------------------------------------------------------------------------

ID = UUID("6f7a8b9c-0d1e-4f2a-8b3c-4d5e6f7a8b9c")

# Each list: its query module, how to call it, and the ORDER BY endings its statement must have
LISTS = [
    ("idr_flags", lambda q: q.list_idr_flags(ID, False), ["f.display_order, f.created_at, f.id;"]),
    ("idr_flags", lambda q: q.list_idr_flags(ID, True), ["f.display_order, f.created_at, f.id;"]),
    ("idr_segments", lambda q: q.list_idr_segments(ID, False), ["pg.page_number, s.created_at, s.segment_id;"]),
    ("idr_features", lambda q: q.list_idr_features(ID, False), ["pg.page_number, ft.created_at, ft.feature_id;"]),
    ("flags", lambda q: q.list_flags(ID), ["ORDER BY f.display_order, f.created_at, f.id;"]),
    ("flags", lambda q: q.list_flags_for_page(ID), ["ORDER BY f.display_order, f.created_at, f.id;"]),
    ("segments", lambda q: q.list_segments_for_page(ID), ["ORDER BY s.created_at, s.segment_id;"]),
    ("segments", lambda q: q.list_segments_for_pir(ID), ["ORDER BY pg.page_number, s.created_at, s.segment_id;"]),
    ("features", lambda q: q.list_features_for_page(ID), ["ORDER BY ft.created_at, ft.feature_id;"]),
    ("features", lambda q: q.list_features_for_pir(ID), ["ORDER BY pg.page_number, ft.created_at, ft.feature_id;"]),
    ("flag_measurements", lambda q: q.get_measurement(ID), ["ORDER BY f.display_order, f.created_at, f.id)"]),
    ("sidewalk_strip", lambda q: q.set_sidewalk_strip(ID, [], ID, []), ["ORDER BY display_order, id) FROM flipped"]),
    ("construction_report", lambda q: q.list_report_flags(ID, ID), ["ORDER BY f.display_order, f.created_at, f.id;"]),
    ("construction_report", lambda q: q.list_page_drawings([ID]),
     ["ORDER BY ft.created_at, ft.feature_id)", "ORDER BY sg.created_at, sg.segment_id)",
      "ORDER BY f.display_order, f.created_at, f.id)"]),
    ("idr_reports", lambda q: q.list_reports_for_idr(ID), ["ORDER BY page_number NULLS LAST, created_at, report_id;"]),
    ("ped_ramp_corners", lambda q: q.list_corners("HWS0023"),
     ["ORDER BY p.quadrant, p.ramp_type, p.created_at, p.id)", "c.corner_number, c.created_at, c.corner_id;"]),
    ("ped_ramp_attributes", lambda q: q.list_corner_ramps(ID),
     ["ORDER BY p.quadrant, p.ramp_type, p.created_at, p.id;"]),
    ("ped_ramp_photos", lambda q: q.list_photos(inspection_id=ID), ["f.photo_number, f.uploaded_at, f.id;"]),
    ("ped_ramp_tifs", lambda q: q.list_inspection_tifs(ID), ["ORDER BY t.created_at, t.id;"]),
    ("pirs", lambda q: q.list_pirs_for_property(ID), ["ORDER BY pir.digitized_at DESC, pir.id;"]),
]


@pytest.mark.parametrize("module,call,endings", LISTS)
def test_a_list_ordered_by_time_ends_on_the_id(module, call, endings):
    with patch(f"api.queries.{module}.run_query", return_value=[]) as run:
        call(import_module(f"api.queries.{module}"))
    sql = " ".join(run.call_args.args[0].split())
    for ending in endings:
        assert ending in sql
