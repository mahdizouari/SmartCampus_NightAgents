"""Whisper speech-to-text integration service for SmartCampus voice notes.

Defaults to local keyless Whisper STT (`WHISPER_PROVIDER=local`) or any OpenAI-compatible
`/audio/transcriptions` endpoint. Supports trilingual orientation covering IIT, ISB, and ISA
in Tunisian Derja, Modern Standard Arabic (Fusha), and French with domain terminology.
"""

import logging
from typing import Any
from uuid import uuid4

import httpx
from fastapi import HTTPException, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.schemas.chat import ChatMessageRequest, CragStatus
from app.schemas.voice_note import (
    CampusScope,
    VoiceNoteMode,
    VoiceNoteProcessResponse,
    VoiceNoteTranscribeResponse,
)

logger = logging.getLogger(__name__)

# Max allowed audio size: 25 MB (Whisper STT limit)
MAX_AUDIO_SIZE_BYTES = 25 * 1024 * 1024

ALLOWED_AUDIO_EXTENSIONS = {"webm", "mp4", "m4a", "mp3", "wav", "ogg"}

ALLOWED_AUDIO_MIME_TYPES = {
    "audio/webm",
    "video/webm",
    "audio/mp4",
    "video/mp4",
    "audio/m4a",
    "audio/x-m4a",
    "audio/aac",
    "audio/mpeg",
    "audio/mp3",
    "audio/wav",
    "audio/x-wav",
    "audio/wave",
    "audio/ogg",
    "application/ogg",
    "audio/vorbis",
    "audio/opus",
}

# Domain-specific prompts guiding Whisper on academic terminology and Tunisian dialect
WHISPER_PROMPTS: dict[VoiceNoteMode, str] = {
    "derja": (
        "SmartCampus orientation NAU Sfax: IIT, ISB, ISA. Admissions, inscription, filières, "
        "licence, mastère, cycle d'ingénierie, architecture, business school, stages, PFE. "
        "فما، برشا، كيفاش، قداش، نحب نسجل، concours, dossier, relevé de notes, bac."
    ),
    "ar": (
        "منصة SmartCampus للتوجيه والتسجيل في مؤسسات IIT و ISB و ISA بمجمع NAU الأكاديمي في صفاقس. "
        "شروط القبول، التخصصات، الإجازة، الماجستير، الهندسة، الهندسة المعمارية، إدارة الأعمال، "
        "فترات التدريب ومشاريع التخرج PFE."
    ),
    "fr": (
        "SmartCampus orientation universitaire NAU Sfax pour les écoles IIT, ISB et ISA. "
        "Admissions, inscription, filières, licence, mastère, cycle ingénieur, architecture, "
        "business school, stages et projets de fin d'études PFE."
    ),
    "auto": (
        "SmartCampus orientation NAU Sfax (IIT, ISB, ISA). Inscription, licence, mastère, "
        "ingénierie, architecture, business, stages/PFE. "
        "فما، برشا، كيفاش، شنوة، قداش، نحب نسجل."
    ),
}

# Mock transcripts when WHISPER_PROVIDER=mock or external API key is unset (offline/test fallback)
MOCK_VOICE_TRANSCRIPTS: dict[VoiceNoteMode, str] = {
    "derja": (
        "عسلامة، نحب نسجل في مرحلة تكوين المهندسين في IIT وفما برشا اختصاصات "
        "كيفاش نختار وبقداش التسجيل؟"
    ),
    "ar": (
        "مرحبا، أود الاستفسار عن شروط القبول والتسجيل في ماجستير إدارة الأعمال "
        "في ISB ومشاريع التخرج PFE."
    ),
    "fr": (
        "Bonjour, je souhaite me renseigner sur les filières d'ingénierie à l'IIT "
        "et d'architecture à l'ISA, ainsi que les stages et modalités d'admission."
    ),
    "auto": (
        "3aslema! Nheb na3ref kifech nsajel fi l'IIT w l'ISB w chnowa les filières "
        "d'ingénierie w architecture disponibles."
    ),
}


