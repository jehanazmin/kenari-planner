"""Structured output schema shared by the LLM extractor and the rule-based extractor.
The LLM must return exactly this shape; anything else is rejected by pydantic validation."""
from typing import List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

EventType = Literal[
    "machine_breakdown",   # station loses capacity now / in the future
    "machine_recovery",    # station repaired earlier than expected / back to normal
    "past_breakdown",      # loss already happened (reported late) - informational
    "bom_change",          # ECN: material replaced or quantity per unit changed from a day
    "supplier_delay",      # shipments from a supplier in an arrival window slip by N days
    "quality_hold",        # stock quarantined / removed
    "yield_drop",          # higher scrap at a station for some days
    "new_order", "rush_order", "change_order", "cancel_order",
    "other",
]


class ExtractedEvent(BaseModel):
    event_type: EventType
    station: Optional[str] = Field(None, description="S1..S6")
    capacity_loss_fraction: Optional[float] = Field(None, ge=0, le=1, description="1 = fully down, 0.5 = half capacity")
    lost_minutes: Optional[float] = Field(None, ge=0, description="explicit minutes lost (e.g. 6 hours = 360)")
    start_day: Optional[int] = Field(None, description="first affected working day (absolute)")
    end_day: Optional[int] = Field(None, description="last affected working day (absolute, inclusive)")
    duration_days: Optional[float] = Field(None, ge=0, le=60)
    product: Optional[str] = None
    order_id: Optional[str] = None
    quantity: Optional[float] = Field(None, ge=0)
    previous_quantity: Optional[float] = Field(None, ge=0)
    due_day: Optional[int] = None
    material_removed: Optional[str] = None
    material_added: Optional[str] = None
    qty_per_unit: Optional[float] = Field(None, ge=0, le=100)
    effective_day: Optional[int] = None
    ecn_id: Optional[str] = None
    supplier: Optional[str] = None
    arrival_from_day: Optional[int] = None
    arrival_to_day: Optional[int] = None
    delay_days: Optional[float] = Field(None, ge=0, le=60)
    material: Optional[str] = None
    scrap_fraction: Optional[float] = Field(None, ge=0, le=1)
    uncertain: bool = False
    uncertainty_reasons: List[str] = Field(default_factory=list)
    summary: str = ""

    @field_validator("station")
    @classmethod
    def _st(cls, v):
        if v is None:
            return v
        v = v.strip().upper()
        if v not in {"S1", "S2", "S3", "S4", "S5", "S6"}:
            raise ValueError("unknown station")
        return v


class Extraction(BaseModel):
    events: List[ExtractedEvent]
    language: Optional[str] = None
    suspicious_instructions: bool = False
