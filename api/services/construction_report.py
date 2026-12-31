"""
The Construction Report (R1h): a property's as-built sheets for one approved IDR, on DOT form 5/95, as a letter-landscape
PDF drawn with ReportLab; and an IDR's reports, one PDF per property it claimed flags on, in a ZIP.

R1h.1a: one sheet per PIR page that holds flags the IDR claimed, in page order, "Sheet k of N". Every sheet repeats the
form; box 2 (the whole property's Construction Measure) is filled on sheet 1 only; each sheet's calculations list its
own flags, and the last adds the whole property's assessable totals. Flags are numbered across the sheets. A page's
match lines print dashed at their endpoints with a circled letter at each end and a caption naming the partner sheet
("SEE SHEET 2 OF 2"), or its PIR page when that page isn't printed.

What prints: the property and page 1's title block (box 1, the header line, boxes 3 to 5), the Construction Measure
(box 2, construction_measure.py), the sketch of the flags the IDR claimed with their non-assessable areas and the
features and segments around them (construction_sketch.py), the KEY, and the certification: the IDR inspector's
signature copy, dated the day the IDR was approved. A value ICID doesn't hold prints blank.

The sketch (R1h.3) takes the left two thirds of its band, as on DOT's sheets: each flag and area filled by what it is
(4" stippled, 7" in diagonal lines, what isn't assessed tinted blue and cross-hatched, a flag surveyed non-assessable
crossed through), numbered (1..n, A1..An) and labelled when the label fits; the property line along the top (PL, and
TAX MAP at scale when the title block has its width), the curb-to-curb at scale along the bottom (CC), the frontage
street under it and the cross streets at the sides. Slice Y2 adds the page's sidewalk strip, dashed red and labelled,
with its FRONTAGE (its first edge, the property line) above the TAX MAP's line, and the part of each flag outside it,
clipped at approval, as a "clipped at PL" piece of the calculations. The right third is the calculations panel
(construction_measure.calc_groups), whose totals are box 2's.

R1h.4 brings it closer still: flags that abut are drawn as one slab with light division lines (construction_slabs.py),
each slab labelled once and dimensioned along a side where nothing else is (straps); a driveway is striped and labelled
DW with its width; a depressed curb (a curb cut) is ticked at its ends and its length printed; the 4" and 7" tables
stand side by side when both have flags (the sketch gives up the width); and the inspector's signature is fitted to its
own Print Sign Date cell.

Phase 2c: a flag's and a bundle's row starts with its classification's chip (a small square in the workspace's colour,
named beside the panel's title); a flag its approval clipped is split at the strip, grey outside it; the strip is drawn
heavier, its first edge the most; a page's live trees take a line of the calculations no total counts; and an IDR's ZIP
carries each property's original PIR scan after its report (original_pir.py).
"""

import io
import logging
import math
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Callable, Optional
from uuid import UUID

from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from api.queries.construction_report import (
    find_report_idr,
    get_report_header,
    list_idr_report_properties,
    list_page_drawings,
    list_report_flags,
    list_report_scans,
)
from api.queries.match_lines import list_match_lines_for_pir
from api.schemas.property import display_address_of
from api.services.construction_measure import CalcGroup, CalcRow, Measure, bundle_numbers, calc_groups, compute_measure
from api.services.construction_sketch import (
    Fit,
    Point,
    SketchError,
    SketchItem,
    bounds_of,
    fit_to_pane,
    material,
    north_degrees,
    number_items,
    sketch_items,
)
from api.services.construction_slabs import edge_runs, group_bounds, slab_groups
from api.services.export_common import signed_date
from api.services.mappluto import source_display
from api.services.original_pir import scan_pdfs, with_scans
from api.services.property_line import effective_frontage, flag_clip
from api.services.signatures import fetch_signature_file

logger = logging.getLogger(__name__)

PAGE_WIDTH, PAGE_HEIGHT = landscape(letter)  # 792 x 612 points
LEFT, RIGHT = 36.0, PAGE_WIDTH - 36.0
FONT, BOLD, ITALIC, BOLD_ITALIC = "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique"
# The band between box 3 and the KEY: x, bottom y, width, height. The sketch takes its left part, the calculations
# panel the rest (Layout): CALC_WIDTH for one column of tables, CALC_WIDTH_TWO for the 4" and 7" side by side
BAND = (LEFT, 98.0, RIGHT - LEFT, 288.0)
CALC_WIDTH, CALC_WIDTH_TWO = 228.0, 300.0
# One column's tables split over two (a long sheet's): narrower than CALC_WIDTH_TWO, so a long sketch keeps its scale
CALC_WIDTH_SPLIT = 240.0
# Its title's height, and the least height a line of its tables may have
CALC_TITLE_HEIGHT = 16.0
MIN_CALC_LINE = 6.0
CALC_TOO_LONG_MESSAGE = ("This property has too many pieces for one sheet's calculations panel; split its flags "
                         "across PIR pages with a match line.")
# A match line on a sheet: its dash, its weight, and its end circles' radius
MATCH_LINE_DASH = (7, 4)
# A page's sidewalk strip (Slice Y2): dashed red, its first edge (the property line) heavier (Phase 2c), labelled; its
# FRONTAGE dimension stands this far above the PLs' line
STRIP_DASH = (4, 2)
STRIP_WIDTH, PROPERTY_LINE_WIDTH = 1.5, 2.0
# A claimed flag its approval clipped is drawn split at the strip (Phase 2c) when what the strip cuts off now is within
# this of what was billed (the strip may have been redrawn since), and at least this much is cut off
SPLIT_TOLERANCE_SF = Decimal("0.5")
MIN_SPLIT_SF = Decimal("0.5")
# The classification chips of the calculations (Phase 2c), in the sketch workspace's colours: fill, edge, words
CHIPS = {"constructed_4": ((0.145, 0.388, 0.922), (0.145, 0.388, 0.922), 'Constructed 4"'),
         "constructed_7": ((0.933, 0.851, 0.690), (0.631, 0.384, 0.027), 'Constructed 7"')}
STRIP_RGB = (0.8, 0.1, 0.1)
STRIP_LABEL_TEXT = "Sidewalk strip"
FRONTAGE_RISE = 20.0
MATCH_LINE_WIDTH = 1.6
MATCH_LINE_RADIUS = 5.0
MATCH_CAPTION_PT = 6.0
# A label printed inside a shape, and a number's circle
LABEL_PT = 6.5
# A note after a text in smaller italics: the tax map's source (Slice Y1), the strip's
NOTE_PT = 5
# The corner block, "Tax Map: W' × D'" at the sketch's top right (pilot sweep #2): its size, its baseline below the
# band's top (the fit's pane gives up as much), and its inset from the sketch's right edge
CORNER_PT = 7.0
CORNER_RISE = 10.0
CORNER_INSET = 6.0
MARK_RADIUS = 4.5
# A strap dimension: its text, and how far its line sits from the slab
STRAP_PT = 6.0
STRAP_GAP = 7.0
# The lane a strap takes beside a slab, which the overall dimensions keep clear of
STRAP_LANE = STRAP_GAP + STRAP_PT + 3
# The curb segments CC (the curb along the frontage) counts: every kind of curb, as DOT's sheets total it (HWS2014Q:
# CC= 34.25 is 17.16 depressed + 17.09 concrete)
CC_SEGMENT_TYPES = ("curb_concrete", "curb_concrete_depressed", "curb_steel_faced", "curb_steel_faced_corner", "curb_granite")
# The certification strip, as DOT's sheet lays it out (BLK_13140_LOT_49F, pilot sweep #2): its bottom and height (two
# rows of half that), the Inspected By block's left edge from the strip's, where its name and IR line start in it, the
# signature's box in it (x, bottom, width, height, from the block's left edge and the strip's bottom: right of the
# name, across both rows) and the Print Sign Date cell's width at the right end
CERT_Y, CERT_H = 20.0, 36.0
INSPECTED_X = 430.0
INSPECTED_TEXT_X = 84.5
SIGNATURE_BOX = (162.5, 13.0, 99.0, 23.0)
SIGNATURE_MAX_WIDTH = SIGNATURE_BOX[2]
PRINT_CELL_WIDTH = 28.0
# The class printed above the title, by property_type; a property without one (a ped ramp) is city property
PROPERTY_CLASS_LABELS = {"1_3_family": "1-3 FAMILY", "4_plus_family": "4+ FAMILY", "expedited": "EXPEDITED"}
CITY_PROPERTY = "CITY PROPERTY"
CENT = Decimal("0.01")

# Box 4's nine reasons, in the form's order: (the code a title block stores, the label); any other reason is dropped
VIOLATION_REASONS = (
    ("work_already_done", "Work Already Done"), ("distinctive_material", "Distinctive Material"),
    ("landmark", "Landmark District"), ("subway", "Subway"), ("tree", "Trees"), ("vault", "Vault"),
    ("scaffolding", "Scaffolding"), ("other_perm_obstruction", "Other Perm. Obstruction"),
    ("other_temp_obstruction", "Other Temp. Obstruction"),
)
PROPERTY_STATUSES = (("all_defects_corrected", "All Defects Corrected"),
                     ("some_defects_corrected", "Some Defects Corrected"), ("no_work_done", "No Work Done"))
CORNER_STATUSES = (("ped_ramp_installed", "Ped Ramp Installed ____"), ("no_ped_ramp_exists", "No Ped Ramps Exists"),
                   ("existing_ped_ramp", "Existing Ped Ramp"))
CERTIFICATION = ("I certify that this survey has been updated to reflect the condition of the sidewalk found "
                 "immediately prior to replacement")


@dataclass
class Layout:
    """How the band is shared: the sketch's width and where its drawing is fitted, the calculations panel, and its columns of tables."""

    sketch_width: float
    pane: tuple[float, float, float, float]
    calc_pane: tuple[float, float, float, float]
    columns: list[list[CalcGroup]]
    # One column's tables run on into a second, when they are too long for one (panel_columns)
    split: bool = False


def report_layout(groups: list[CalcGroup], split: bool = False) -> Layout:
    """
    Share the band between the sketch and the calculations: one column of tables, or the 4" (and 7" assessed as 4") beside the 7" when both have flags, or one column's tables running on into a second when split; the panel wider and the sketch narrower for two columns.
    Takes the calculations' groups (calc_groups) and whether to split one column's tables over two.
    Returns the Layout: the drawing fitted with room round it for the streets, PL, TAX MAP and CC.
    """
    left = [group for group in groups if group.thickness != "7in"]
    right = [group for group in groups if group.thickness == "7in"]
    columns = [left, right] if left and right else [groups]
    split = split and len(columns) == 1
    calc_width = CALC_WIDTH_TWO if len(columns) == 2 else CALC_WIDTH_SPLIT if split else CALC_WIDTH
    band_x, band_y, band_w, band_h = BAND
    sketch_width = band_w - calc_width - 12.0
    return Layout(sketch_width, (band_x + 26.0, band_y + 42.0, sketch_width - 52.0, band_h - 90.0),
                  (band_x + sketch_width + 4.0, band_y + 4.0, calc_width, band_h - 8.0), columns, split)


def panel_columns(layout: Layout, extra_lines: list[tuple[Any, ...]]) -> list[list[tuple[Any, ...]]]:
    """
    The calculations panel's columns, line by line: each column's tables (calc_lines), the last ending with the extra lines; when the layout is split, the one column's lines run on into a second at about half, never leaving a table's title or its column heads at the foot of the first.
    Takes the Layout and the lines the last column adds.
    Returns the columns' lines.
    """
    columns = [calc_lines(column) for column in layout.columns]
    columns[-1] = columns[-1] + extra_lines
    if not layout.split:
        return columns
    lines = columns[0]
    cut = (len(lines) + 1) // 2
    while 0 < cut < len(lines) and lines[cut - 1][0] in ("title", "heads"):
        cut -= 1
    return [lines[:cut], lines[cut:]]


