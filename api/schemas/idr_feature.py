from datetime import date, datetime
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, computed_field

from api.schemas.idr_flag import FlagState, IdrFlagCounts
from api.schemas.property import display_address_of


class IdrFeature(BaseModel):
    """
    A detectable warning unit (DWU, pilot sweep #3 D') as an IDR lists it: where it is (its site and page), its shape and
    dimensions (a template's rectangle: L the width and W the depth, feet), its drawn area (SF) and reported quantity
    (None for none), its pay item and what it comes to in that unit (amount: the reported quantity, else the drawn area,
    for a pay item in SF; None otherwise), its state, the override that put it there, and who claimed it.
    """

    feature_id: UUID
    pir_id: UUID
    pir_page_id: UUID
    page_number: int
    feature_type: str
    shape: Optional[str] = None
    dimensions: Optional[dict[str, Any]] = None
    computed_quantity: Optional[float] = None
    reported_quantity: Optional[float] = None
    label: Optional[str] = None
    property_id: UUID
    property_kind: str
    boro: Optional[str] = None
    block: Optional[str] = None
    lot: Optional[str] = None
    address: Optional[str] = None
    intersection_street_1: Optional[str] = None
    intersection_street_2: Optional[str] = None
    quadrant: Optional[str] = None
    facing_street: Optional[str] = None
    pay_item_id: Optional[UUID] = None
    pay_item_ref: Optional[str] = None
    budget_code: Optional[str] = None
    pay_item_description: Optional[str] = None
    unit: Optional[str] = None
    amount: Optional[float] = None
    state: FlagState
    override: Optional[Literal["exclude", "include"]] = None
    on_imported_site: bool
    claimed_by_idr_id: Optional[UUID] = None
    claimed_by_idr_number: Optional[str] = None
    constructed_on: Optional[date] = None
    deleted_at: Optional[datetime] = None
    overridden: bool = False

    @computed_field
    @property
    def display_address(self) -> str:
        """
        Label the feature's site as a property is labelled.
        Takes the feature.
        Returns the label.
        """
        return display_address_of(self.property_kind, self.address, self.intersection_street_1,
                                  self.intersection_street_2, self.quadrant, self.facing_street)


class IdrFeaturePayItem(BaseModel):
    """
    One line of an IDR's DWU rollup: a pay item and the area its DWUs come to (SF, 2 decimal places). Before
    approval it is summed from the attributed features (pay_item_id and feature_count set); once approved it is the
    from_features quantity row frozen at approval (neither set).
    """

    pay_item_id: Optional[UUID] = None
    pay_item_ref: Optional[str] = None
    budget_code: Optional[str] = None
    description: Optional[str] = None
    unit: Optional[str] = None
    amount: float
    feature_count: Optional[int] = None


class IdrFeatures(BaseModel):
    """
    An IDR's detectable warning units: frozen once it is approved (the DWUs it claimed and the rollup it wrote), live
    before. unmapped counts the attributed (or claimed) DWUs that add nothing to the rollup: without a pay item in SF, or
    without a shape.
    """

    idr_id: UUID
    status: str
    task_order_id: Optional[UUID] = None
    frozen: bool
    counts: IdrFlagCounts
    features: list[IdrFeature]
    pay_items: list[IdrFeaturePayItem]
    unmapped: int


class IdrFeaturesResponse(BaseModel):
    status: str
    message: str
    data: IdrFeatures
