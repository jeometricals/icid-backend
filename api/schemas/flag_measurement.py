from datetime import datetime
from typing import Annotated, Any, Literal, Optional, Union
from uuid import UUID

from pydantic import BaseModel, Discriminator, Field, Tag, model_validator

# What a bundle's outline may be: rectangles measured, or a polygon drawn (Phase 2b)
OutlineShape = Literal["component_rectangles", "polygon_with_arcs"]


class Rectangle(BaseModel):
    """One of a bundle's measured rectangles, in feet."""

    L: float = Field(gt=0, lt=100000, allow_inf_nan=False)
    W: float = Field(gt=0, lt=100000, allow_inf_nan=False)

    model_config = {"extra": "forbid"}


class OuterDimensions(BaseModel):
    """What the OE measured of a bundle's outline: 1 to 3 rectangles (an L or a T takes 2 or 3)."""

    rectangles: list[Rectangle] = Field(min_length=1, max_length=3)

    model_config = {"extra": "forbid"}


class Vertex(BaseModel):
    """A corner of a drawn outline, in the page's native pixels."""

    x: float = Field(allow_inf_nan=False)
    y: float = Field(allow_inf_nan=False)

    model_config = {"extra": "forbid"}


class OutlineSegment(BaseModel):
    """A side of a drawn outline: a line, or an arc with its height above the chord in page pixels (positive: outward)."""

    from_: int = Field(alias="from", ge=0)
    to: int = Field(ge=0)
    kind: Literal["line", "arc"]
    bulge: Optional[float] = Field(default=None, allow_inf_nan=False)

    model_config = {"extra": "forbid"}


class PolygonOutline(BaseModel):
    """A bundle's outline drawn on the page (Phase 2b): 3 to 50 vertices and a side from each to the next, closing back to the first (api/services/polygon_outline.py checks it as a shape)."""

    vertices: list[Vertex]
    segments: list[OutlineSegment]

    model_config = {"extra": "forbid"}


def _outline_kind(value: Any) -> str:
    """
    Which outline a body holds, by its keys.
    Takes the outer_dimensions as sent (or a model already read).
    Returns the outer_shape it is checked as.
    """
    drawn = isinstance(value, PolygonOutline) or (isinstance(value, dict) and ("vertices" in value or "segments" in value))
    return "polygon_with_arcs" if drawn else "component_rectangles"


Outline = Annotated[Union[Annotated[OuterDimensions, Tag("component_rectangles")],
                          Annotated[PolygonOutline, Tag("polygon_with_arcs")]], Discriminator(_outline_kind)]


class BundleIn(BaseModel):
    """POST /v1/pir-pages/{pir_page_id}/measurements/bundle: the flags to bundle and the outline measured, rectangles unless outer_shape says it is a drawn polygon."""

    flag_ids: list[UUID]
    outer_shape: OutlineShape = "component_rectangles"
    outer_dimensions: Outline

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def _one_shape(self) -> "BundleIn":
        """The outline is of the shape named."""
        if _outline_kind(self.outer_dimensions) != self.outer_shape:
            raise ValueError(f"outer_dimensions aren't a {self.outer_shape} outline")
        return self


class MeasurementPatch(BaseModel):
    """PATCH /v1/measurements/{measurement_id} (Slice Y4a): mark a bundle re-measured, with its new outline or not. A bundle keeps its outer_shape: one sent must be the outline's and the bundle's."""

    needs_remeasure: Optional[Literal[False]] = None
    outer_shape: Optional[OutlineShape] = None
    outer_dimensions: Optional[Outline] = None

    model_config = {"extra": "forbid"}

    @model_validator(mode="after")
    def _one_shape(self) -> "MeasurementPatch":
        """The outline, when both are sent, is of the shape named."""
        if None not in (self.outer_shape, self.outer_dimensions) and _outline_kind(self.outer_dimensions) != self.outer_shape:
            raise ValueError(f"outer_dimensions aren't a {self.outer_shape} outline")
        return self


class MeasurementMember(BaseModel):
    """
    A flag measured by a measurement, with its part of it. original_area_sf is the area it was first saved with (None
    when not known), drift_pct how far its share of the outer area is from that, and drift_warning whether that is past
    25% either way (a warning only).
    """

    flag_id: UUID
    display_order: int
    pir_page_id: Optional[UUID] = None
    area_share_fraction: float
    computed_quantity: float
    quantity: float
    original_area_sf: Optional[float] = None
    drift_pct: Optional[float] = None
    drift_warning: bool = False
    claimed_by_idr_id: Optional[UUID] = None
    deleted_at: Optional[datetime] = None


class MeasurementOut(BaseModel):
    """A measurement (Slices Y3a, Y3b): solo (one flag's own) or a bundle, with its members."""

    measurement_id: UUID
    pir_id: UUID
    property_id: UUID
    project_id: str
    outer_shape: str
    outer_dimensions: dict[str, Any]
    outer_area: float
    deductions: list[dict[str, Any]]
    needs_remeasure: bool
    pay_item_id: Optional[UUID] = None
    surveyed_thickness: Optional[str] = None
    surveyed_is_assessable: Optional[bool] = None
    bundled: bool
    frozen: bool
    claimed_by_idr_number: Optional[str] = None
    retired_at: Optional[datetime] = None
    created_at: datetime
    created_by: UUID
    created_by_name: Optional[str] = None
    updated_at: datetime
    updated_by: Optional[UUID] = None
    members: list[MeasurementMember]


class MeasurementResponse(BaseModel):
    """The response wrapping one measurement."""

    status: str
    message: str
    data: MeasurementOut