def validate_audio_upload(
    filename: str | None,
    content_type: str | None,
    file_bytes: bytes,
) -> None:
    """Validate file presence, format/MIME type, and size constraints."""
    if not file_bytes or len(file_bytes) == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Fichier audio manquant ou vide. Veuillez enregistrer un message vocal.",
        )

    if len(file_bytes) > MAX_AUDIO_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                f"Le fichier audio ({len(file_bytes) / (1024 * 1024):.1f} Mo) "
                f"dépasse la taille maximale autorisée de 25 Mo."
            ),
        )

    # Check extension
    ext = ""
    if filename and "." in filename:
        ext = filename.rsplit(".", 1)[-1].lower().strip()

    # Normalize mime type (strip charset/codec params like audio/webm;codecs=opus)
    base_mime = ""
    if content_type:
        base_mime = content_type.split(";")[0].lower().strip()

    is_ext_valid = ext in ALLOWED_AUDIO_EXTENSIONS
    is_mime_valid = base_mime in ALLOWED_AUDIO_MIME_TYPES

    if not is_ext_valid and not is_mime_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Format audio non supporté ('{base_mime or ext}'). "
                f"Formats acceptés : webm, mp4, m4a, mp3, wav, ogg."
            ),
        )


def build_whisper_prompt(mode: VoiceNoteMode, campus_scope: CampusScope) -> tuple[str, str | None]:
    """Map mode and campus_scope to Whisper prompt and language parameter.

    - auto: omit language parameter (allows French/Derja/Arabic code-switching)
    - derja: language='ar' with Tunisian Derja + French academic prompt
    - ar: language='ar' with Modern Standard Arabic academic prompt
    - fr: language='fr' with French academic prompt
    """
    base_prompt = WHISPER_PROMPTS.get(mode, WHISPER_PROMPTS["auto"])
    if campus_scope != "all":
        base_prompt += f" Focus école : {campus_scope}."

    language: str | None = None
    if mode == "derja":
        language = "ar"
    elif mode == "ar":
        language = "ar"
    elif mode == "fr":
        language = "fr"
    else:  # auto
        language = None

    return base_prompt, language


async def transcribe_audio(
    file: UploadFile,
    mode: VoiceNoteMode = "auto",
    campus_scope: CampusScope = "all",
) -> VoiceNoteTranscribeResponse:
    """Execute audio transcription via Whisper API with domain prompts and review step."""
    file_bytes = await file.read(MAX_AUDIO_SIZE_BYTES + 1)
    validate_audio_upload(file.filename, file.content_type, file_bytes)

    transcript_id = f"vn-{uuid4()}"
    prompt, language = build_whisper_prompt(mode, campus_scope)

    provider = settings.WHISPER_PROVIDER.lower().strip()
    api_key = settings.effective_whisper_api_key
    use_mock = provider == "mock" or (provider != "local" and not api_key)
    if use_mock:
        logger.warning(
            "Whisper STT running in mock mode (provider='%s', key_set=%s) for mode='%s'.",
            provider,
            bool(api_key),
            mode,
        )
        mock_text = MOCK_VOICE_TRANSCRIPTS.get(mode, MOCK_VOICE_TRANSCRIPTS["auto"])
        if campus_scope != "all" and campus_scope not in mock_text:
            mock_text += f" (Campus {campus_scope})"
        return VoiceNoteTranscribeResponse(
            transcript_id=transcript_id,
            transcript=mock_text,
            mode=mode,
            campus_scope=campus_scope,
            requires_review=True,
            audio_filename=file.filename,
        )

    # Prepare multipart request to Whisper STT API (keyless when WHISPER_PROVIDER=local)
    mime_type = file.content_type or "audio/webm"
    filename = file.filename or "audio.webm"
    form_data: dict[str, str] = {
        "model": settings.WHISPER_MODEL,
        "prompt": prompt,
        "response_format": "json",
    }
    if language:
        form_data["language"] = language

    whisper_url = f"{settings.effective_whisper_base_url}/audio/transcriptions"
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        async with httpx.AsyncClient(timeout=settings.WHISPER_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                whisper_url,
                headers=headers,
                data=form_data,
                files={"file": (filename, file_bytes, mime_type)},
            )
    except httpx.TimeoutException as exc:
        logger.error("Whisper STT API timeout after %ss.", settings.WHISPER_TIMEOUT_SECONDS)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Le service de transcription Whisper a expiré. Veuillez réessayer.",
        ) from exc
    except httpx.RequestError as exc:
        logger.error("Network error while calling Whisper STT API: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Erreur de connexion réseau au service de transcription Whisper.",
        ) from exc

    if resp.status_code != 200:
        logger.error(
            "Whisper STT API returned status %s: %s",
            resp.status_code,
            resp.text[:200],
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=(
                f"Erreur du service de transcription audio Whisper (code {resp.status_code}). "
                "Veuillez réessayer ultérieurement."
            ),
        )

    try:
        data = resp.json()
        transcript = str(data.get("text", "")).strip()
    except Exception as exc:
        logger.error("Failed to parse Whisper STT response: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Réponse invalide reçue du service de transcription Whisper.",
        ) from exc

    if not transcript:
        transcript = "(Aucune parole détectée dans l'enregistrement)"

    return VoiceNoteTranscribeResponse(
        transcript_id=transcript_id,
        transcript=transcript,
        mode=mode,
        campus_scope=campus_scope,
        requires_review=True,
        audio_filename=file.filename,
    )


