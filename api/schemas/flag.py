import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from api.services.corner_quadrant import corner_quadrant
from api.services.flag_area import polygon_area

# The shapes a flag and a non-assessable area share
FlagShape = Literal["rectangle", "trapezoid", "triangle", "polygon", "arc"]
# A flag's own: those and the corner quadrant (Slice Y5), which only a flag takes
FlagOwnShape = Literal["rectangle", "trapezoid", "triangle", "polygon", "arc", "corner_quadrant"]
FlagMark = Literal["number_only", "cross", "cross_with_number", "tick", "none"]
FlagNonAssessableReason = Literal[
    "tree_damage", "city_tree", "transition", "no_driveway", "hydrant", "fronting_city", "utility", "settlement", "other",
    "tree", "driveway", "grass", "dirt", "existing_sidewalk", "asphalt", "tree_pit", "landmark", "vault", "subway",
    "scaffolding", "other_perm_obstruction", "other_temp_obstruction",
    # Slice Y1.5: wholly outside its page's sidewalk strip (the strip's auto-flip sets it; a user may too)
    "outside_property_line",
    # Pilot sweep #3: a corner quadrant's, which it always carries (FlagCreate._force_classification)
    "corner_quadrant",
]
FlagThickness = Literal["4in", "7in", "7in_as_4in"]
# What a flag is (Simplified Smart PIR): concrete the contractor builds, 4" or 7", sidewalk that stays, or a tree
FlagClassification = Literal["constructed_4", "constructed_7", "existing", "tree"]
CONSTRUCTED = ("constructed_4", "constructed_7")
# The thicknesses of a constructed_7: built 7", whatever it is assessed as
SEVEN_INCH = ("7in", "7in_as_4in")
# The DOT defect codes, in the order a flag stores them
DEFECT_CODES = ("1", "2", "3", "4", "5", "6A", "6B", "6C")
DefectCode = Literal["1", "2", "3", "4", "5", "6A", "6B", "6C"]


# Pilot sweep #3: a corner quadrant is never assessed; it is stored 4in (never shown) and takes 4.13 AAS by default
CORNER_QUADRANT_REASON = "corner_quadrant"
CORNER_QUADRANT_THICKNESS = "4in"
# An existing flag (sidewalk that stays) is stored non-assessable for this reason, with no pay item
EXISTING_REASON = "existing_sidewalk"
EXISTING_NOT_CORNER_QUADRANT = "a corner_quadrant flag can't be existing"
# A tree is stored the same way, for this reason
TREE_REASON = "tree"
TREE_NOT_CORNER_QUADRANT = "a corner_quadrant flag can't be a tree"
SEVEN_INCH_NOT_CORNER_QUADRANT = "a corner_quadrant flag is always constructed_4"
TREE_OR_EXISTING = "a flag is existing or a tree, not both"


def apply_classification(data: dict[str, Any]) -> None:
    """
    Write the classification a person picked through to the fields that carry it: is_existing, is_tree and the thickness (a 7" assessed as 4" stays one). A new flag's survey fields it leaves out take their usual values (assessable, numbered, or no mark when added in the field).
    Takes the raw flag, changed in place; one without a classification, or with an unknown one (refused by its type), is left alone.
    Returns nothing; raises ValueError for a corner quadrant classified as anything but constructed_4.
    """
    picked = data.get("classification")
    if picked not in (*CONSTRUCTED, "existing", "tree"):
        return
    if data.get("shape") == "corner_quadrant" and picked != "constructed_4":
        raise ValueError({"existing": EXISTING_NOT_CORNER_QUADRANT, "tree": TREE_NOT_CORNER_QUADRANT}.get(
            picked, SEVEN_INCH_NOT_CORNER_QUADRANT))
    data["is_existing"], data["is_tree"] = picked == "existing", picked == "tree"
    if picked == "constructed_4":
        data["surveyed_thickness"] = "4in"
    elif picked == "constructed_7" and data.get("surveyed_thickness") not in SEVEN_INCH:
        data["surveyed_thickness"] = "7in"
    data.setdefault("surveyed_thickness", "4in")
    data.setdefault("surveyed_is_assessable", True)
    data.setdefault("surveyed_mark", "none" if data.get("added_in_field") is True else "number_only")


