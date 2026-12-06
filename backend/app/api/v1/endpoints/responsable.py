"""NAU Responsable Cockpit & 1-Page Executive Brief REST endpoints (SA-80 / #83).

Feeds the Next.js `/responsable` portal (`frontend/src/services/responsable-service.ts`)
with live PostgreSQL dossiers and decision-support 1-Page Executive Candidate Briefs.

Governance (Non-Negotiable):
- Strict RBAC + fail-closed `actor.school_scope` isolation for `responsable` accounts.
- Strict HITL compliance: these endpoints are strictly read/synthesis decision-support views
  and NEVER emit, propose as binding, or persist `ADMITTED`, `WAITLIST`, or `REJECTED`.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentActor, require_roles
from app.schemas.orientation_report import (
    CandidateExecutiveBriefResponse,
    ResponsableDossierItem,
)
from app.services import orientation_report_service as report_svc

router = APIRouter()

_StaffActor = Depends(require_roles("responsable", "rh", "direction", "admin"))


@router.get(
    "/dossiers",
    response_model=list[ResponsableDossierItem],
    status_code=status.HTTP_200_OK,
    summary="List live school-scoped candidate dossiers for the /responsable cockpit (SA-80)",
)
async def list_responsable_dossiers_endpoint(
    school: str | None = Query(
        default=None,
        description="Optional school filter: IIT, ISB, ISA, or ALL (responsables locked to scope).",
    ),
    status_filter: str | None = Query(
        default=None,
        alias="status",
        description="Optional candidate status filter (e.g. PREINSCRIBED, QCM_DONE, SCHEDULED).",
    ),
    actor: CurrentActor = _StaffActor,
    db: AsyncSession = Depends(get_db),
) -> list[ResponsableDossierItem]:
    """Return live backend dossiers compatible with frontend `CandidateDossier[]`."""
    return await report_svc.list_responsable_dossiers(
        db,
        actor=actor,
        school=school,
        status_filter=status_filter,
    )


@router.get(
    "/dossiers/{candidate_id}",
    response_model=ResponsableDossierItem,
    status_code=status.HTTP_200_OK,
    summary="Retrieve a single candidate dossier card for the /responsable cockpit (SA-80)",
)
async def get_responsable_dossier_endpoint(
    candidate_id: UUID,
    actor: CurrentActor = _StaffActor,
    db: AsyncSession = Depends(get_db),
) -> ResponsableDossierItem:
    """Return one candidate dossier card by candidate_id or school dossier_id."""
    return await report_svc.get_responsable_dossier_detail(
        db,
        actor=actor,
        candidate_or_dossier_id=candidate_id,
    )


@router.get(
    "/dossiers/{candidate_id}/brief",
    response_model=CandidateExecutiveBriefResponse,
    status_code=status.HTTP_200_OK,
    summary="Generate 1-Page Executive Candidate Brief (Fiche Synthétique 1-Page — SA-80)",
)
async def get_dossier_executive_brief_endpoint(
    candidate_id: UUID,
    persist: bool = Query(
        default=True,
        description="Persist/refresh `<school>.briefs` when a submitted school dossier exists.",
    ),
    actor: CurrentActor = _StaffActor,
    db: AsyncSession = Depends(get_db),
) -> CandidateExecutiveBriefResponse:
    """Aggregate VLM verification, grades, SA-79 scores, QCM results & interview talking points."""
    return await report_svc.generate_executive_candidate_brief(
        db,
        actor=actor,
        candidate_or_dossier_id=candidate_id,
        persist_brief=persist,
    )


@router.get(
    "/candidates/{candidate_id}/brief",
    response_model=CandidateExecutiveBriefResponse,
    status_code=status.HTTP_200_OK,
    summary="Alias for 1-Page Executive Candidate Brief (api_contract.md §7 — SA-80)",
)
async def get_candidate_executive_brief_alias_endpoint(
    candidate_id: UUID,
    persist: bool = Query(
        default=True,
        description="Persist/refresh `<school>.briefs` when a submitted school dossier exists.",
    ),
    actor: CurrentActor = _StaffActor,
    db: AsyncSession = Depends(get_db),
) -> CandidateExecutiveBriefResponse:
    """Contract-aligned alias returning the exact same 1-Page Executive Candidate Brief."""
    return await report_svc.generate_executive_candidate_brief(
        db,
        actor=actor,
        candidate_or_dossier_id=candidate_id,
        persist_brief=persist,
    )