async def process_voice_transcript_to_rag(
    *,
    transcript_id: str,
    final_transcript: str,
    mode: VoiceNoteMode = "auto",
    campus_scope: CampusScope = "all",
    session_id: str | None = None,
    candidate_id: str | None = None,
    account_id: str | None = None,
    is_authenticated: bool = False,
    actor_role: str = "guest",
    school_scope: str | None = None,
    db: AsyncSession | None = None,
    top_k: int = 5,
) -> VoiceNoteProcessResponse:
    """Connect a verified voice transcript end-to-end with SA-96 + SA-61 RAG + VISION (Bonus-S2-4).

    1. Runs SA-96 Arabizi/Derja bilingual query expansion (preserving the student's original
       dialect register for VISION's response).
    2. Queries SA-61 Hybrid RAG (`search_knowledge_base`) for top-k official NAU passages
       when the turn is not a pure conversational greeting/closing/gratitude or blocked trap.
    3. Passes retrieved `context_chunks` + `session_id` into `generate_chat_reply()` so
       Redis conversational memory (`SA-37`) is preserved seamlessly across voice & text turns.
    4. Returns the verified transcript, RAG-cited VISION reply, `citations`, `crag_status`,
       `has_grounding`, `rolling_summary`, `history_turn_count`, and `normalized_query`.
    """
    from app.services import llm_service as chat_svc
    from app.services import rag_qa_service, rag_retrieval_service
    from app.services.arabizi_normalizer import expand_dialect_query_for_rag
    from app.services.guardrail_service import check_input_guardrail
    from app.services.vision_supervisor import _infer_explicit_school_scope

    cleaned_transcript = final_transcript.strip()
    effective_scope = _infer_explicit_school_scope(cleaned_transcript, campus_scope)

    dialect_expansion = expand_dialect_query_for_rag(cleaned_transcript)
    normalized_query: str | None = (
        dialect_expansion.expanded_bilingual_query
        if dialect_expansion.is_dialect_expanded
        else None
    )

    retrieved_chunks: list[dict[str, Any]] | None = None
    pre_rag_crag_status: CragStatus | None = None
    pre_rag_has_grounding: bool | None = None

    language_hint = mode if mode in {"fr", "derja"} else "auto"
    lang_code, dialect = chat_svc.detect_dialect(cleaned_transcript, language_hint=language_hint)
    is_social_turn = chat_svc.is_no_rag_conversational_turn(cleaned_transcript)
    input_guard = check_input_guardrail(
        cleaned_transcript,
        lang_code=lang_code,
        dialect=dialect,
    )

    if db is not None and not is_social_turn and not input_guard.is_blocked:
        try:
            rag_res = await rag_retrieval_service.search_knowledge_base(
                db,
                query=cleaned_transcript,
                campus_scope=effective_scope,
                top_k=top_k,
            )
            sufficient = (
                bool(rag_res.hits)
                and rag_res.crag_status != "NO_MATCH"
                and rag_qa_service.has_sufficient_concept_grounding(cleaned_transcript, rag_res)
            )
            if sufficient:
                retrieved_chunks = rag_res.to_chat_context_chunks()
                pre_rag_crag_status = rag_res.crag_status
                pre_rag_has_grounding = rag_res.has_grounding
        except Exception as exc:
            logger.warning("Voice-to-RAG pre-retrieval skipped/failed: %s", exc)

    chat_payload = ChatMessageRequest(
        message=cleaned_transcript,
        language_hint=mode if mode in {"fr", "derja"} else "auto",
        session_id=session_id,
        isVoice=True,
        campus_scope=effective_scope,
        context_chunks=retrieved_chunks,
    )

    chat_reply = await chat_svc.generate_chat_reply(
        chat_payload,
        session_id=session_id,
        candidate_id=candidate_id,
        account_id=account_id,
        is_authenticated=is_authenticated,
        actor_role=actor_role,
        school_scope=school_scope,
        db=db,
    )

    final_crag_status = (
        chat_reply.crag_status if chat_reply.crag_status is not None else pre_rag_crag_status
    )
    final_has_grounding = (
        chat_reply.has_grounding
        if chat_reply.has_grounding is not None
        else pre_rag_has_grounding
    )

    reply_text = chat_reply.reply_text
    if final_crag_status == "LOW_CONFIDENCE" and chat_reply.crag_status is None:
        disclaimer = rag_qa_service.build_low_confidence_disclaimer(
            chat_reply.detected_language,
            chat_reply.detectedDialect,
        )
        if disclaimer not in reply_text:
            reply_text = f"{reply_text.rstrip()}\n\n{disclaimer}"

    return VoiceNoteProcessResponse(
        transcript_id=transcript_id,
        campus_scope=campus_scope,
        mode=mode,
        final_transcript=cleaned_transcript,
        session_id=chat_reply.session_id,
        sessionId=chat_reply.sessionId,
        reply_text=reply_text,
        reply=reply_text,
        sub_agent=chat_reply.sub_agent,
        subAgent=chat_reply.subAgent,
        detected_language=chat_reply.detected_language,
        detectedDialect=chat_reply.detectedDialect,
        intent=chat_reply.intent,
        citations=[c.model_dump() for c in chat_reply.citations],
        suggested_actions=chat_reply.suggested_actions,
        actionPrompt=chat_reply.actionPrompt,
        provider=chat_reply.provider,
        model_used=chat_reply.model_used,
        latency_ms=chat_reply.latency_ms,
        used_fallback=chat_reply.used_fallback,
        comprehension_confidence=chat_reply.comprehension_confidence,
        needs_reformulation=chat_reply.needs_reformulation,
        reformulation_prompt=chat_reply.reformulation_prompt,
        guardrail_triggered=chat_reply.guardrail_triggered,
        guardrail_action=chat_reply.guardrail_action,
        actor_stage=chat_reply.actor_stage,
        candidate_status=chat_reply.candidate_status,
        crag_status=final_crag_status,
        has_grounding=final_has_grounding,
        rolling_summary=chat_reply.rolling_summary,
        history_turn_count=chat_reply.history_turn_count,
        normalized_query=normalized_query,
    )


async def process_audio_to_rag(
    *,
    file: UploadFile,
    mode: VoiceNoteMode = "auto",
    campus_scope: CampusScope = "all",
    session_id: str | None = None,
    candidate_id: str | None = None,
    account_id: str | None = None,
    is_authenticated: bool = False,
    actor_role: str = "guest",
    school_scope: str | None = None,
    db: AsyncSession | None = None,
    top_k: int = 5,
) -> VoiceNoteProcessResponse:
    """Single-call Voice -> Whisper STT -> SA-96/SA-61 RAG -> Cited VISION reply (Bonus-S2-4)."""
    transcription = await transcribe_audio(
        file=file,
        mode=mode,
        campus_scope=campus_scope,
    )
    return await process_voice_transcript_to_rag(
        transcript_id=transcription.transcript_id,
        final_transcript=transcription.transcript,
        mode=mode,
        campus_scope=campus_scope,
        session_id=session_id,
        candidate_id=candidate_id,
        account_id=account_id,
        is_authenticated=is_authenticated,
        actor_role=actor_role,
        school_scope=school_scope,
        db=db,
        top_k=top_k,
    )