@dataclass
class Sheet:
    """One printed sheet: its PIR page's number, its items and their Fit, its calculations and how the band is shared, and the lines its last column adds (the whole property's totals, on the last of several sheets; the page's trees)."""

    page_number: int
    items: list[SketchItem]
    fit: Fit
    groups: list[CalcGroup]
    layout: Layout
    extra_lines: list[tuple[Any, ...]]


class ReportNotFound(Exception):
    """No approved IDR covers the property's flags (or the IDR claimed none); the route's 404."""


class ReportReadError(Exception):
    """The report's data couldn't be read; the route's 500."""


@dataclass
class ReportFile:
    """A file to hand back: its name and bytes."""

    filename: str
    content: bytes


# ---------------------------------------------------------------------------------------------------------------------
# Gathering
# ---------------------------------------------------------------------------------------------------------------------

def _read(rows: Optional[Any]) -> Any:
    """
    Pass a query's result on, refusing a failed read.
    Takes what the query returned.
    Returns it; raises ReportReadError for None.
    """
    if rows is None:
        raise ReportReadError("Failed to read the Construction Report's data")
    return rows


def _signature(path: Optional[str], idr_id: UUID) -> Optional[ImageReader]:
    """
    Fetch the IDR's inspector signature copy, ready to stamp; best-effort, like the IDR export's.
    Takes the copy's path (None when the IDR has none) and the IDR's id (for the log).
    Returns the image, or None when there is none or it can't be fetched or read (logged; the line prints blank).
    """
    if not path:
        return None
    try:
        return ImageReader(io.BytesIO(fetch_signature_file(path)))
    except Exception as exc:  # noqa: BLE001 - a missing signature mustn't stop the report
        logger.error("Signature %s unavailable for the Construction Report of IDR %s: %s", path, idr_id, exc)
        return None


def file_stem(text: str) -> str:
    """
    Make text safe as a file name: anything but letters, digits, dots, dashes and underscores becomes one underscore.
    Takes the text.
    Returns the stem ("property" when nothing is left).
    """
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "property"


def match_line_caption(label: str, page_number: int, label_pages: dict[str, set[int]],
                       sheet_of_page: dict[int, int]) -> str:
    """
    Caption a match line on its sheet: the sheet its partner prints on, or the partner's PIR page when that page isn't printed, or the label alone when it has no partner.
    Takes the line's label, its page's number, the pages each label of the PIR is on, and each printed page's sheet number.
    Returns 'MATCH LINE "A" — SEE SHEET 2 OF 2', 'MATCH LINE "A" — SEE PIR PAGE 3' or 'MATCH LINE "A"'.
    """
    partners = sorted(label_pages.get(label, set()) - {page_number})
    if not partners:
        return f'MATCH LINE "{label}"'
    partner = partners[0]
    if partner in sheet_of_page:
        return f'MATCH LINE "{label}" — SEE SHEET {sheet_of_page[partner]} OF {len(sheet_of_page)}'
    return f'MATCH LINE "{label}" — SEE PIR PAGE {partner}'


def total_lines(measure: Measure) -> list[tuple[Any, ...]]:
    """
    The whole property's assessable totals, as the last of several sheets ends its calculations: per thickness with flags, Total - Non-Assessable = Assessable, as box 2 has them.
    Takes the whole property's Measure.
    Returns the calculation lines (calc_lines' kinds: title, subtraction).
    """
    lines: list[tuple[Any, ...]] = []
    for row in measure.rows:
        if row.total_sf:
            lines += [("title", f"All Sheets {row.label} Assessable"),
                      ("subtraction", row.total_sf, row.non_assessable_sf, row.assessable_sf)]
    return lines