def ordered_defect_codes(codes: list[str]) -> list[str]:
    """
    Put a flag's defect codes in the DOT's order, each once.
    Takes the codes as sent (already checked against DefectCode).
    Returns them deduplicated, in DEFECT_CODES order.
    """
    return [code for code in DEFECT_CODES if code in codes]

# A length in feet: a finite number above zero
Length = Field(gt=0, allow_inf_nan=False)


class _Dimensions(BaseModel):
    """What every shape's dimensions share: no keys beyond its own."""

    model_config = ConfigDict(extra="forbid")


class RectangleDimensions(_Dimensions):
    """A rectangle: length and width."""

    L: float = Length
    W: float = Length


class TrapezoidDimensions(_Dimensions):
    """A trapezoid: the two parallel sides and the width between them."""

    a: float = Length
    b: float = Length
    w: float = Length


class TriangleDimensions(_Dimensions):
    """A right triangle: its two legs."""

    a: float = Length
    b: float = Length


class Vertex(BaseModel):
    """One corner of a polygon, in feet on the sketch."""

    model_config = ConfigDict(extra="forbid")

    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)


class PolygonDimensions(_Dimensions):
    """A polygon: three or more vertices, in order, enclosing some area."""

    vertices: list[Vertex] = Field(min_length=3)

    @model_validator(mode="after")
    def _encloses_an_area(self) -> "PolygonDimensions":
        """
        Refuse a degenerate polygon (collinear points, or all on one spot).
        Takes the parsed polygon.
        Returns it; raises ValueError when it encloses no area.
        """
        if polygon_area([vertex.model_dump() for vertex in self.vertices]) == 0:
            raise ValueError("a polygon's vertices must enclose an area")
        return self


class ArcDimensions(_Dimensions):
    """A circular segment: the radius and the angle it spans, in radians, above 0 and at most 2 pi."""

    r: float = Length
    theta: float = Field(gt=0, le=2 * math.pi, allow_inf_nan=False)


class CircleDimensions(_Dimensions):
    """A circle: its radius. Only a feature takes it."""

    r: float = Length


def _two_places(value: float) -> float:
    """
    Check a length is typed to at most two decimal places (the OE sheet's).
    Takes the length.
    Returns it; raises ValueError for more places.
    """
    if Decimal(str(value)) != Decimal(str(value)).quantize(Decimal("0.01")):
        raise ValueError("at most two decimal places")
    return value


class CornerQuadrantDimensions(_Dimensions):
    """
    A corner quadrant (Slice Y5): the arc's height H and chord C, the triangle's legs R1 and R2 (above 0) and the
    correction rectangle's A and B (0 or more), feet to two places. H/C must come to 0.01-0.50 and the area above 0.
    """

    H: float = Length
    C: float = Length
    R1: float = Length
    R2: float = Length
    A: float = Field(ge=0, allow_inf_nan=False)
    B: float = Field(ge=0, allow_inf_nan=False)

    @field_validator("H", "C", "R1", "R2", "A", "B")
    @classmethod
    def _places(cls, value: float) -> float:
        """
        Hold each length to two decimal places.
        Takes the length.
        Returns it; raises ValueError for more places.
        """
        return _two_places(value)

    @model_validator(mode="after")
    def _area(self) -> "CornerQuadrantDimensions":
        """
        Check H/C falls within the coefficient table and the area comes to more than 0.
        Takes the parsed dimensions.
        Returns them; raises ValueError otherwise.
        """
        corner_quadrant(self.model_dump())
        return self


