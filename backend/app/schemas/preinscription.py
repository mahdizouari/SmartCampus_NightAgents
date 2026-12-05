"""Request and response schemas for candidate pre-inscriptions (SA-82)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

SchoolCode = Literal["iit", "isb", "isa"]
PreinscriptionStatus = Literal[
    "PREINSCRIBED",
    "QCM_DONE",
    "SCHEDULED",
    "INTERVIEWED",
    "DECIDED",
    "WITHDRAWN",
]


class PreinscriptionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    program_id: UUID
    school_code: SchoolCode


class PreinscriptionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    candidate_id: UUID
    program_id: UUID
    school_code: SchoolCode
    dossier_id: UUID
    status: PreinscriptionStatus
    submitted_at: datetime


class PreinscriptionListResponse(BaseModel):
    total: int
    items: list[PreinscriptionResponse]