def tree_lines(trees: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """
    The calculations' line for a page's trees (Phase 2c): how many and how much, for the record; no total counts them.
    Takes the page's trees (list_page_drawings' trees for it: one row, or none).
    Returns the line (calc_lines' note kind), or [] without trees.
    """
    return [("note", f"Trees: {row['flags']} flag{'' if row['flags'] == 1 else 's'}, "
                     f"{calc_amount(Decimal(str(row['area_sf'])))} SF (not billed)", False) for row in trees]


def _too_long(layout: Layout, extra_lines: list[tuple[Any, ...]]) -> bool:
    """
    Whether a sheet's calculations would print a line shorter than MIN_CALC_LINE.
    Takes the sheet's Layout and the lines its last column adds.
    Returns True when a column is too long.
    """
    return any(len(lines) * MIN_CALC_LINE > layout.calc_pane[3] - CALC_TITLE_HEIGHT
               for lines in panel_columns(layout, extra_lines))


def _render(property_id: UUID, idr_id: UUID) -> ReportFile:
    """
    Read one property's report for one IDR and draw it: one sheet per PIR page holding flags the IDR claimed, in page order.
    Takes the property's and the IDR's ids (the IDR approved, and claiming flags there).
    Returns the PDF; raises ReportNotFound when the IDR claimed no flag there, SketchError when a sheet's sketch or calculations can't go on it, and ReportReadError.
    """
    header = get_report_header(property_id, idr_id)
    flags = _read(list_report_flags(property_id, idr_id))
    if header is None or not flags:
        raise ReportNotFound("No approved IDR covers this property's flags")
    # The pages to print, in page order (every live flag is on a page since R1e)
    numbers = {flag["pir_page_id"]: flag["page_number"] for flag in flags if flag["pir_page_id"]}
    pages = sorted(numbers, key=lambda page_id: numbers[page_id])
    many = len(pages) > 1
    drawings = _read(list_page_drawings(pages)) if pages else {"features": [], "segments": []}
    lines = _read(list_match_lines_for_pir(flags[0]["pir_id"])) if pages else []
    label_pages: dict[str, set[int]] = {}
    for line in lines:
        label_pages.setdefault(line["label"], set()).add(line["page_number"])
    sheet_of_page = {numbers[page_id]: sheet for sheet, page_id in enumerate(pages, start=1)}

    per_page = []
    for page_id in pages or [None]:
        page_flags = [flag for flag in flags if flag["pir_page_id"] == page_id]
        number = numbers.get(page_id)
        # The drawings come back as JSON, their page ids as text
        page_drawings = {kind: [row for row in drawings.get(kind, []) if str(row.get("pir_page_id")) == str(page_id)]
                         for kind in ("features", "segments", "strips", "existing_flags", "trees")}
        page_lines = [{**line, "caption": match_line_caption(line["label"], number, label_pages, sheet_of_page)}
                      for line in lines if line["pir_page_id"] == page_id]
        per_page.append((number, page_flags,
                         sketch_items(page_flags, page_drawings, page_lines, number if many else None),
                         tree_lines(page_drawings["trees"])))

    labels = number_items(flags, [item for _, _, items, _ in per_page for item in items])
    rates = {"cost_per_sf_4in": header["cost_per_sf_4in"], "cost_per_sf_7in": header["cost_per_sf_7in"]}
    measure = compute_measure(flags, rates)
    numbers = bundle_numbers(flags, labels)
    min_width = _width_ft(header.get("tb_cc_curb_to_curb_ft"))
    sheets = []
    for index, (number, page_flags, items, trees) in enumerate(per_page):
        groups = calc_groups(page_flags, compute_measure(page_flags, rates) if many else measure, labels, numbers)
        layout = report_layout(groups)
        extra = total_lines(measure) if many and index == len(per_page) - 1 else []
        if _too_long(layout, extra):
            # One table too long for its column runs on into a second
            layout = report_layout(groups, split=True)
        if _too_long(layout, extra):
            raise SketchError(CALC_TOO_LONG_MESSAGE if not many else
                              f"PIR page {number} has too many pieces for one sheet's calculations panel; split its "
                              "flags across pages with a match line.")
        if trees:
            # For the record only: a panel with no room left for it goes without
            roomy = next((shared for shared in (layout, report_layout(groups, split=True))
                          if not _too_long(shared, extra + trees)), None)
            if roomy:
                layout, extra = roomy, extra + trees
        # The corner block's line at the top of the sketch (pilot sweep #2)
        pane = (layout.pane[0], layout.pane[1], layout.pane[2], layout.pane[3] - CORNER_RISE)
        if any(item.kind == "strip" for item in items):
            # Room above the TAX MAP line for the strip's FRONTAGE
            pane = (pane[0], pane[1], pane[2], pane[3] - FRONTAGE_RISE)
        fit = fit_to_pane(items, pane, min_width, number if many else None)
        sheets.append(Sheet(number or 1, items, fit, groups, layout, extra))

    signature = _signature(header["inspector_signature_path"], idr_id)
    content = draw_report(header, measure, sheets, signature, north_degrees(header["north_bearing"]), labels)
    address = _address(header)
    return ReportFile(f"{file_stem(address)}_construction_report.pdf", content)


def property_report(property_id: UUID, idr_id: Optional[UUID] = None) -> ReportFile:
    """
    Make a property's Construction Report: for the given IDR, or by default the most recently approved one that claimed a flag on it.
    Takes the property's id and, optionally, the IDR's.
    Returns the PDF; raises ReportNotFound when no approved IDR (or not the given one) covers the property's flags, SketchError and ReportReadError.
    """
    found = _read(find_report_idr(property_id, idr_id))
    if not found:
        raise ReportNotFound("No approved IDR covers this property's flags")
    return _render(property_id, found[0]["idr_id"])


def idr_reports(idr: dict[str, Any]) -> ReportFile:
    """
    Make an approved IDR's Construction Reports, one PDF per property it claimed flags on, in one ZIP (names made unique), each followed by its original PIR scan (Phase 2c; original_pir.with_scans).
    Takes the IDR dict (idr_id, idr_number).
    Returns the ZIP; raises ReportNotFound when it claimed none, SketchError (naming the property) when one property's sketch can't go on one sheet, and ReportReadError.
    """
    properties = _read(list_idr_report_properties(idr["idr_id"]))
    if not properties:
        raise ReportNotFound("This IDR claimed no flags")
    reports, names = [], set()
    for prop in properties:
        try:
            report = _render(prop["id"], idr["idr_id"])
        except SketchError as exc:
            raise SketchError(f"{_address(prop)}: {exc}") from exc
        name, count = report.filename, 2
        while name in names:
            name = report.filename.replace(".pdf", f"_{count}.pdf")
            count += 1
        names.add(name)
        reports.append((str(prop["id"]), name, report.content))
    pages = list_report_scans([prop["id"] for prop in properties])
    if pages is None:
        # The reports still go out: every property's scan is named as unavailable
        logger.warning("PIR scans couldn't be looked up for the Construction Reports of IDR %s", idr["idr_id"])
    scans = {str(prop["id"]): None for prop in properties} if pages is None else scan_pdfs(pages)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in with_scans(reports, scans):
            archive.writestr(name, content)
    return ReportFile(f"IDR_{file_stem(idr.get('idr_number') or str(idr['idr_id']))}_construction_reports.zip",
                      buffer.getvalue())


# ---------------------------------------------------------------------------------------------------------------------
# What the form prints, as text
# ---------------------------------------------------------------------------------------------------------------------

def _address(row: dict[str, Any]) -> str:
    """
    Label a property as the report does (its display address).
    Takes a row with the property's kind (property_kind or kind) and address fields.
    Returns the label.
    """
    return display_address_of(row.get("property_kind") or row.get("kind"), row.get("address"),
                              row.get("intersection_street_1"), row.get("intersection_street_2"), row.get("quadrant"),
                              row.get("facing_street"))


def _name(first: Optional[str], last: Optional[str]) -> str:
    """
    A person's name for the form.
    Takes the first and last name (either may be missing).
    Returns "First Last", or "" when neither is known.
    """
    return " ".join(part for part in (first, last) if part)


def iso_day(value: Optional[date | datetime]) -> str:
    """
    A date as the report prints it: ISO, a time taken as its day in New York (as the IDR export dates signatures).
    Takes a date, a time, or None.
    Returns YYYY-MM-DD, or "" for None.
    """
    if value is None:
        return ""
    return (signed_date(value) if isinstance(value, datetime) else value).isoformat()


def square_feet(value: Decimal) -> str:
    """
    Square feet for the form: two decimal places, thousands separated.
    Takes the amount.
    Returns the text, "—" for none.
    """
    return f"{value.quantize(CENT, rounding=ROUND_HALF_UP):,.2f}" if value else "—"


def dollars(value: Optional[Decimal]) -> str:
    """
    Money for the form: dollars and cents.
    Takes the amount (None when there is no rate).
    Returns the text, "" for None.
    """
    return "" if value is None else f"${Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP):,.2f}"


def feet(value: float) -> str:
    """
    A length in feet for a sketch label, as short as it can be: 5', 5.5', 12.25'.
    Takes the length.
    Returns the label.
    """
    return f"{round(float(value), 2):g}'"


def _width_ft(value: Optional[Decimal]) -> float:
    """
    A title block's width in feet, for fitting the sketch.
    Takes the width (None when not set).
    Returns it, 0 when not set.
    """
    return float(value) if value else 0.0


def tax_map_block(header: dict[str, Any]) -> Optional[tuple[str, Optional[str]]]:
    """
    The corner block's words (pilot sweep #2): the lot's tax-map width and depth, both always, an em-dash for one not
    known, and where they came from. The width is page 1's title block's (a manual one wins), else the property's
    MapPLUTO frontage when the title block has none; the depth is only ever the property's (a title block has none), so
    two sources print as "(Manual / MapPLUTO 26v2)".
    Takes the header row (tb_tax_map_width_ft and tb_tax_map_source; the property's tax_map_frontage_ft,
    tax_map_depth_ft and tax_map_source; property_kind).
    Returns ("Tax Map: 16.67' × 100.17'", "(MapPLUTO 26v2)" or None without a source), or None for a ped ramp.
    """
    if header.get("property_kind", "sidewalk") != "sidewalk":
        return None
    if header.get("tb_tax_map_width_ft") is not None or header.get("tb_tax_map_source") is not None:
        width, width_source = header.get("tb_tax_map_width_ft"), header.get("tb_tax_map_source")
    else:
        width, width_source = header.get("tax_map_frontage_ft"), header.get("tax_map_source")
    depth = header.get("tax_map_depth_ft")
    sources = []
    for value, source in ((width, width_source), (depth, header.get("tax_map_source"))):
        words = source_display(source) if value is not None else None
        if words and words not in sources:
            sources.append(words)
    text = "Tax Map: " + " × ".join(width_text(value) if value is not None else "—" for value in (width, depth))
    return text, f"({' / '.join(sources)})" if sources else None


def width_text(value: Decimal) -> str:
    """
    A dimension as the sketch prints it, as DOT's sheets do: two decimal places and a foot mark.
    Takes the width in feet.
    Returns e.g. "40.00'".
    """
    return f"{Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP):,.2f}'"


def reason_text(reason: Optional[str]) -> str:
    """
    What a non-assessable piece is, as its label inside the sketch says it: the reason in words ("Grass", "Tree Pit"), or "Non-Ass." for none or an "other" one.
    Takes the reason code.
    Returns the label.
    """
    if not reason or reason.startswith("other"):
        return "Non-Ass."
    return reason.replace("_", " ").title()


# The materials labelled by name alone (pilot sweep #3)
MATERIAL_LABELS = {"corner_quadrant": "Corner Qd", "existing": "Existing"}


def material_label(item: SketchItem) -> str:
    """
    The label printed inside a flag or an area: 4" Conc. or 7" Conc. for an assessable flag; for a driveway, its width and DW ("17.16' DW", its width across the sheet); Corner Qd for a corner quadrant and Existing for an existing flag (pilot sweep #3); the reason for any other flag surveyed non-assessable or area.
    Takes the item.
    Returns the label; "" for a feature or a segment.
    """
    if material(item) == "driveway":
        if not item.points:
            return "DW"
        min_x, _, max_x, _ = bounds_of(item.points)
        return f"{width_text(Decimal(str(round(max_x - min_x, 2))))} DW"
    if material(item) in MATERIAL_LABELS:
        return MATERIAL_LABELS[material(item)]
    if item.kind == "area":
        return reason_text(item.source.get("reason"))
    if item.kind != "flag":
        return ""
    if not item.source["surveyed_is_assessable"]:
        return reason_text(item.source.get("surveyed_non_assessable_reason"))
    return '4" Conc.' if item.source["surveyed_thickness"] == "4in" else '7" Conc.'


def calc_amount(value: Decimal) -> str:
    """
    A square-foot figure in the calculations panel: two decimal places, thousands separated, 0.00 for none.
    Takes the amount.
    Returns the text.
    """
    return f"{value.quantize(CENT, rounding=ROUND_HALF_UP):,.2f}"


def calc_lines(groups: list[CalcGroup]) -> list[tuple[Any, ...]]:
    """
    The calculations panel line by line: per thickness, its title, the column heads, a row per flag, each bundle (Slice Y3b-2: "Measurement M1 (Flags 1-3)", the row of its flags' own areas, then its derivation) and the total; the non-assessable title, heads, pieces, any adjustment and total (when it has any); and the assessable line (Total - Non-Assessable, or the total alone).
    Takes the groups (calc_groups).
    Returns the lines, each a tuple naming its kind first: title, heads, row, note (its text and whether bold), total, adjustment, subtraction.
    """
    lines: list[tuple[Any, ...]] = []
    for group in groups:
        lines += [("title", f"Total {group.label}"), ("heads",)]
        lines += [("row", row) for row in group.rows]
        for bundle in group.bundles:
            lines += [("note", f"Measurement M{bundle.number} (Flags {bundle.flags})", True),
                      ("row", CalcRow(f"M{bundle.number}", f"Flags {bundle.flags}", "", bundle.own_area,
                                      classification=bundle.classification))]
            lines += [("note", text, False) for text in bundle.lines]
        lines.append(("total", group.total))
        has_non = bool(group.non_assessable_rows) or group.adjustment != 0
        if has_non:
            lines += [("title", f"Total {group.label} Non-Assessable"), ("heads",)]
            lines += [("row", row) for row in group.non_assessable_rows]
            if group.adjustment != 0:
                lines.append(("adjustment", group.adjustment))
            lines.append(("total", group.non_assessable))
        lines.append(("title", f"Total {group.label} Assessable"))
        lines.append(("subtraction", group.total, group.non_assessable, group.assessable) if has_non
                     else ("total", group.assessable))
    return lines


# ---------------------------------------------------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------------------------------------------------

def _text(c: Canvas, x: float, y: float, text: str, size: float = 7, font: str = FONT, width: Optional[float] = None,
          align: str = "left") -> None:
    """
    Write a line of text, shrunk (down to 4 pt) to fit a width when one is given.
    Takes the canvas, the position, the text, its size and font, the width it must fit and how it is aligned (left, centre, right).
    Returns nothing.
    """
    if width is not None:
        while size > 4 and stringWidth(text, font, size) > width:
            size -= 0.25
    c.setFont(font, size)
    {"left": c.drawString, "centre": c.drawCentredString, "right": c.drawRightString}[align](x, y, text)


def _box(c: Canvas, x: float, y: float, w: float, h: float, number: Optional[int] = None, title: str = "") -> None:
    """
    Draw one of the form's boxes, its circled number and title at its top-left.
    Takes the canvas, the box (x, bottom y, width, height), its number and title.
    Returns nothing.
    """
    c.setLineWidth(0.8)
    c.rect(x, y, w, h)
    if number is not None:
        c.circle(x + 8, y + h - 7, 4.5)
        _text(c, x + 8, y + h - 9.2, str(number), 6, BOLD, align="centre")
        _text(c, x + 16, y + h - 9.5, title, 6.5, BOLD)


def _checkbox(c: Canvas, x: float, y: float, label: str, checked: bool, width: float) -> None:
    """
    Draw a checkbox and its label, an X in it when checked.
    Takes the canvas, the box's bottom-left corner, the label, whether it is checked and the room the label has.
    Returns nothing.
    """
    c.setLineWidth(0.6)
    c.rect(x, y, 6, 6)
    if checked:
        c.line(x + 1, y + 1, x + 5, y + 5)
        c.line(x + 1, y + 5, x + 5, y + 1)
    _text(c, x + 9, y + 0.8, label, 6.5, width=width - 9)


def property_class(property_type: Optional[str]) -> str:
    """
    The property's class as the report's header prints it.
    Takes the property's property_type (None for a ped ramp).
    Returns its label (PROPERTY_CLASS_LABELS), or CITY PROPERTY when it has none.
    """
    return PROPERTY_CLASS_LABELS.get(property_type or "", CITY_PROPERTY)


def _chrome(c: Canvas, header: dict[str, Any], sheet: int = 1, sheets: int = 1) -> None:
    """
    Draw the form's chrome: the title bar ("Sheet k of N"), the vertical margins and the header line.
    Takes the canvas, the report's header row, and this sheet's number and how many there are.
    Returns nothing.
    """
    _text(c, PAGE_WIDTH / 2, 590, "CONSTRUCTION REPORT", 14, BOLD, align="centre")
    _text(c, LEFT, 592, property_class(header.get("property_type")), 8, BOLD)
    _text(c, RIGHT, 592, f"Sheet {sheet} of {sheets}", 8, align="right")
    for x, angle, text in ((20, 90, "55 Water Street, New York, NY 10041"),
                           (PAGE_WIDTH - 20, 270, "New York City Department of Transportation")):
        c.saveState()
        c.translate(x, PAGE_HEIGHT / 2)
        c.rotate(angle)
        _text(c, 0, 0, text, 7, align="centre")
        c.restoreState()
    fields = (("Contract No.", header.get("tb_contract_no")), ("Violation No.", header.get("tb_violation_no")),
              ("Boro", header.get("boro")))
    x = LEFT
    for label, value in fields:
        _text(c, x, 570, label, 8, BOLD)
        start = x + stringWidth(label, BOLD, 8) + 4
        c.setLineWidth(0.4)
        c.line(start, 568, start + 150, 568)
        _text(c, start + 3, 570, value or "", 8, width=146)
        x = start + 170


def _property_box(c: Canvas, header: dict[str, Any]) -> None:
    """
    Draw box 1, the property's information, and who surveyed, digitized and checked it.
    Takes the canvas and the report's header row.
    Returns nothing.
    """
    x, y, w, h = LEFT, 452.0, 264.0, 108.0
    _box(c, x, y, w, h, 1, "PROPERTY INFORMATION")
    survey = " ".join(part for part in (header.get("inspector_initials"), iso_day(header.get("inspector_sign_date")))
                      if part)
    computerized = " ".join(part for part in (_name(header.get("digitizer_first_name"),
                                                    header.get("digitizer_last_name")),
                                              iso_day(header.get("digitized_at"))) if part)
    checked = " ".join(part for part in (_name(header.get("re_first_name"), header.get("re_last_name")),
                                         iso_day(header.get("re_signed_at"))) if part)
    rows = (
        ("Property Address", _address(header)), ("Block", header.get("block") or ""), ("Lot", header.get("lot") or ""),
        ("Date Violation Notice Issued", iso_day(header.get("tb_date_notice_issued"))),
        ("Date Excavated", iso_day(header.get("tb_date_excavated"))),
        ("Date Constructed", iso_day(header.get("tb_date_constructed"))),
        ("Survey", survey), ("Computerized by", computerized), ("Checked by", checked),
    )
    _text(c, x + w - 6, y + h - 9.5, "Print Sign & Date", 5.5, ITALIC, align="right")
    row_height = (h - 16) / len(rows)
    for index, (label, value) in enumerate(rows):
        line_y = y + h - 16 - (index + 1) * row_height + 2.5
        _text(c, x + 6, line_y, label, 6.5, BOLD, width=100)
        c.setLineWidth(0.3)
        c.line(x + 110, line_y - 1.5, x + w - 6, line_y - 1.5)
        _text(c, x + 112, line_y, value, 6.5, width=w - 120)


def _measure_box(c: Canvas, measure: Optional[Measure]) -> None:
    """
    Draw box 2, the Construction Measure: a row per thickness and the two estimates; on a sheet after the first, the box and its headings only, as DOT's sheets leave it.
    Takes the canvas and the Measure (None: drawn blank).
    Returns nothing.
    """
    x, y, w, h = LEFT + 270, 452.0, RIGHT - LEFT - 270, 108.0
    _box(c, x, y, w, h, 2, "CONSTRUCTION MEASURE")
    columns = ("Total Sq.Ft", "Non-Assessable Sq.Ft", "Assessable Sq.Ft", "Assessable Cost/SF", "Total Cost")
    label_width = 132.0
    column_width = (w - label_width - 12) / len(columns)
    top = y + h - 26
    for index, title in enumerate(columns):
        _text(c, x + 6 + label_width + (index + 0.5) * column_width, top, title, 6, BOLD, column_width - 4, "centre")
    if measure is None:
        _text(c, x + 6, y + 8, "Estimated Sq.Ft", 7, BOLD)
        _text(c, x + w / 2, y + 8, "Estimated Cost", 7, BOLD)
        return
    c.setLineWidth(0.3)
    for index, row in enumerate(measure.rows):
        line_y = top - 16 * (index + 1)
        c.line(x + 6, line_y - 4, x + w - 6, line_y - 4)
        _text(c, x + 6, line_y, row.label, 6.5, BOLD, width=label_width - 4)
        values = (square_feet(row.total_sf), square_feet(row.non_assessable_sf), square_feet(row.assessable_sf),
                  dollars(row.rate), dollars(row.cost) if row.total_sf else "—")
        for column, value in enumerate(values):
            _text(c, x + 6 + label_width + (column + 1) * column_width - 4, line_y, value, 7, width=column_width - 6,
                  align="right")
    _text(c, x + 6, y + 8, "Estimated Sq.Ft", 7, BOLD)
    _text(c, x + 80, y + 8, square_feet(measure.estimated_sf), 7.5)
    _text(c, x + w / 2, y + 8, "Estimated Cost", 7, BOLD)
    _text(c, x + w / 2 + 70, y + 8, dollars(measure.estimated_cost), 7.5)


def _status_boxes(c: Canvas, header: dict[str, Any]) -> None:
    """
    Draw boxes 3 to 5: the property's status, why the violation wasn't removed, and the corner's ped ramps.
    Takes the canvas and the report's header row.
    Returns nothing.
    """
    y, h = 392.0, 54.0
    status = header.get("tb_property_status")
    x, w = LEFT, 176.0
    _box(c, x, y, w, h, 3, "PROPERTY STATUS")
    for index, (code, label) in enumerate(PROPERTY_STATUSES):
        _checkbox(c, x + 8, y + h - 24 - index * 11, label, status == code, w - 14)

    reasons = set(header.get("tb_violation_not_removed_due_to") or [])
    x, w = LEFT + 182, 356.0
    _box(c, x, y, w, h, 4, "VIOLATION NOT REMOVED DUE TO")
    for index, (code, label) in enumerate(VIOLATION_REASONS):
        column, row = divmod(index, 3)
        _checkbox(c, x + 8 + column * (w - 12) / 3, y + h - 24 - row * 11, label, code in reasons, (w - 12) / 3 - 4)

    corner = header.get("tb_corner_property_status")
    x, w = LEFT + 544, RIGHT - LEFT - 544
    _box(c, x, y, w, h, 5, "CORNER PROPERTIES")
    for index, (code, label) in enumerate(CORNER_STATUSES):
        _checkbox(c, x + 8, y + h - 24 - index * 11, label, corner == code, w - 14)


def _path(c: Canvas, points: list[tuple[float, float]], close: bool = True) -> Any:
    """
    Make a path through some sheet points.
    Takes the canvas, the points and whether to close it.
    Returns the path.
    """
    path = c.beginPath()
    path.moveTo(*points[0])
    for point in points[1:]:
        path.lineTo(*point)
    if close:
        path.close()
    return path


def _fill_pattern(c: Canvas, path: Any, points: list[tuple[float, float]], pattern: Callable[..., None]) -> None:
    """
    Fill a shape with a pattern drawn over its bounding box and clipped to it.
    Takes the canvas, the shape's path and points, and the pattern (called with the canvas and the box).
    Returns nothing.
    """
    c.saveState()
    c.clipPath(path, stroke=0, fill=0)
    pattern(c, *bounds_of(points))
    c.restoreState()


def _stipple(c: Canvas, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
    """
    The 4" fill: a grid of fine dots, drawn as one path.
    Takes the canvas and the box to cover.
    Returns nothing.
    """
    c.setFillColorRGB(0.35, 0.35, 0.35)
    dots = c.beginPath()
    step, row = 3.2, 0
    y = min_y
    while y <= max_y:
        x = min_x + (step / 2 if row % 2 else 0)
        while x <= max_x:
            dots.rect(x - 0.3, y - 0.3, 0.6, 0.6)
            x += step
        y += step
        row += 1
    c.drawPath(dots, stroke=0, fill=1)


def _lines_45(c: Canvas, min_x: float, min_y: float, max_x: float, max_y: float, step: float,
              rising: bool = True) -> None:
    """
    Draw parallel lines at 45 degrees across a box, in the stroke already set.
    Takes the canvas, the box, the spacing between lines and which way they run (up to the right, or down).
    Returns nothing.
    """
    span = max_y - min_y
    x = min_x - span
    while x <= max_x:
        if rising:
            c.line(x, min_y, x + span, max_y)
        else:
            c.line(x, max_y, x + span, min_y)
        x += step


def _diagonal(c: Canvas, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
    """
    The 7" fill: diagonal lines at 45 degrees.
    Takes the canvas and the box to cover.
    Returns nothing.
    """
    c.setStrokeColorRGB(0.35, 0.35, 0.35)
    c.setLineWidth(0.4)
    _lines_45(c, min_x, min_y, max_x, max_y, 4.0)


def _cross_hatch(c: Canvas, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
    """
    What isn't assessed: a light-blue tint (25%) under a cross-hatch.
    Takes the canvas and the box to cover.
    Returns nothing.
    """
    c.setFillColorRGB(0.29, 0.53, 0.86)
    c.setFillAlpha(0.25)
    c.rect(min_x, min_y, max_x - min_x, max_y - min_y, stroke=0, fill=1)
    c.setFillAlpha(1)
    c.setStrokeColorRGB(0.29, 0.45, 0.70)
    c.setLineWidth(0.3)
    _lines_45(c, min_x, min_y, max_x, max_y, 5.0)
    _lines_45(c, min_x, min_y, max_x, max_y, 5.0, rising=False)


def _driveway(c: Canvas, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
    """
    A driveway's fill: dense stripes at 30 degrees, as DOT's sheets mark DW.
    Takes the canvas and the box to cover.
    Returns nothing.
    """
    c.setStrokeColorRGB(0.45, 0.45, 0.45)
    c.setLineWidth(0.3)
    rise = math.tan(math.radians(30))
    span = (max_y - min_y) / rise
    x = min_x - span
    while x <= max_x:
        c.line(x, min_y, x + span, max_y)
        x += 3.0


def _no_fill(c: Canvas, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
    """
    A corner quadrant's fill (pilot sweep #3): none, its outline alone shows it.
    Takes the canvas and the box to cover.
    Returns nothing.
    """


# An existing flag's grey (pilot sweep #3)
EXISTING_GREY = (0.86, 0.86, 0.86)


def _grey(c: Canvas, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
    """
    An existing flag's fill (pilot sweep #3): light grey.
    Takes the canvas and the box to cover.
    Returns nothing.
    """
    c.setFillColorRGB(*EXISTING_GREY)
    c.rect(min_x, min_y, max_x - min_x, max_y - min_y, stroke=0, fill=1)


def _outside_hatch(c: Canvas, min_x: float, min_y: float, max_x: float, max_y: float) -> None:
    """
    The part of a clipped flag outside the sidewalk strip (Phase 2c): light grey under a grey cross-hatch.
    Takes the canvas and the box to cover.
    Returns nothing.
    """
    _grey(c, min_x, min_y, max_x, max_y)
    c.setStrokeColorRGB(0.45, 0.45, 0.45)
    c.setLineWidth(0.3)
    _lines_45(c, min_x, min_y, max_x, max_y, 4.0)
    _lines_45(c, min_x, min_y, max_x, max_y, 4.0, rising=False)


# Each material's fill
_FILLS = {"4in": _stipple, "7in": _diagonal, "non_assessable": _cross_hatch, "driveway": _driveway,
          "corner_quadrant": _no_fill, "existing": _grey}


def _centre(points: list[tuple[float, float]]) -> tuple[float, float]:
    """
    The middle of some points' bounding box.
    Takes the points.
    Returns (x, y).
    """
    min_x, min_y, max_x, max_y = bounds_of(points)
    return (min_x + max_x) / 2, (min_y + max_y) / 2


# Each feature type's glyph: a filled dot, a circled cross, a hatched square, or text in a small box
_GLYPH_TEXT = {"utility_cover": "U", "mail_box": "MB", "telephone": "TEL", "cellar_door": "CD", "tree_pit": "T",
               "fire_alarm": "FA", "detectable_warning": "DW", "meter": "M", "other": "?"}


def draw_glyph(c: Canvas, kind: str, x: float, y: float, size: float = 7.0) -> None:
    """
    Draw a feature's glyph, as the KEY shows it.
    Takes the canvas, the feature type (or 'non_assessable_flag', 'corner_quadrant', 'existing', 'north'), its centre and its size.
    Returns nothing.
    """
    half = size / 2
    c.setLineWidth(0.6)
    c.setStrokeColorRGB(0, 0, 0)
    c.setFillColorRGB(0, 0, 0)
    if kind == "hydrant":
        c.circle(x, y, half * 0.8, stroke=1, fill=1)
    elif kind == "detectable_warning":
        _text(c, x, y - 2, "DWS", 6, BOLD, align="centre")
    elif kind == "pole":
        c.circle(x, y, half * 0.8)
        c.line(x - half * 0.8, y, x + half * 0.8, y)
        c.line(x, y - half * 0.8, x, y + half * 0.8)
    elif kind == "manhole":
        c.circle(x, y, half * 0.8)
        c.line(x - half * 0.6, y - half * 0.6, x + half * 0.6, y + half * 0.6)
    elif kind == "grate":
        c.rect(x - half, y - half, size, size)
        for offset in (-half / 2, 0, half / 2):
            c.line(x + offset, y - half, x + offset, y + half)
    elif kind == "sign_or_meter":
        c.circle(x, y + half * 0.4, half * 0.35, stroke=1, fill=1)
        c.line(x, y + half * 0.4, x, y - half)
    elif kind == "non_assessable_flag":
        c.line(x - half, y - half, x + half, y + half)
        c.line(x - half, y + half, x + half, y - half)
    elif kind == "corner_quadrant":
        # A quarter circle on its right angle, as the shape is drawn
        wedge = c.beginPath()
        wedge.moveTo(x - half, y - half)
        wedge.lineTo(x + half, y - half)
        wedge.arcTo(x - 3 * half, y - 3 * half, x + half, y + half, startAng=0, extent=90)
        wedge.close()
        c.setFillColorRGB(1, 1, 1)
        c.drawPath(wedge, stroke=1, fill=1)
    elif kind == "existing":
        c.setFillColorRGB(*EXISTING_GREY)
        c.rect(x - half, y - half, size, size, stroke=1, fill=1)
    elif kind == "north":
        draw_north(c, x, y, 0, size)
    else:
        c.setFillColorRGB(1, 1, 1)
        c.rect(x - half * 1.3, y - half, size * 1.3, size, stroke=1, fill=1)
        c.setFillColorRGB(0, 0, 0)
        _text(c, x, y - half * 0.55, _GLYPH_TEXT.get(kind, "?"), size * 0.6, BOLD, size * 1.2, "centre")


def draw_north(c: Canvas, x: float, y: float, degrees: float, size: float = 14.0) -> None:
    """
    Draw the north arrow, an arrow with an N, pointing the given way.
    Takes the canvas, its centre, degrees clockwise from straight up, and its length.
    Returns nothing.
    """
    c.saveState()
    c.translate(x, y)
    c.rotate(-degrees)
    c.setLineWidth(0.8)
    c.setFillColorRGB(0, 0, 0)
    c.line(0, -size / 2, 0, size / 2)
    c.drawPath(_path(c, [(0, size / 2), (-size / 5, size / 6), (size / 5, size / 6)]), stroke=1, fill=1)
    _text(c, 0, size / 2 + 2, "N", size * 0.45, BOLD, align="centre")
    c.restoreState()


def split_flags(items: list[SketchItem]) -> set[str]:
    """
    The flags drawn split at their page's sidewalk strip (Phase 2c): those the IDR's approval clipped, by MIN_SPLIT_SF or more, when the strip as it is now still cuts off what was billed (within SPLIT_TOLERANCE_SF; otherwise the flag is drawn whole and logged, until an admin re-clips the property).
    Takes the sheet's items (the strip's source holding its points as stored).
    Returns their ids, as text.
    """
    strip = next((item.source["points"] for item in items if item.kind == "strip"), None)
    split = set()
    for item in items:
        billed = Decimal(str(item.source.get("clipped_sf") or 0)) if item.kind == "flag" else Decimal(0)
        if billed <= 0:
            continue
        now = flag_clip({**item.source, "sidewalk_strip_points": strip})
        if now is None or abs(now["clipped_sf"] - billed) > SPLIT_TOLERANCE_SF:
            logger.warning("Flag %s drawn whole: its sidewalk strip cuts off %s SF, its IDR billed %s; re-clip the property",
                           item.source["id"], now["clipped_sf"] if now else 0, billed)
        elif billed >= MIN_SPLIT_SF:
            split.add(str(item.source["id"]))
    return split


def _draw_piece(c: Canvas, item: SketchItem, points: list[tuple[float, float]], outline: bool = True,
                strip: Optional[list[tuple[float, float]]] = None) -> None:
    """
    Draw a flag, a non-assessable area or an existing flag: white, filled by its material (_FILLS), outlined (an area or an existing flag more finely; a flag of a slab is outlined by its slab instead), and a flag surveyed non-assessable crossed through, as the KEY's Non-Assessable Flag, but a corner quadrant (pilot sweep #3: the KEY has its own entry). One split at the sidewalk strip (Phase 2c) keeps its material inside the strip only, grey outside.
    Takes the canvas, the item, its points on the sheet, whether to outline it and, for a split one, the strip's points on the sheet.
    Returns nothing.
    """
    path = _path(c, points)
    c.setFillColorRGB(1, 1, 1)
    c.drawPath(path, stroke=0, fill=1)
    if strip:
        _fill_pattern(c, path, points, _outside_hatch)
        c.saveState()
        c.clipPath(_path(c, strip), stroke=0, fill=0)
        c.setFillColorRGB(1, 1, 1)
        c.drawPath(_path(c, points), stroke=0, fill=1)
        _fill_pattern(c, _path(c, points), points, _FILLS[material(item)])
        c.restoreState()
    else:
        _fill_pattern(c, path, points, _FILLS[material(item)])
    c.setStrokeColorRGB(0, 0, 0)
    if outline:
        c.setLineWidth(0.8 if item.kind == "flag" else 0.5)
        c.drawPath(_path(c, points), stroke=1, fill=0)
    if item.kind == "flag" and not item.source["surveyed_is_assessable"] and material(item) != "corner_quadrant":
        min_x, min_y, max_x, max_y = bounds_of(points)
        c.setLineWidth(0.5)
        c.line(min_x, min_y, max_x, max_y)
        c.line(min_x, max_y, max_x, min_y)


def _mark(c: Canvas, x: float, y: float, text: str, filled: bool) -> None:
    """
    Draw a piece's number in a circle: black on white for a flag's, white on blue for an A-number, as DOT's sheets do.
    Takes the canvas, the circle's centre, the number and whether it is an A-number.
    Returns nothing.
    """
    c.setLineWidth(0.5)
    c.setStrokeColorRGB(0, 0, 0)
    if filled:
        c.setFillColorRGB(0.20, 0.42, 0.78)
    else:
        c.setFillColorRGB(1, 1, 1)
    c.circle(x, y, MARK_RADIUS, stroke=1, fill=1)
    if filled:
        c.setFillColorRGB(1, 1, 1)
    else:
        c.setFillColorRGB(0, 0, 0)
    _text(c, x, y - 1.9, text, 5.5 if len(text) < 3 else 4.5, BOLD, MARK_RADIUS * 2 - 1, "centre")
    c.setFillColorRGB(0, 0, 0)


def label_fits(text: str, points: list[tuple[float, float]]) -> bool:
    """
    Whether a label can be printed inside a shape: its footprint at least the label's width (and a margin) across and 20 points tall.
    Takes the label and the shape's points on the sheet.
    Returns True when it fits.
    """
    min_x, min_y, max_x, max_y = bounds_of(points)
    return bool(text) and stringWidth(text, BOLD, LABEL_PT) + 8 <= max_x - min_x and max_y - min_y >= 20


Box = tuple[float, float, float, float]
Point = tuple[float, float]


def _overlaps(box: Box, others: list[Box]) -> bool:
    """
    Whether a box overlaps any of some others.
    Takes the box and the others, each (min x, min y, max x, max y).
    Returns True when it does.
    """
    return any(box[0] < other[2] and other[0] < box[2] and box[1] < other[3] and other[1] < box[3]
               for other in others)


def piece_marks(item: SketchItem, points: list[tuple[float, float]],
                labels: dict[str, str]) -> list[tuple[float, float, str, bool]]:
    """
    Where a flag's or an area's numbers go: a flag's number at its top-left corner and, when surveyed non-assessable, its A-number beside it; an area's A-number at its bottom-right corner; a shape too small for corner marks has them at its middle.
    Takes the item, its points on the sheet and the labels (number_items).
    Returns each mark as (x, y, text, whether an A-number).
    """
    min_x, min_y, max_x, max_y = bounds_of(points)
    x, y = _centre(points)
    roomy = max_x - min_x >= 4 * MARK_RADIUS + 6 and max_y - min_y >= 2 * MARK_RADIUS + 4
    key = str(item.source.get("id"))
    marks = []
    if item.kind == "flag":
        corner = (min_x + MARK_RADIUS + 2, max_y - MARK_RADIUS - 2) if roomy else (x, y)
        if labels.get(f"flag:{key}"):
            marks.append((corner[0], corner[1], labels[f"flag:{key}"], False))
        if labels.get(f"a:flag:{key}"):
            marks.append((corner[0] + 2 * MARK_RADIUS + 2, corner[1], labels[f"a:flag:{key}"], True))
    elif item.kind == "area" and labels.get(f"a:area:{key}"):
        corner = (max_x - MARK_RADIUS - 2, min_y + MARK_RADIUS + 2) if roomy else (x, y)
        marks.append((corner[0], corner[1], labels[f"a:area:{key}"], True))
    return marks


def _inside(point: tuple[float, float], polygon: list[tuple[float, float]]) -> bool:
    """
    Whether a point lies inside a polygon (even-odd rule).
    Takes the point and the polygon's points.
    Returns True when it does.
    """
    x, y = point
    inside = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def label_spots(slabs: list[list[SketchItem]], areas: list[SketchItem],
                place: Callable[[Point], tuple[float, float]]) -> list[tuple[str, tuple[float, float], Box]]:
    """
    Where the material labels go: each area's at its middle (first: an area usually sits at its flag's middle), each single flag's at its middle, and a slab's once, at its middle when that lies on one of its flags, else at its largest flag's; each with the box it must fit in (the piece's, or the slab's).
    Takes the slabs (slab_groups), the areas and how a point in feet is placed on the sheet.
    Returns (label, middle, box to fit) for each, in the order they are tried.
    """
    spots = []
    for group in [[area] for area in areas] + slabs:
        sheet = [[place(point) for point in item.points] for item in group]
        box = bounds_of(point for points in sheet for point in points)
        middle = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
        if len(group) > 1 and not any(_inside(middle, points) for points in sheet):
            largest = max(range(len(group)), key=lambda index: abs(_shoelace(sheet[index])))
            middle = _centre(sheet[largest])
        spots.append((material_label(group[0]), middle, box))
    return spots


def _shoelace(points: list[tuple[float, float]]) -> float:
    """
    A polygon's signed area.
    Takes its points.
    Returns the area (positive anticlockwise).
    """
    return sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1])) / 2


def _draw_labels(c: Canvas, pieces: list[tuple[SketchItem, list[tuple[float, float]]]], labels: dict[str, str],
                 spots: list[tuple[str, tuple[float, float], Box]], taken: list[Box]) -> None:
    """
    Print the labels and numbers over the drawing: every number (piece_marks) on top, and each material label (on white, as DOT's sheets box it) at its spot when it fits its box and clears every number and every label and dimension placed before it.
    Takes the canvas, the flags and areas with their points on the sheet, the labels (number_items), the label spots (label_spots) and the boxes already taken (added to).
    Returns nothing.
    """
    marks = [mark for item, points in pieces for mark in piece_marks(item, points, labels)]
    taken += [(x - MARK_RADIUS, y - MARK_RADIUS, x + MARK_RADIUS, y + MARK_RADIUS) for x, y, _, _ in marks]
    for text, (x, y), fit_box in spots:
        corners = [(fit_box[0], fit_box[1]), (fit_box[2], fit_box[3])]
        if not label_fits(text, corners):
            continue
        width = stringWidth(text, BOLD, LABEL_PT) + 4
        box = (x - width / 2, y - 4, x + width / 2, y + 4.5)
        if _overlaps(box, taken):
            continue
        taken.append(box)
        c.setFillColorRGB(1, 1, 1)
        c.rect(box[0], box[1], width, 8.5, stroke=0, fill=1)
        c.setFillColorRGB(0, 0, 0)
        _text(c, x, y - 2.2, text, LABEL_PT, BOLD, align="centre")
    for x, y, text, filled in marks:
        _mark(c, x, y, text, filled)


def _draw_slab(c: Canvas, group: list[SketchItem], fit: Fit, split: frozenset[str] | set[str] = frozenset(),
               strip: Optional[list[tuple[float, float]]] = None) -> None:
    """
    Draw a slab: its flags filled, then where they meet in thin light grey and its border at a flag's weight. A slab of one flag is that flag, outlined.
    Takes the canvas, the slab's flags, the sketch's Fit, and the flags drawn split (split_flags) with the strip's points on the sheet.
    Returns nothing.
    """
    for item in group:
        _draw_piece(c, item, [fit.place(point) for point in item.points], outline=len(group) == 1,
                    strip=strip if str(item.source["id"]) in split else None)
    if len(group) == 1:
        return
    runs = edge_runs(group)
    c.setStrokeColorRGB(0.6, 0.6, 0.6)
    c.setLineWidth(0.3)
    for run in runs:
        if run.inner:
            c.line(*fit.place(run.start), *fit.place(run.end))
    c.setStrokeColorRGB(0, 0, 0)
    c.setLineWidth(0.8)
    for run in runs:
        if not run.inner:
            c.line(*fit.place(run.start), *fit.place(run.end))


def dwu_label(feature: dict[str, Any]) -> Optional[str]:
    """
    Label a detectable warning unit placed from its template (pilot sweep #3 D') with its size: "DWU 2'×4'", width by
    depth in feet as entered. It bills to the contractor, so it is drawn and labelled but never in the calculations.
    Takes the feature dict (feature_type, shape, dimensions).
    Returns the label, or None for any other feature (it keeps its glyph).
    """
    dims = feature.get("dimensions") or {}
    if feature.get("feature_type") != "detectable_warning" or feature.get("shape") != "rectangle"             or "L" not in dims or "W" not in dims:
        return None
    width, depth = (f"{Decimal(str(dims[side])).normalize():f}" for side in ("L", "W"))
    return f"DWU {width}'×{depth}'"


def _draw_item(c: Canvas, item: SketchItem, fit: Fit) -> None:
    """
    Draw one sketch item on the sheet: a flag or a non-assessable area (_draw_piece), a feature (its outline when it has a size, cut out of its flag when it subtracts, then its glyph, or a template DWU's size, dwu_label) or a segment (solid and thick for a curb, dashed otherwise).
    Takes the canvas, the item and the sketch's Fit.
    Returns nothing.
    """
    points = [fit.place(point) for point in item.points]
    if item.kind in ("flag", "area", "existing"):
        _draw_piece(c, item, points)
    elif item.kind == "feature":
        feature = item.source
        if feature.get("shape"):
            c.setStrokeColorRGB(0, 0, 0)
            c.setFillColorRGB(1, 1, 1)
            c.setLineWidth(0.5)
            c.drawPath(_path(c, points), stroke=1, fill=1 if feature.get("area_impact") == "subtract" else 0)
        x, y = _centre(points)
        label = dwu_label(feature)
        if label is None:
            draw_glyph(c, feature["feature_type"], x, y)
        else:
            c.setFillColorRGB(0, 0, 0)
            _text(c, x, y - 2, label, 5, BOLD, align="centre")
    elif item.kind == "segment":
        curb = item.source["segment_type"] != "other"
        c.setStrokeColorRGB(0, 0, 0)
        c.setLineWidth(1.6 if curb else 0.6)
        if not curb:
            c.setDash(4, 2)
        c.drawPath(_path(c, points, close=False), stroke=1, fill=0)
        c.setDash([], 0)
        if item.source["segment_type"] == "curb_concrete_depressed":
            _curb_cut(c, item, points)


def _curb_cut(c: Canvas, item: SketchItem, points: list[tuple[float, float]]) -> None:
    """
    Mark a depressed curb (a curb cut): a tick across each end, and its length (from its points, in feet) beside its middle stretch.
    Takes the canvas, the segment and its points on the sheet.
    Returns nothing.
    """
    length = sum(math.dist(a, b) for a, b in zip(item.points, item.points[1:]))
    c.setLineWidth(0.6)
    for end, towards in ((points[0], points[1]), (points[-1], points[-2])):
        dx, dy = towards[0] - end[0], towards[1] - end[1]
        size = math.hypot(dx, dy) or 1.0
        nx, ny = -dy / size * 4, dx / size * 4
        c.line(end[0] - nx, end[1] - ny, end[0] + nx, end[1] + ny)
    middle = len(points) // 2
    a, b = points[middle - 1], points[middle]
    _text(c, (a[0] + b[0]) / 2, (a[1] + b[1]) / 2 - 9, width_text(Decimal(str(round(length, 2)))), STRAP_PT,
          BOLD_ITALIC, align="centre")


def _arrowhead(c: Canvas, x: float, y: float, pointing_left: bool) -> None:
    """
    Draw a dimension line's arrowhead, its tip at the given point.
    Takes the canvas, the tip and which way it points.
    Returns nothing.
    """
    back = 4.0 if pointing_left else -4.0
    c.drawPath(_path(c, [(x, y), (x + back, y + 1.5), (x + back, y - 1.5)]), stroke=0, fill=1)


def _dimension(c: Canvas, left: float, right: float, y: float, text: str, note: Optional[str] = None) -> None:
    """
    Draw a dimension: a line with an arrowhead at each end and its text centred just above it, followed by a note in
    smaller italics when one is given (the TAX MAP's source, "(MapPLUTO 26v2)").
    Takes the canvas, the line's two ends and height on the sheet, the text and the note (None for none).
    Returns nothing.
    """
    c.setStrokeColorRGB(0, 0, 0)
    c.setFillColorRGB(0, 0, 0)
    c.setLineWidth(0.5)
    c.line(left, y, right, y)
    for x in (left, right):
        c.line(x, y - 3, x, y + 3)
    _arrowhead(c, left, y, True)
    _arrowhead(c, right, y, False)
    if note is None:
        _text(c, (left + right) / 2, y + 2, text, 6.5, align="centre")
        return
    note = f" {note}"
    start = (left + right - stringWidth(text, FONT, 6.5) - stringWidth(note, ITALIC, NOTE_PT)) / 2
    _text(c, start, y + 2, text, 6.5)
    _text(c, start + stringWidth(text, FONT, 6.5), y + 2, note, NOTE_PT, ITALIC)


def frontage_curb(items: list[SketchItem], fit: Fit) -> Optional[tuple[Decimal, float, float]]:
    """
    The curb along the frontage (CC), from the page's curb segments of every kind (CC_SEGMENT_TYPES; not "other"): their lengths, in feet from their points, summed, and the stretch of the sheet they span.
    Takes the sketch's items and their Fit.
    Returns (length in feet, to the hundredth; left and right x on the sheet), or None when the page has no such segment.
    """
    curbs = [item for item in items if item.kind == "segment" and item.source["segment_type"] in CC_SEGMENT_TYPES]
    if not curbs:
        return None
    length = sum(math.dist(a, b) for item in curbs for a, b in zip(item.points, item.points[1:]))
    xs = [fit.place(point)[0] for item in curbs for point in item.points]
    return Decimal(str(round(length, 2))), min(xs), max(xs)


def strip_frontage(items: list[SketchItem], fit: Fit) -> Optional[tuple[Decimal, float, float]]:
    """
    The frontage of the sheet's page by its sidewalk strip (Slice Y2), as effective_frontage resolves it: the strip's first edge, the property line, and the stretch of the sheet it spans.
    Takes the sketch's items and their Fit.
    Returns (length in feet, to the hundredth; left and right x on the sheet), or None when the page has no strip.
    """
    strip = next((item for item in items if item.kind == "strip"), None)
    if strip is None:
        return None
    length, source = effective_frontage({"sidewalk_strip_points": strip.source["points"]}, {},
                                        float(strip.source["scale_px_per_ft"]))
    if length is None or source != "sidewalk_strip":
        return None
    xs = [fit.place(point)[0] for point in strip.points[:2]]
    return length, min(xs), max(xs)


def _strip(c: Canvas, item: SketchItem, fit: Fit) -> None:
    """
    Draw a page's sidewalk strip (Slice Y2): its outline dashed in red, closed, its first edge, the property line, heavier (Phase 2c), and "Sidewalk strip" in small red italics at the middle of its first edge, the property line.
    Takes the canvas, the strip's item and the sketch's Fit.
    Returns nothing.
    """
    points = [fit.place(point) for point in item.points]
    c.saveState()
    c.setStrokeColorRGB(*STRIP_RGB)
    c.setFillColorRGB(*STRIP_RGB)
    c.setDash(*STRIP_DASH)
    c.setLineWidth(STRIP_WIDTH)
    c.drawPath(_path(c, points[1:] + points[:1], close=False), stroke=1, fill=0)
    c.setLineWidth(PROPERTY_LINE_WIDTH)
    c.line(*points[0], *points[1])
    c.setDash()
    (x1, y1), (x2, y2) = points[0], points[1]
    _text(c, (x1 + x2) / 2, (y1 + y2) / 2 + 2, STRIP_LABEL_TEXT, 6, ITALIC, align="centre")
    c.restoreState()


def _perimeter(c: Canvas, header: dict[str, Any], items: list[SketchItem], fit: Fit, sketch_width: float) -> list[Box]:
    """
    Draw what lies round the drawing, as DOT's sheets have it: the property line along the top (PL at the drawing's ends; above it, the page's sidewalk strip's FRONTAGE across its first edge, Slice Y2), the curb along the bottom (CC: its curb segments' length, every kind, under the stretch they span; else the title block's cc_curb_to_curb_ft at scale, as a manual figure), the frontage street under it and the cross streets up the sides.
    Takes the canvas, the header row (tb_ streets and widths), the items, their Fit and the sketch's width.
    Returns the boxes its dimensions and PLs take, for the straps to keep clear of.
    """
    c.setFillColorRGB(0, 0, 0)
    c.setStrokeColorRGB(0, 0, 0)
    min_x, min_y, max_x, max_y = bounds_of(fit.place(point) for item in items if item.kind in ("flag", "area")
                                           for point in item.points)
    middle = (min_x + max_x) / 2
    curb = header.get("tb_cc_curb_to_curb_ft")
    # The overall dimensions stand a strap's lane off the drawing, so a slab's strap can sit between them. The tax map's
    # width is in the corner block (_tax_map_corner), not between the PLs (pilot sweep #2)
    line_y = max_y + STRAP_LANE + 6
    taken: list[Box] = [(min_x - 8, line_y - 4, max_x + 8, line_y + 16)]
    ends = (min_x, max_x)
    c.setLineWidth(0.4)
    for x in ends:
        c.line(x, max_y + 2, x, line_y + 6)
        _text(c, x, line_y + 9, "PL", 6.5, BOLD, align="centre")
    frontage = strip_frontage(items, fit)
    if frontage is not None:
        length, left, right = frontage
        _dimension(c, left, right, line_y + FRONTAGE_RISE, f"FRONTAGE {width_text(length)}", "(Sidewalk strip)")
        taken.append((left - 4, line_y + FRONTAGE_RISE - 4, right + 4, line_y + FRONTAGE_RISE + 9))
    concrete = frontage_curb(items, fit)
    curb_y = min_y - STRAP_LANE - 4
    if concrete is not None:
        length, left, right = concrete
        _dimension(c, left, right, curb_y, f"CC= {width_text(length)}")
        taken.append((left - 4, curb_y - 4, right + 4, curb_y + 9))
    elif curb:
        half = float(curb) * fit.points_per_foot / 2
        _dimension(c, middle - half, middle + half, curb_y, f"CC= {width_text(curb)}")
        taken.append((middle - half - 4, curb_y - 4, middle + half + 4, curb_y + 9))
    band_x, band_y, _, band_h = BAND
    if header.get("tb_frontage_street"):
        _text(c, middle, band_y + 6, header["tb_frontage_street"], 8.5, BOLD_ITALIC,
              sketch_width - 60, "centre")
    for street, side, angle in ((header.get("tb_cross_street_left"), band_x + 13, 90),
                                (header.get("tb_cross_street_right"), band_x + sketch_width - 13, 270)):
        if street:
            c.saveState()
            c.translate(side, band_y + band_h / 2)
            c.rotate(angle)
            _text(c, 0, -3, street, 8.5, BOLD_ITALIC, band_h - 70, "centre")
            c.restoreState()
    return taken


def _strap(c: Canvas, start: float, end: float, at: float, text: str, vertical: bool, text_after: bool) -> None:
    """
    Draw a strap dimension: a thin line with an arrowhead at each end and its length in bold italic beside it.
    Takes the canvas, where the line starts and ends along its run, where it sits across it, the text, whether it runs up the sheet, and whether its text goes after the line (above, or right) or before it (below, or left).
    Returns nothing.
    """
    c.saveState()
    if vertical:
        c.translate(at, 0)
        c.rotate(90)
        at, text_after = 0.0, not text_after
    c.setStrokeColorRGB(0, 0, 0)
    c.setFillColorRGB(0, 0, 0)
    c.setLineWidth(0.4)
    c.line(start, at, end, at)
    for x in (start, end):
        c.line(x, at - 2.5, x, at + 2.5)
    _arrowhead(c, start, at, True)
    _arrowhead(c, end, at, False)
    _text(c, (start + end) / 2, at + 2 if text_after else at - STRAP_PT - 1, text, STRAP_PT, BOLD_ITALIC,
          align="centre")
    c.restoreState()


def _straps(c: Canvas, slabs: list[list[SketchItem]], fit: Fit, taken: list[Box], room: Box) -> None:
    """
    Dimension each slab, as DOT's sheets do: its full width along a horizontal strap (above it, else below) and its full height along a vertical one (left of it, else right), each where it clears every piece, label, dimension and strap already placed and stays in the sketch's room; a strap that fits nowhere is left out.
    Takes the canvas, the slabs (slab_groups), the sketch's Fit, the boxes already taken (added to) and the room the straps must stay in.
    Returns nothing.
    """
    inside = lambda box: room[0] <= box[0] and box[2] <= room[2] and room[1] <= box[1] and box[3] <= room[3]  # noqa: E731
    for group in slabs:
        feet_box = group_bounds(group)
        x0, y1 = fit.place((feet_box[0], feet_box[1]))
        x1, y0 = fit.place((feet_box[2], feet_box[3]))
        width = width_text(Decimal(str(round(feet_box[2] - feet_box[0], 2))))
        height = width_text(Decimal(str(round(feet_box[3] - feet_box[1], 2))))
        tall = STRAP_LANE
        horizontal = ((y1 + STRAP_GAP, (x0, y1 + 2, x1, y1 + tall), True),
                      (y0 - STRAP_GAP, (x0, y0 - tall, x1, y0 - 2), False))
        for at, box, after in horizontal:
            if inside(box) and not _overlaps(box, taken):
                _strap(c, x0, x1, at, width, False, after)
                taken.append(box)
                break
        vertical = ((x0 - STRAP_GAP, (x0 - tall, y0, x0 - 2, y1), False),
                    (x1 + STRAP_GAP, (x1 + 2, y0, x1 + tall, y1), True))
        for at, box, after in vertical:
            if inside(box) and not _overlaps(box, taken):
                _strap(c, y0, y1, at, height, True, after)
                taken.append(box)
                break


def caption_placement(start: Point, end: Point, caption: str, centre: Point, room: Box,
                      size: float = MATCH_CAPTION_PT) -> tuple[float, float, float, float, Box]:
    """
    Where a match line's caption goes (pilot sweep #6): along the line, at its middle, on the side away from the
    drawing. A line taller than it is wide (as on the sheet) carries it turned 90 degrees, reading bottom to top, as
    drawings letter a vertical line; any other reads left to right along its slope. The caption slides along the line to
    stay inside the room, and is shrunk (down to 4 pt) when the room is shorter than it along the line.
    Takes the line's two ends on the sheet, the caption, the drawing's centre (the pane's middle), the room it must stay
    in (x0, y0, x1, y1) and its size.
    Returns (baseline x, baseline y, angle in degrees, size, the box it takes on the sheet).
    """
    dx, dy = end[0] - start[0], end[1] - start[1]
    vertical = abs(dy) > abs(dx)
    # Point the line up (a vertical one) or right (any other), so the caption reads bottom to top, or left to right
    if (vertical and dy < 0) or (not vertical and dx < 0):
        dx, dy = -dx, -dy
    angle = math.degrees(math.atan2(dy, dx))
    run = math.hypot(dx, dy) or 1.0
    along, up = (dx / run, dy / run), (-dy / run, dx / run)
    # The room's length along the line, and the caption shrunk to fit it
    span = (room[3] - room[1]) if vertical else (room[2] - room[0])
    span = span / max(abs(along[1] if vertical else along[0]), 1e-9) - 4
    while size > 4 and stringWidth(caption, BOLD, size) > span:
        size -= 0.25
    half = stringWidth(caption, BOLD, size) / 2
    middle = ((start[0] + end[0]) / 2, (start[1] + end[1]) / 2)
    # Below the line (in the caption's own frame) when its "up" points at the drawing, else above
    towards = up[0] * (centre[0] - middle[0]) + up[1] * (centre[1] - middle[1])
    offset = -(size + 5) if towards > 0 else size * 7 / 6
    corners = [(middle[0] + along[0] * a + up[0] * b, middle[1] + along[1] * a + up[1] * b)
               for a in (-half, half) for b in (offset - 2, offset + size)]
    # Slide along the line until every corner is in the room (as far as it can go both ways when it can't)
    low, high = -math.inf, math.inf
    for axis in (0, 1):
        if abs(along[axis]) < 1e-9:
            continue
        least, most = min(p[axis] for p in corners), max(p[axis] for p in corners)
        bounds = sorted(((room[axis] - least) / along[axis], (room[axis + 2] - most) / along[axis]))
        low, high = max(low, bounds[0]), min(high, bounds[1])
    shift = min(max(0.0, low), high) if low <= high else (low + high) / 2
    x = middle[0] + along[0] * shift + up[0] * offset
    y = middle[1] + along[1] * shift + up[1] * offset
    moved = [(px + along[0] * shift, py + along[1] * shift) for px, py in corners]
    return x, y, angle, size, bounds_of(moved)


def _match_line(c: Canvas, item: SketchItem, fit: Fit, room: Box) -> list[Box]:
    """
    Draw a match line at its endpoints as its page places them: a heavy dashed line, a circle with its letter at each end, and its caption along it, on the side away from the drawing (caption_placement: a vertical line's reading bottom to top, kept inside the room).
    Takes the canvas, the line (its source carries label and caption), the sheet's Fit and the room its caption stays in.
    Returns the boxes the line and its caption take, for the labels and straps to keep clear of.
    """
    (x1, y1), (x2, y2) = (fit.place(point) for point in item.points)
    label, caption = item.source["label"], item.source.get("caption") or f'MATCH LINE "{item.source["label"]}"'
    c.saveState()
    c.setStrokeColorRGB(0, 0, 0)
    c.setFillColorRGB(0, 0, 0)
    c.setLineWidth(MATCH_LINE_WIDTH)
    c.setDash(*MATCH_LINE_DASH)
    c.line(x1, y1, x2, y2)
    c.setDash()
    c.setLineWidth(0.6)
    for x, y in ((x1, y1), (x2, y2)):
        c.setFillColorRGB(1, 1, 1)
        c.circle(x, y, MATCH_LINE_RADIUS, stroke=1, fill=1)
        c.setFillColorRGB(0, 0, 0)
        _text(c, x, y - 2.2, label, 6.5, BOLD, align="centre")
    pane_x, pane_y, pane_w, pane_h = fit.pane
    x, y, angle, size, taken = caption_placement((x1, y1), (x2, y2), caption, (pane_x + pane_w / 2, pane_y + pane_h / 2),
                                                 room)
    c.translate(x, y)
    c.rotate(angle)
    _text(c, 0, 0, caption, size, BOLD, align="centre")
    c.restoreState()
    ends = MATCH_LINE_RADIUS + 1
    return [(min(x1, x2) - ends, min(y1, y2) - ends, max(x1, x2) + ends, max(y1, y2) + ends), taken]


def _tax_map_corner(c: Canvas, header: dict[str, Any], sketch_width: float) -> list[Box]:
    """
    Draw the corner block at the top right of the sketch (pilot sweep #2): "Tax Map: 16.67' × 100.17'" and its source
    in smaller italics (tax_map_block), right-aligned; the OE picks which of the two the sidewalk on the sheet runs along.
    Takes the canvas, the header row and the sketch's width.
    Returns the box it takes (none for a ped ramp), for the labels and straps to keep clear of.
    """
    block = tax_map_block(header)
    if block is None:
        return []
    text, note = block
    x, y, _, h = BAND
    right, baseline = x + sketch_width - CORNER_INSET, y + h - CORNER_RISE
    note = f" {note}" if note else ""
    left = right - stringWidth(text, FONT, CORNER_PT) - stringWidth(note, ITALIC, NOTE_PT)
    c.setFillColorRGB(0, 0, 0)
    _text(c, left, baseline, text, CORNER_PT)
    if note:
        _text(c, left + stringWidth(text, FONT, CORNER_PT), baseline, note, NOTE_PT, ITALIC)
    return [(left - 2, baseline - 3, right + 2, baseline + CORNER_PT + 1)]


def _existing_labels(c: Canvas, items: list[SketchItem], fit: Fit, taken: list[Box]) -> list[Box]:
    """
    Label each existing flag "Existing" at its middle (pilot sweep #3), where the word fits inside it and clears what is already placed.
    Takes the canvas, the existing flags' items, the sketch's Fit and the boxes already taken.
    Returns the boxes the labels took.
    """
    placed: list[Box] = []
    text = MATERIAL_LABELS["existing"]
    for item in items:
        points = [fit.place(point) for point in item.points]
        min_x, min_y, max_x, max_y = bounds_of(points)
        width = stringWidth(text, FONT, LABEL_PT)
        x, y = _centre(points)
        box = (x - width / 2, y - LABEL_PT / 2, x + width / 2, y + LABEL_PT / 2)
        if width > max_x - min_x or LABEL_PT > max_y - min_y or _overlaps(box, taken + placed):
            continue
        _text(c, x, y - LABEL_PT * 0.35, text, LABEL_PT, align="centre")
        placed.append(box)
    return placed


def _sketch(c: Canvas, header: dict[str, Any], items: list[SketchItem], fit: Fit, north: Optional[float],
            labels: dict[str, str], sketch_width: float) -> None:
    """
    Draw the sketch, in the band's left part: segments, existing flags (pilot sweep #3: context, labelled Existing where it fits), then the flags as slabs (construction_slabs), their areas, features on top, match lines and the sidewalk strip; its perimeter (_perimeter); then the labels and numbers, and the straps where they find room; the north arrow when the bearing is known.
    Takes the canvas, the header row, the items, their Fit, the north arrow's direction (None: no arrow), the labels (number_items) and the sketch's width.
    Returns nothing.
    """
    x, y, _, h = BAND
    slabs = slab_groups(items)
    c.saveState()
    c.clipPath(_path(c, [(x, y), (x + sketch_width, y), (x + sketch_width, y + h), (x, y + h)]), stroke=0, fill=0)
    for item in items:
        if item.kind == "segment":
            _draw_item(c, item, fit)
    existing = [item for item in items if item.kind == "existing"]
    for item in existing:
        _draw_item(c, item, fit)
    strip = next(([fit.place(point) for point in item.points] for item in items if item.kind == "strip"), None)
    split = split_flags(items)
    for group in slabs:
        _draw_slab(c, group, fit, split, strip)
    for kind in ("area", "feature"):
        for item in items:
            if item.kind == kind:
                _draw_item(c, item, fit)
    # A match line and its caption keep the labels and straps away
    lines: list[Box] = []
    for item in items:
        if item.kind == "match_line":
            lines += _match_line(c, item, fit, (x + 3, y + 3, x + sketch_width - 3, y + h - 3))
        elif item.kind == "strip":
            _strip(c, item, fit)
    taken = _perimeter(c, header, items, fit, sketch_width) + lines
    pieces = [(item, [fit.place(point) for point in item.points]) for item in items if item.kind in ("flag", "area")]
    spots = label_spots(slabs, [item for item in items if item.kind == "area"], fit.place)
    _draw_labels(c, pieces, labels, spots, taken)
    taken += [bounds_of(points) for _, points in pieces]
    taken += _tax_map_corner(c, header, sketch_width)
    taken += _existing_labels(c, existing, fit, taken)
    _straps(c, slabs, fit, taken, (x + 22, y + 16, x + sketch_width - 22, y + h - 4))
    c.restoreState()
    if north is not None:
        # Under the corner block
        draw_north(c, x + sketch_width - 40, y + h - 22 - CORNER_RISE, north)


# The calculations tables' columns, as shares of the panel's width: Area, Length, x, Width, Sub-Total
_CALC_COLUMNS = (0.12, 0.33, 0.05, 0.20, 0.30)


def _calc_cells(x: float, w: float) -> list[tuple[float, float]]:
    """
    The calculations tables' cells across the panel.
    Takes the panel's left edge and width.
    Returns each column's (left, width).
    """
    cells, left = [], x
    for share in _CALC_COLUMNS:
        cells.append((left, w * share))
        left += w * share
    return cells


def _chip(c: Canvas, classification: str, x: float, y: float, side: float) -> None:
    """
    Draw a classification's chip (Phase 2c): a small square in the sketch workspace's colour for it.
    Takes the canvas, the classification (a key of CHIPS), the square's bottom-left corner and its side.
    Returns nothing.
    """
    fill, edge, _ = CHIPS[classification]
    c.saveState()
    c.setFillColorRGB(*fill)
    c.setStrokeColorRGB(*edge)
    c.setLineWidth(0.4)
    c.rect(x, y, side, side, stroke=1, fill=1)
    c.restoreState()


def _chip_legend(c: Canvas, layout: Layout, x: float, y: float, w: float) -> None:
    """
    Name the chips the panel shows (Phase 2c), on its title's line: the 4"'s at the left end, the 7"'s at the right.
    Takes the canvas, the Layout (its columns' groups), the panel's left edge, the title's baseline and the panel's width.
    Returns nothing.
    """
    groups = [group for column in layout.columns for group in column]
    shown = {row.classification for group in groups for row in (*group.rows, *group.bundles)}
    for classification, (_, _, words) in CHIPS.items():
        if classification in shown:
            left = x if classification == "constructed_4" else x + w - stringWidth(words, FONT, 6) - 7
            _chip(c, classification, left, y, 5)
            _text(c, left + 7, y + 0.3, words, 6)


def _calc_line(c: Canvas, line: tuple[Any, ...], x: float, y: float, w: float, h: float) -> None:
    """
    Draw one line of the calculations panel, ruled as a table: a grey title bar, the column heads, a piece (label, Length x Width, Sub-Total), a line of a bundle's derivation (Slice Y3b-2: its text across the line, bold for its heading), a total, an adjustment, or the assessable subtraction.
    Takes the canvas, the line (calc_lines), the line's box (x, bottom y, width, height).
    Returns nothing.
    """
    size = min(6.5, h * 0.68)
    base = y + (h - size * 0.72) / 2
    cells = _calc_cells(x, w)
    kind = line[0]
    c.setStrokeColorRGB(0, 0, 0)
    c.setLineWidth(0.3)
    if kind == "title":
        c.setFillColorRGB(0.82, 0.82, 0.82)
        c.rect(x, y, w, h, stroke=1, fill=1)
        c.setFillColorRGB(0, 0, 0)
        _text(c, x + w / 2, base, line[1], size, BOLD, w - 4, "centre")
        return
    c.rect(x, y, w, h, stroke=1, fill=0)

    def cell(index: int, text: str, font: str = FONT, align: str = "centre", span: int = 1, inset: float = 0) -> None:
        left = cells[index][0] + inset
        width = sum(cells[i][1] for i in range(index, index + span)) - inset
        anchor = {"centre": left + width / 2, "right": left + width - 2, "left": left + 2}[align]
        _text(c, anchor, base, text, size, font, width - 3, align)

    def rules(*indices: int) -> None:
        for index in indices:
            c.line(cells[index][0], y, cells[index][0], y + h)

    if kind == "heads":
        rules(1, 2, 3, 4)
        for index, text in ((0, "Area"), (1, "Length"), (3, "Width"), (4, "Sub-Total")):
            cell(index, text, BOLD)
    elif kind == "row":
        row: CalcRow = line[1]
        inset = 0.0
        if row.classification:
            # Its classification's chip (Phase 2c): half the row high, before its label
            side = h / 2
            _chip(c, row.classification, x + 1.5, y + (h - side) / 2, side)
            inset = side + 1.5
        if row.terms:
            rules(1, 4)
            cell(0, row.label, inset=inset)
            cell(1, row.terms, span=3)
        else:
            rules(1, 2, 3, 4)
            cell(0, row.label, inset=inset)
            cell(1, row.length)
            if row.length and row.width:
                cell(2, "x")
            cell(3, row.width)
        cell(4, calc_amount(row.sub_total), align="right")
    elif kind == "note":
        cell(0, line[1], BOLD if line[2] else FONT, "left", span=5)
    elif kind == "total":
        rules(4)
        cell(0, "Total", BOLD, span=4)
        cell(4, calc_amount(line[1]), BOLD, "right")
    elif kind == "adjustment":
        rules(4)
        cell(0, "Adjustment to box 2", ITALIC, span=4)
        cell(4, ("+" if line[1] > 0 else "-") + calc_amount(abs(line[1])), ITALIC, "right")
    elif kind == "subtraction":
        rules(1, 2, 3, 4)
        cell(1, calc_amount(line[1]), align="right")
        cell(2, "-")
        cell(3, calc_amount(line[2]), align="right")
        cell(4, calc_amount(line[3]), BOLD, "right")


def _calculations(c: Canvas, layout: Layout, extra_lines: Optional[list[tuple[Any, ...]]] = None) -> None:
    """
    Draw the calculations panel: its title, its chips' legend beside it (Phase 2c), then its columns of tables (the 4" and the 7" side by side when both have flags, or one column's tables running on into a second, panel_columns), each line by line, every line as tall as the longest column allows (at most 10 points, at least MIN_CALC_LINE, which _render checks); the last column ends with the extra lines (the whole property's totals on the last of several sheets).
    Takes the canvas, the Layout (calc_pane, columns) and the extra lines (none when None).
    Returns nothing.
    """
    x, y, w, h = layout.calc_pane
    _text(c, x + w / 2, y + h - 11, "Calculations", 9, BOLD_ITALIC, align="centre")
    columns = panel_columns(layout, extra_lines or [])
    longest = max((len(lines) for lines in columns), default=0)
    if not longest:
        return
    line_h = min(10.0, (h - CALC_TITLE_HEIGHT) / longest)
    _chip_legend(c, layout, x, y + h - 11, w)
    top = y + h - CALC_TITLE_HEIGHT
    gap = 4.0
    width = (w - gap * (len(columns) - 1)) / len(columns)
    for number, lines in enumerate(columns):
        left = x + number * (width + gap)
        for index, line in enumerate(lines):
            _calc_line(c, line, left, top - (index + 1) * line_h, width, line_h)


_KEY = (("utility_cover", "Utility Cover"), ("hydrant", "Hydrant"), ("sign_or_meter", "Sign or Meter"),
        ("mail_box", "Mail Box"), ("telephone", "Telephone"), ("cellar_door", "Cellar Doors"), ("pole", "Pole"),
        ("manhole", "Grating/Vault"), ("grate", "Grate"), ("tree_pit", "Tree Pit"),
        ("non_assessable_flag", "Non-Assessable Flag"), ("north", "North"))


# Added to a sheet's KEY only when its sketch has one (pilot sweep #3), so other sheets print as before
_KEY_EXTRAS = (("corner_quadrant", "Corner Quadrant (Non-Assessable)"), ("existing", "Existing"))


def key_entries(items: list[SketchItem]) -> tuple[tuple[str, str], ...]:
    """
    The KEY a sheet prints: the standard glyphs, then a corner quadrant's and an existing flag's when its sketch has one.
    Takes the sheet's items.
    Returns the (glyph, label) pairs.
    """
    shown = {material(item) for item in items if item.kind in ("flag", "existing")}
    return _KEY + tuple(entry for entry in _KEY_EXTRAS if entry[0] in shown)


def _key(c: Canvas, entries: tuple[tuple[str, str], ...] = _KEY) -> None:
    """
    Draw the KEY strip: each glyph and what it stands for.
    Takes the canvas and the entries (key_entries).
    Returns nothing.
    """
    x, y, w, h = LEFT, 66.0, RIGHT - LEFT, 26.0
    _box(c, x, y, w, h)
    _text(c, x + 6, y + h / 2 - 2.5, "KEY", 7, BOLD)
    step = (w - 36) / len(entries)
    for index, (kind, label) in enumerate(entries):
        glyph_x = x + 34 + index * step
        draw_glyph(c, kind, glyph_x + 4, y + h / 2, 7 if kind != "north" else 10)
        _text(c, glyph_x + 12, y + h / 2 - 2.2, label, 5.5, width=step - 14)


def _certification(c: Canvas, header: dict[str, Any], signature: Optional[ImageReader]) -> None:
    """
    Draw the certification strip as DOT's sheet lays it out (pilot sweep #2): two rows, the attestation on the left
    (DIFFERENCES FROM PRELIMINARY INSPECTION over the certification); the Inspected By block (the IDR's inspector over
    its IR line, ir_line, and their signature right of them, signature_box); and the Print Sign Date cell.
    Takes the canvas, the header row and the signature image (None: the box left blank).
    Returns nothing.
    """
    x, y, w, h = LEFT, CERT_Y, RIGHT - LEFT, CERT_H
    _box(c, x, y, w, h)
    block_x, cell_x = x + INSPECTED_X, x + w - PRINT_CELL_WIDTH
    box = signature_box(block_x, y)
    c.setLineWidth(0.6)
    c.line(block_x, y, block_x, y + h)
    c.line(cell_x, y, cell_x, y + h)
    # The rows' rule, but under the signature
    c.line(x, y + h / 2, box[0], y + h / 2)
    _text(c, x + 5, y + h / 2 + 3.5, "DIFFERENCES FROM PRELIMINARY INSPECTION", 11, BOLD, width=INSPECTED_X - 10)
    _text(c, x + 5, y + 6, CERTIFICATION, 8, BOLD, width=INSPECTED_X - 10)
    _text(c, block_x + 5, y + h / 2 + 2.5, "Inspected By:", 12, BOLD, width=INSPECTED_TEXT_X - 8)
    text_x = block_x + INSPECTED_TEXT_X
    inspector = _name(header.get("reporter_first_name"), header.get("reporter_last_name"))
    _text(c, text_x, y + h / 2 + 1.5, inspector, 8.25, width=box[0] - text_x - 3)
    _text(c, text_x, y + 4.5, ir_line(header), 8.25, width=cell_x - text_x - 3)
    if signature is not None:
        c.drawImage(signature, *box, preserveAspectRatio=True, anchor="c", mask="auto")
    for line, words in enumerate(("Print", "Sign", "Date")):
        _text(c, cell_x + PRINT_CELL_WIDTH / 2, y + h - 11 - line * 10, words, 8, BOLD, PRINT_CELL_WIDTH - 2, "centre")


def ir_line(header: dict[str, Any]) -> str:
    """
    The Inspected By block's second line, as DOT's sheet prints it: the IR number, an en dash and the day the work was
    constructed (the title block's Date Constructed, else the IDR's work date), m/d/yyyy: "IR # 34C – 12/04/2014".
    Takes the header row (idr_number, tb_date_constructed, report_date).
    Returns the line; without a number or a day, only what there is ("IR #" alone for neither).
    """
    day = header.get("tb_date_constructed") or header.get("report_date")
    parts = [f"IR # {header.get('idr_number') or ''}".rstrip()]
    if day is not None:
        parts.append(f"{day.month:02d}/{day.day:02d}/{day.year}")
    return " – ".join(parts)


def signature_box(block_x: float, y: float) -> tuple[float, float, float, float]:
    """
    Where the signature is fitted, as DOT's sheet has its box: in the Inspected By block, right of the inspector's name
    and IR line and across both rows (SIGNATURE_BOX, 99 x 23 pt). The image keeps its proportions and is centred in it.
    Takes the block's left edge and the strip's bottom.
    Returns (x, bottom y, width, height).
    """
    dx, dy, width, height = SIGNATURE_BOX
    return block_x + dx, y + dy, width, height


def draw_report(header: dict[str, Any], measure: Measure, sheets: list[Sheet], signature: Optional[ImageReader],
                north: Optional[float], labels: dict[str, str]) -> bytes:
    """
    Draw a Construction Report, a letter-landscape page per sheet: every sheet the whole form, box 2 filled on the first only.
    Takes the header row (get_report_header), the whole property's Measure, the sheets (each its items, Fit, calculations and Layout), the signature image (or None), the north arrow's direction (or None) and the pieces' labels (number_items).
    Returns the PDF's bytes.
    """
    buffer = io.BytesIO()
    c = Canvas(buffer, pagesize=(PAGE_WIDTH, PAGE_HEIGHT), pageCompression=1)
    c.setTitle(f"Construction Report — {_address(header)}")
    c.setAuthor("ICID")
    for number, sheet in enumerate(sheets, start=1):
        _chrome(c, header, number, len(sheets))
        _property_box(c, header)
        _measure_box(c, measure if number == 1 else None)
        _status_boxes(c, header)
        c.setStrokeColorRGB(0, 0, 0)
        c.setLineWidth(0.8)
        c.rect(*BAND)
        _sketch(c, header, sheet.items, sheet.fit, north, labels, sheet.layout.sketch_width)
        _calculations(c, sheet.layout, sheet.extra_lines)
        _key(c, key_entries(sheet.items))
        _certification(c, header, signature)
        c.showPage()
    c.save()
    return buffer.getvalue()