# The dimensions each shape takes (a flag's and a non-assessable area's)
DIMENSIONS_BY_SHAPE: dict[str, type[_Dimensions]] = {
    "rectangle": RectangleDimensions,
    "trapezoid": TrapezoidDimensions,
    "triangle": TriangleDimensions,
    "polygon": PolygonDimensions,
    "arc": ArcDimensions,
}
# A flag's: those and the corner quadrant
FLAG_DIMENSIONS_BY_SHAPE: dict[str, type[_Dimensions]] = {**DIMENSIONS_BY_SHAPE,
                                                           "corner_quadrant": CornerQuadrantDimensions}
# A feature's shapes: a flag's, and a circle
FEATURE_DIMENSIONS_BY_SHAPE: dict[str, type[_Dimensions]] = {**DIMENSIONS_BY_SHAPE, "circle": CircleDimensions}


def checked_dimensions(shape: str, dimensions: dict[str, Any], by_shape: dict[str, type[_Dimensions]]) -> dict[str, Any]:
    """
    Check a shape's dimensions against what it takes.
    Takes the shape, its dimensions as sent and the table of dimensions by shape.
    Returns the dimensions as parsed; raises ValueError (a ValidationError) when they don't fit.
    """
    return by_shape[shape].model_validate(dimensions).model_dump()


class FlagCreate(BaseModel):
    """
    A flag being added to a PIR, and the whole record a PATCH is checked as once merged over the stored flag.
    Its dimensions are checked against its shape, and the survey's rules hold: an assessable flag has no
    non-assessable reason and any other has one; a flag added in the field, and only such a flag, has the mark
    'none'; an override (reported_quantity) is above zero. Its classification is forced first (pilot sweep #3): a
    corner quadrant is non-assessable for 'corner_quadrant', at 4in; an existing flag non-assessable for
    'existing_sidewalk', with no pay item, and a tree the same for 'tree'; no two of them go together; a flag that is
    none of them and still carries the 'corner_quadrant' reason (its shape changed) goes back to assessable. A
    classification, when sent, is written through first (apply_classification), over a thickness or is_existing sent
    with it; left out, those say what the flag is, as before the Simplified Smart PIR.
    """

    display_order: int = Field(ge=0)
    shape: FlagOwnShape
    dimensions: dict[str, Any]
    sketch_x: Optional[float] = Field(default=None, allow_inf_nan=False)
    sketch_y: Optional[float] = Field(default=None, allow_inf_nan=False)
    rotation: float = Field(default=0, allow_inf_nan=False)
    surveyed_mark: FlagMark
    surveyed_is_assessable: bool
    surveyed_non_assessable_reason: Optional[FlagNonAssessableReason] = None
    surveyed_thickness: FlagThickness
    added_in_field: bool = False
    pay_item_id: Optional[UUID] = None
    reported_quantity: Optional[Decimal] = Field(default=None, gt=0, allow_inf_nan=False)
    quantity_delta_reason: Optional[str] = None
    defect_codes: list[DefectCode] = []
    is_existing: bool = False
    is_tree: bool = False
    classification: Optional[FlagClassification] = None

    @model_validator(mode="before")
    @classmethod
    def _force_classification(cls, data: Any) -> Any:
        """
        Force the classification a corner quadrant, an existing flag or a tree always has, before the survey's rules are checked.
        Takes the raw flag (a dict, as sent or merged).
        Returns it with surveyed_is_assessable, the reason, the thickness and the pay item set as forced; raises ValueError for a corner quadrant marked existing or a tree, or a flag marked both.
        """
        if not isinstance(data, dict):
            return data
        data = dict(data)
        apply_classification(data)
        if data.get("is_existing") and data.get("is_tree"):
            raise ValueError(TREE_OR_EXISTING)
        if data.get("shape") == "corner_quadrant":
            if data.get("is_existing"):
                raise ValueError(EXISTING_NOT_CORNER_QUADRANT)
            if data.get("is_tree"):
                raise ValueError(TREE_NOT_CORNER_QUADRANT)
            data.update(surveyed_is_assessable=False, surveyed_non_assessable_reason=CORNER_QUADRANT_REASON,
                        surveyed_thickness=CORNER_QUADRANT_THICKNESS)
        elif data.get("is_existing"):
            data.update(surveyed_is_assessable=False, surveyed_non_assessable_reason=EXISTING_REASON, pay_item_id=None)
        elif data.get("is_tree"):
            data.update(surveyed_is_assessable=False, surveyed_non_assessable_reason=TREE_REASON, pay_item_id=None)
        elif data.get("surveyed_non_assessable_reason") == CORNER_QUADRANT_REASON:
            # No longer a corner quadrant (A8): back to the default, for its user to classify again
            data.update(surveyed_is_assessable=True, surveyed_non_assessable_reason=None)
        return data

    @model_validator(mode="after")
    def _check(self) -> "FlagCreate":
        """
        Check the dimensions against the shape (keeping them as parsed) and the survey's rules, and put the defect codes in order.
        Takes the parsed flag.
        Returns it; raises ValueError naming the first rule broken.
        """
        self.dimensions = checked_dimensions(self.shape, self.dimensions, FLAG_DIMENSIONS_BY_SHAPE)
        self.defect_codes = ordered_defect_codes(self.defect_codes)
        if self.surveyed_is_assessable and self.surveyed_non_assessable_reason is not None:
            raise ValueError("an assessable flag has no surveyed_non_assessable_reason")
        if not self.surveyed_is_assessable and self.surveyed_non_assessable_reason is None:
            raise ValueError("a flag that isn't assessable needs a surveyed_non_assessable_reason")
        if self.surveyed_mark == "none" and not self.added_in_field:
            raise ValueError("surveyed_mark 'none' is only for a flag added in the field")
        if self.added_in_field and self.surveyed_mark != "none":
            raise ValueError("a flag added in the field has surveyed_mark 'none'")
        return self


