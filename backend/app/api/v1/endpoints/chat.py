"""VISION dialogue and LLM backend connection REST endpoints (SA-36)."""

import asyncio
import json
from typing import Any

from fastapi import APIRouter, Depends, Header, Request, Response, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import CurrentActor, decode_hs256_jwt, require_roles
from app.core.rate_limit import enforce_guest_chat_rate_limit
from app.schemas.chat import ChatMessageRequest, ChatMessageResponse, LlmHealthResponse
from app.services import llm_service as svc
from app.services.dialect_eval_service import evaluate_pipeline

router = APIRouter()
_optional_bearer = HTTPBearer(auto_error=False)


@router.get(
    "/health",
    response_model=LlmHealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Report configured LLM provider, model, and readiness status",
)
async def get_chat_llm_health() -> LlmHealthResponse:
    return svc.get_llm_health()


@router.post(
    "/message",
    response_model=ChatMessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Send a visitor/candidate message to VISION / LLM backend (French, Derja, Arabizi)",
)
async def post_chat_message(
    payload: ChatMessageRequest,
    request: Request,
    response: Response,
    x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db),
) -> ChatMessageResponse:
    is_authenticated = False
    account_id: str | None = None
    candidate_id: str | None = None
    school_scope: str | None = None
    actor_role = "guest"

    if credentials is not None and credentials.scheme.lower() == "bearer":
        claims = decode_hs256_jwt(credentials.credentials, expected_type="access")
        is_authenticated = True
        account_id = str(claims["sub"])
        raw_cand_id = claims.get("candidate_id")
        candidate_id = str(raw_cand_id) if raw_cand_id else None
        raw_scope = claims.get("school_scope")
        school_scope = str(raw_scope).strip().lower() if raw_scope else None
        actor_role = str(claims.get("role") or "student").lower()
    else:
        await enforce_guest_chat_rate_limit(request, response)

    # Anti-IDOR session binding: authenticated callers are bound strictly to their
    # verified JWT identity (candidate_id for students, account_id for staff) and
    # NEVER trust arbitrary client-supplied payload.session_id or X-Session-ID.
    if is_authenticated:
        resolved_session_id = candidate_id or account_id
    else:
        resolved_session_id = payload.session_id or x_session_id
    # Pass db unconditionally so Give-or-Keep read-only catalog (SA-73) & RAG (SA-63) tools
    # work for anonymous visitors; private CandidateProfile reads/writes stay gated on
    # is_authenticated=True inside VisionSupervisor.
    return await svc.generate_chat_reply(
        payload,
        session_id=resolved_session_id,
        candidate_id=candidate_id,
        account_id=account_id,
        is_authenticated=is_authenticated,
        actor_role=actor_role,
        school_scope=school_scope,
        db=db,
    )


@router.post(
    "/stream",
    status_code=status.HTTP_200_OK,
    summary="Stream VISION / LLM reply word-by-word via Server-Sent Events (SSE)",
)
async def post_chat_stream(
    payload: ChatMessageRequest,
    request: Request,
    response: Response,
    x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db),
) -> StreamingResponse:
    is_authenticated = False
    account_id: str | None = None
    candidate_id: str | None = None
    school_scope: str | None = None
    actor_role = "guest"

    if credentials is not None and credentials.scheme.lower() == "bearer":
        claims = decode_hs256_jwt(credentials.credentials, expected_type="access")
        is_authenticated = True
        account_id = str(claims["sub"])
        raw_cand_id = claims.get("candidate_id")
        candidate_id = str(raw_cand_id) if raw_cand_id else None
        raw_scope = claims.get("school_scope")
        school_scope = str(raw_scope).strip().lower() if raw_scope else None
        actor_role = str(claims.get("role") or "student").lower()
    else:
        await enforce_guest_chat_rate_limit(request, response)

    resolved_session_id = (
        (candidate_id or account_id) if is_authenticated else (payload.session_id or x_session_id)
    )

    async def event_generator():
        try:
            async for evt in svc.stream_chat_reply(
                payload,
                session_id=resolved_session_id,
                candidate_id=candidate_id,
                account_id=account_id,
                is_authenticated=is_authenticated,
                actor_role=actor_role,
                school_scope=school_scope,
                db=db,
            ):
                yield f"data: {json.dumps(evt, ensure_ascii=False)}\n\n"
        except Exception as exc:
            err_evt = {"type": "error", "detail": str(exc)}
            yield f"data: {json.dumps(err_evt, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get(
    "/evaluate-dialect",
    status_code=status.HTTP_200_OK,
    summary="Run SA-34 multilingual & Arabizi benchmark (responsable/admin/direction)",
)
async def get_dialect_evaluation_benchmark(
    _actor: CurrentActor = Depends(require_roles("admin", "direction", "responsable")),
) -> dict[str, Any]:
    report = await asyncio.to_thread(evaluate_pipeline)
    return report.to_dict()

