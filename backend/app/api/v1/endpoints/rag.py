"""Grounded RAG Q&A with official source citations REST endpoints (1.2_Librarian — SA-63)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import decode_hs256_jwt, resolve_actor_stage
from app.core.rate_limit import enforce_guest_chat_rate_limit
from app.schemas.rag import RagAskRequest, RagAskResponse, RagHealthResponse
from app.schemas.session import ActorStage
from app.services import rag_qa_service

router = APIRouter()
_optional_bearer = HTTPBearer(auto_error=False)


@router.get(
    "/health",
    response_model=RagHealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Report RAG Q&A readiness (LLM, embeddings, reranker, CRAG thresholds)",
)
async def get_rag_qa_health() -> RagHealthResponse:
    return rag_qa_service.get_rag_health()


@router.post(
    "/ask",
    response_model=RagAskResponse,
    status_code=status.HTTP_200_OK,
    summary="Answer an IIT/ISB/ISA question with official corpus citations (1.2_Librarian)",
)
async def post_rag_ask(
    payload: RagAskRequest,
    request: Request,
    response: Response,
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db),
) -> RagAskResponse:
    actor_stage: ActorStage = "VISITOR"

    if credentials is not None and credentials.scheme.lower() == "bearer":
        claims = decode_hs256_jwt(credentials.credentials, expected_type="access")
        actor_role = str(claims.get("role") or "student").lower()
        actor_stage = resolve_actor_stage(actor_role, is_authenticated=True)
    else:
        await enforce_guest_chat_rate_limit(request, response)

    return await rag_qa_service.answer_rag_question(
        db,
        payload,
        actor_stage=actor_stage,
    )