class FlagUpdate(BaseModel):
    """
    What is changing on a flag. Any field may be left out. A null counts as left out, except for sketch_x,
    sketch_y, surveyed_non_assessable_reason, pay_item_id and quantity_delta_reason, where it clears the field,
    reported_quantity, where it reverts to the computed quantity, and is_assessable_override, where it clears the
    override. The merged record is checked as FlagCreate. A classification says what the flag is, over is_existing and
    surveyed_thickness; is_assessable_override (an OE's, RE's or admin's, with its reason) says whether it is assessed,
    over the survey.
    """

    display_order: Optional[int] = None
    shape: Optional[FlagOwnShape] = None
    dimensions: Optional[dict[str, Any]] = None
    sketch_x: Optional[float] = None
    sketch_y: Optional[float] = None
    rotation: Optional[float] = None
    surveyed_mark: Optional[FlagMark] = None
    surveyed_is_assessable: Optional[bool] = None
    surveyed_non_assessable_reason: Optional[FlagNonAssessableReason] = None
    surveyed_thickness: Optional[FlagThickness] = None
    added_in_field: Optional[bool] = None
    pay_item_id: Optional[UUID] = None
    reported_quantity: Optional[Decimal] = None
    quantity_delta_reason: Optional[str] = None
    defect_codes: Optional[list[DefectCode]] = None
    is_existing: Optional[bool] = None
    classification: Optional[FlagClassification] = None
    is_assessable_override: Optional[bool] = None
    is_assessable_override_reason: Optional[str] = Field(default=None, max_length=500)


# What is one flag's own, so a bulk edit never writes it on several: its place, number, reported quantity, how it was
# added and its override
ONE_FLAG_FIELDS = ("display_order", "sketch_x", "sketch_y", "added_in_field", "reported_quantity", "quantity_delta_reason",
                   "is_assessable_override", "is_assessable_override_reason")


class FlagBulkCreate(BaseModel):
    """Several flags being added to one page, all or none (Slice Bulk Measurement B)."""

    flags: list[FlagCreate] = Field(min_length=1, max_length=100)


