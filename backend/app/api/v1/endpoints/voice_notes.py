"""REST endpoints for SmartCampus voice note transcription and Voice-to-RAG pipeline."""

import logging
from typing import Annotated, get_args

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import decode_hs256_jwt
from app.core.rate_limit import enforce_guest_chat_rate_limit
from app.schemas.voice_note import (
    CampusScope,
    VoiceNoteHealthResponse,
    VoiceNoteMode,
    VoiceNoteProcessRequest,
    VoiceNoteProcessResponse,
    VoiceNoteTranscribeResponse,
)
from app.services import whisper_service
from app.services.guest_session_service import verify_signed_guest_cookie_token

logger = logging.getLogger(__name__)

router = APIRouter()
_optional_bearer = HTTPBearer(auto_error=False)
_VALID_VOICE_MODES: frozenset[str] = frozenset(get_args(VoiceNoteMode))
_VALID_CAMPUS_SCOPES: frozenset[str] = frozenset(get_args(CampusScope))


def _resolve_guest_cookie_session_id(request: Request) -> str | None:
    cookie_token = request.cookies.get(settings.GUEST_SESSION_COOKIE_NAME)
    if not cookie_token:
        return None
    try:
        return str(verify_signed_guest_cookie_token(cookie_token))
    except HTTPException:
        return None


@router.get(
    "/health",
    response_model=VoiceNoteHealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Check Whisper STT engine readiness (faster-whisper / HTTP / mock)",
)
async def get_voice_notes_health() -> VoiceNoteHealthResponse:
    """Expose local/remote Whisper engine status, model name, VAD, and cache readiness."""
    return whisper_service.get_whisper_health()


@router.post(
    "/transcribe",
    response_model=VoiceNoteTranscribeResponse,
    status_code=status.HTTP_200_OK,
    summary="Transcribe student voice note into text for review (Whisper STT)",
    description=(
        "Accepts a voice recording (webm, mp4, m4a, mp3, wav, ogg up to 25MB). "
        "Transcribes it with local Whisper STT (whisper-large-v3, keyless via "
        "WHISPER_PROVIDER=local) using domain context for IIT, ISB, and ISA "
        "(French, Derja, and Modern Standard Arabic). "
        "Returns the transcript for user review/correction without invoking the LLM."
    ),
)
async def post_transcribe_voice_note(
    audio: Annotated[UploadFile, File(description="Voice recording audio file")],
    request: Request,
    response: Response,
    mode: Annotated[VoiceNoteMode, Form(description="Language mode")] = "auto",
    campus_scope: Annotated[CampusScope, Form(description="Target school filter")] = "all",
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
) -> VoiceNoteTranscribeResponse:
    """Step 1: Transcribe the audio note with Whisper, returning editable transcript."""
    if credentials is not None and credentials.scheme.lower() == "bearer":
        decode_hs256_jwt(credentials.credentials, expected_type="access")
    else:
        await enforce_guest_chat_rate_limit(request, response)

    return await whisper_service.transcribe_audio(
        file=audio,
        mode=mode,
        campus_scope=campus_scope,
    )


@router.post(
    "/process",
    response_model=VoiceNoteProcessResponse,
    status_code=status.HTTP_200_OK,
    summary="Process voice note or confirmed transcript end-to-end through Hybrid RAG & VISION",
    description=(
        "Supports both seamless single-call `multipart/form-data` audio uploads "
        "(Voice -> Whisper STT -> SA-96 Arabizi/Derja expansion -> SA-61 Hybrid RAG -> "
        "SA-63 Cited VISION reply + Redis memory) and 2-step `application/json` reviewed "
        "transcript payloads (`VoiceNoteProcessRequest`)."
    ),
)
async def post_process_voice_note(
    request: Request,
    response: Response,
    x_session_id: str | None = Header(default=None, alias="X-Session-ID"),
    credentials: HTTPAuthorizationCredentials | None = Depends(_optional_bearer),
    db: AsyncSession = Depends(get_db),
) -> VoiceNoteProcessResponse:
    """Execute end-to-end Voice-to-RAG pipeline (multipart audio or JSON reviewed transcript)."""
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

    content_type = (request.headers.get("content-type") or "").lower()

    if "multipart/form-data" in content_type:
        form = await request.form()
        audio_field = form.get("audio")
        if not isinstance(audio_field, (UploadFile, StarletteUploadFile)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="An 'audio' file field is required for multipart voice processing.",
            )

        raw_mode = str(form.get("mode") or "auto").strip()
        if raw_mode not in _VALID_VOICE_MODES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid mode '{raw_mode}'. Expected one of: auto, derja, ar, fr.",
            )
        mode: VoiceNoteMode = raw_mode  # type: ignore[assignment]

        raw_scope_field = str(form.get("campus_scope") or "all").strip()
        if raw_scope_field not in _VALID_CAMPUS_SCOPES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Invalid campus_scope '{raw_scope_field}'. "
                    "Expected one of: all, IIT, ISB, ISA."
                ),
            )
        campus_scope: CampusScope = raw_scope_field  # type: ignore[assignment]

        raw_form_sid = form.get("session_id")
        form_session_id = str(raw_form_sid).strip() if raw_form_sid else None

        if is_authenticated:
            resolved_session_id = candidate_id or account_id
        else:
            resolved_session_id = (
                form_session_id or x_session_id or _resolve_guest_cookie_session_id(request)
            )

        return await whisper_service.process_audio_to_rag(
            file=audio_field,  # type: ignore[arg-type]
            mode=mode,
            campus_scope=campus_scope,
            session_id=resolved_session_id,
            candidate_id=candidate_id,
            account_id=account_id,
            is_authenticated=is_authenticated,
            actor_role=actor_role,
            school_scope=school_scope,
            db=db,
        )

    # Default path: application/json (2-step user-confirmed transcript flow)
    try:
        raw_body = await request.json()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid JSON payload for voice note processing.",
        ) from exc

    try:
        payload = VoiceNoteProcessRequest.model_validate(raw_body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(include_context=False),
        ) from exc

    # Anti-IDOR parity with /api/v1/chat/message: authenticated callers stay bound
    # strictly to their verified JWT identity (candidate_id or account_id).
    if is_authenticated:
        resolved_session_id = candidate_id or account_id
    else:
        resolved_session_id = (
            payload.session_id or x_session_id or _resolve_guest_cookie_session_id(request)
        )

    return await whisper_service.process_voice_transcript_to_rag(
        transcript_id=payload.transcript_id,
        final_transcript=payload.final_transcript,
        mode=payload.mode,
        campus_scope=payload.campus_scope,
        session_id=resolved_session_id,
        candidate_id=candidate_id,
        account_id=account_id,
        is_authenticated=is_authenticated,
        actor_role=actor_role,
        school_scope=school_scope,
        db=db,
    )
