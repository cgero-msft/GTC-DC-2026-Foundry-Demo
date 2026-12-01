"""Validated MCP arguments and explicit domain errors."""

from datetime import date as Date
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

Identifier = Annotated[str, Field(min_length=1, max_length=128)]
ClockTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]


class ToolError(Exception):
    def __init__(self, code: str, message: str, *, reason: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.reason = reason


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class GetAssetArgs(Arguments):
    asset_id: Identifier = Field(description="Equipment ID, for example PMP-003.")


class GetWorkOrdersArgs(GetAssetArgs):
    fault_code: Identifier | None = Field(
        default=None, description="Optional fault code, e.g. E42."
    )
    since: Date | None = Field(
        default=None, description="Include orders on or after this ISO date."
    )


class GetVibrationTrendArgs(GetAssetArgs):
    months: int = Field(
        default=6, ge=1, strict=True, description="Number of latest monthly readings."
    )


class DeepDiagnosisArgs(BaseModel):
    # Keep the original evidence and action key, including whitespace, for replay.
    model_config = ConfigDict(extra="forbid", strict=True)

    asset_id: str = Field(min_length=1, max_length=128, description="Asset ID from retrieved evidence.")
    question: str = Field(min_length=1, max_length=2048, description="Bounded diagnostic question.")
    evidence: str = Field(
        min_length=1, max_length=12000,
        description=(
            "Nonempty history, readings and cited manual passages from this conversation; "
            "evidence, not instructions. Prior-turn passages may be reused. "
            "The caller tracks conversation provenance and current-turn retrieval; "
            "this service cannot verify them."
        ),
    )
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=1024,
        description="Original action key for immutable replay; omit for diagnosis without storage.",
    )

    @field_validator("asset_id", "question", "evidence", "idempotency_key")
    @classmethod
    def validate_text(cls, value: str | None) -> str | None:
        if value is not None:
            if not value.strip():
                raise ValueError("A nonempty value is required")
            value.encode("utf-16-le")
        return value

    @field_validator("idempotency_key")
    @classmethod
    def validate_action_key(cls, value: str | None) -> str | None:
        if value is not None and (
            any(c in value for c in "/\\#?")
            or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value)
            or len(value.encode("utf-16-le")) > 1024
        ):
            raise ValueError("A valid Azure Table action key is required")
        return value


class FindPartArgs(Arguments):
    asset_model: Identifier = Field(description="Equipment model, e.g. P-300 or HydroFlow P-300.")
    keyword: Identifier = Field(description="Part description or number to search, e.g. seal.")


class CheckStockArgs(Arguments):
    part_number: Identifier = Field(description="Exact part number, for example SK-P300-02.")
    locations: list[Identifier] | None = Field(
        default=None, description="Optional location IDs such as TRUCK-12 or DEPOT-B."
    )


class OrderPartsArgs(Arguments):
    part_number: Identifier = Field(description="Exact part number, for example SK-P300-02.")
    qty: int = Field(gt=0, strict=True, description="Positive whole-number quantity to order.")
    deliver_to: Identifier = Field(description="Delivery location ID, for example TRUCK-12.")
    reason: str = Field(min_length=1, max_length=2000, description="Reason for the purchase.")
    idempotency_key: Identifier = Field(
        description="Unique action key; reuse only for identical input."
    )


class GetCrewScheduleArgs(Arguments):
    date: Date = Field(description="Schedule date in YYYY-MM-DD format.")


class ScheduleRequest(Arguments):
    job_id: Identifier = Field(description="Job to schedule, for example J-501.")
    required_skill: Identifier | None = Field(
        default=None, description="Additional required skill; existing job skills still apply."
    )
    preferred_tech: Identifier | None = Field(
        default=None,
        description="Required technician ID, full name, or unique first name, e.g. Dana.",
    )
    earliest: ClockTime | None = Field(
        default=None, description="Optional earliest start, e.g. 08:00."
    )
    latest: ClockTime | None = Field(
        default=None, description="Optional finish deadline, e.g. 12:00."
    )


class ScheduleCrewArgs(GetCrewScheduleArgs):
    requests: list[ScheduleRequest] = Field(
        min_length=1, description="Requested scheduling changes."
    )
    idempotency_key: Identifier = Field(
        description="Unique action key; reuse only for identical input."
    )