class FlagBulkUpdate(BaseModel):
    """One change to several of a PIR's flags, all or none (Slice Bulk Measurement B): a FlagUpdate, but for what is one flag's own (ONE_FLAG_FIELDS)."""

    flag_ids: list[UUID] = Field(min_length=1, max_length=200)
    patch: FlagUpdate

    @field_validator("patch")
    @classmethod
    def _shared_fields(cls, patch: FlagUpdate) -> FlagUpdate:
        """
        Refuse a field that is one flag's own.
        Takes the parsed patch.
        Returns it; raises ValueError naming the first such field.
        """
        for field in ONE_FLAG_FIELDS:
            if field in patch.model_fields_set:
                raise ValueError(f"{field} is set one flag at a time")
        return patch


class FlagOut(BaseModel):
    """
    A flag: a row of icid.flags, with its PIR's property and project. pir_page_id is the page it is drawn on (None
    only for a deleted flag from before pages), sketch_x / sketch_y / rotation its place there. computed_quantity is
    its shape's area; net_quantity that area less its non-assessable areas and the features subtracted from it (never
    below 0); quantity is what counts (the override, or else the net area) and is_overridden says which. Once an
    approved IDR claims it (migration 037), claimed_by_idr_id names that IDR (claimed_by_idr_number its number),
    is_constructed is true and constructed_on is the IDR's report date.
    """

    id: UUID
    pir_id: UUID
    pir_page_id: Optional[UUID] = None
    property_id: UUID
    project_id: str
    display_order: int
    added_in_field: bool
    shape: str
    dimensions: dict[str, Any]
    sketch_x: Optional[float] = None
    sketch_y: Optional[float] = None
    rotation: float
    surveyed_mark: str
    surveyed_is_assessable: bool
    surveyed_non_assessable_reason: Optional[str] = None
    surveyed_thickness: str
    is_constructed: bool
    pay_item_id: Optional[UUID] = None
    computed_quantity: float
    reported_quantity: Optional[float] = None
    quantity: float
    is_overridden: bool
    quantity_delta_reason: Optional[str] = None
    defect_codes: list[str] = []
    non_assessable_areas_count: int = 0
    non_assessable_quantity: float = 0
    subtracted_quantity: float = 0
    net_quantity: Optional[float] = None
    created_at: datetime
    updated_at: datetime
    created_by: UUID
    deleted_at: Optional[datetime] = None
    deleted_by: Optional[UUID] = None
    claimed_by_idr_id: Optional[UUID] = None
    claimed_by_idr_number: Optional[str] = None
    constructed_on: Optional[date] = None
    # Its measurement (Slice Y3a), and whether that is a bundle of several flags (Slice Y4a: the workspace groups by it)
    measurement_id: Optional[UUID] = None
    bundled: bool = False
    # Sidewalk that stays, drawn for context: never billed or assessed (pilot sweep #3)
    is_existing: bool = False
    # What it is, worked out by the database: constructed_4, constructed_7, existing or tree (Simplified Smart PIR)
    classification: str
    # The shape and dimensions it was first saved with; None for a flag from before they were kept
    original_dimensions: Optional[dict[str, Any]] = None
    # Who added a flag added in the field, and whether an OE, RE or admin stands behind it: until then it doesn't bill
    added_by_role: Optional[str] = None
    added_flag_confirmed: bool = False
    # The override of its assessability (surveyed_is_assessable carries it): None for none
    is_assessable_override: Optional[bool] = None
    is_assessable_override_reason: Optional[str] = None
    is_assessable_override_by: Optional[UUID] = None
    is_assessable_override_by_name: Optional[str] = None
    is_assessable_override_at: Optional[datetime] = None
    assessable_before_override: Optional[bool] = None


class FlagResponse(BaseModel):
    status: str
    message: str
    data: FlagOut


class FlagListResponse(BaseModel):
    status: str
    message: str
    data: list[FlagOut]
