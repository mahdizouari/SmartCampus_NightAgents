"""Unit and integration tests for Whisper voice-notes transcription and review pipeline."""

import io
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.core.config import settings
from app.services.whisper_service import (
    MAX_AUDIO_SIZE_BYTES,
    build_whisper_prompt,
    validate_audio_upload,
)

# =============================================================================
# 1. Validation & Prompt Building Tests
# =============================================================================


def test_validate_audio_empty():
    with pytest.raises(HTTPException) as exc_info:
        validate_audio_upload("test.webm", "audio/webm", b"")
    assert exc_info.value.status_code == 400


def test_validate_audio_oversize():
    big_bytes = b"x" * (MAX_AUDIO_SIZE_BYTES + 10)
    with pytest.raises(HTTPException) as exc_info:
        validate_audio_upload("test.mp3", "audio/mpeg", big_bytes)
    assert exc_info.value.status_code == 413


def test_validate_audio_unsupported_format():
    with pytest.raises(HTTPException) as exc_info:
        validate_audio_upload("test.exe", "application/x-msdownload", b"RIFF1234")
    assert exc_info.value.status_code == 400
    assert "Format audio non supporté" in exc_info.value.detail


def test_validate_audio_valid_formats():
    valid_samples = [
        ("note.webm", "audio/webm"),
        ("note.mp4", "audio/mp4"),
        ("note.m4a", "audio/x-m4a"),
        ("note.mp3", "audio/mpeg"),
        ("note.wav", "audio/wav"),
        ("note.ogg", "audio/ogg"),
    ]
    for fname, mime in valid_samples:
        # Should not raise
        validate_audio_upload(fname, mime, b"fake audio content")


def test_build_whisper_prompt_modes():
    # Auto mode: omit language
    prompt_auto, lang_auto = build_whisper_prompt("auto", "all")
    assert lang_auto is None
    assert "SmartCampus" in prompt_auto
    assert "IIT" in prompt_auto
    assert "ISB" in prompt_auto
    assert "ISA" in prompt_auto

    # Derja mode: language="ar"
    prompt_derja, lang_derja = build_whisper_prompt("derja", "IIT")
    assert lang_derja == "ar"
    assert "فما" in prompt_derja
    assert "Focus école : IIT" in prompt_derja

    # Arabic mode: language="ar"
    prompt_ar, lang_ar = build_whisper_prompt("ar", "ISB")
    assert lang_ar == "ar"
    assert "توجيه" in prompt_ar
    assert "Focus école : ISB" in prompt_ar

    # French mode: language="fr"
    prompt_fr, lang_fr = build_whisper_prompt("fr", "ISA")
    assert lang_fr == "fr"
    assert "orientation universitaire" in prompt_fr
    assert "Focus école : ISA" in prompt_fr


# =============================================================================
# 2. Endpoint Tests: /api/v1/voice-notes/transcribe
# =============================================================================


def test_transcribe_endpoint_dev_mock(client):
    """Test voice note transcription returns review card payload without calling LLM."""
    fake_audio = io.BytesIO(b"RIFF dummy wav audio data 1234567890")
    files = {"audio": ("sample.wav", fake_audio, "audio/wav")}
    data = {"mode": "auto", "campus_scope": "IIT"}

    response = client.post("/api/v1/voice-notes/transcribe", files=files, data=data)
    assert response.status_code == 200
    res_data = response.json()

    assert "transcript_id" in res_data
    assert res_data["transcript_id"].startswith("vn-")
    assert "transcript" in res_data
    assert len(res_data["transcript"]) > 0
    assert res_data["mode"] == "auto"
    assert res_data["campus_scope"] == "IIT"
    assert res_data["requires_review"] is True
    # Crucial: verify that LLM was not run in transcribe step (no reply or agent fields)
    assert "reply" not in res_data
    assert "reply_text" not in res_data


def test_transcribe_endpoint_invalid_file(client):
    files = {"audio": ("bad.txt", io.BytesIO(b"hello world"), "text/plain")}
    response = client.post("/api/v1/voice-notes/transcribe", files=files)
    assert response.status_code == 400


def test_transcribe_with_mocked_openai_api(client, monkeypatch):
    """Test Whisper STT API integration when API key is configured."""
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-key-12345")

    mock_resp = AsyncMock()
    mock_resp.status_code = 200
    mock_resp.json = lambda: {
        "text": "3aslema, nheb na3ref kifech nsajel fi l'IIT w chnowa les filières d'ingénierie."
    }

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_resp

        fake_audio = io.BytesIO(b"OGG dummy audio bytes")
        files = {"audio": ("recording.ogg", fake_audio, "audio/ogg")}
        data = {"mode": "derja", "campus_scope": "IIT"}

        response = client.post("/api/v1/voice-notes/transcribe", files=files, data=data)
        assert response.status_code == 200
        res_data = response.json()

        expected_text = (
            "3aslema, nheb na3ref kifech nsajel fi l'IIT w chnowa les filières d'ingénierie."
        )
        assert res_data["transcript"] == expected_text
        assert res_data["mode"] == "derja"
        assert res_data["campus_scope"] == "IIT"
        assert res_data["requires_review"] is True

        # Verify that Whisper API was called with proper headers and data
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        assert kwargs["headers"]["Authorization"] == "Bearer sk-test-key-12345"
        assert kwargs["data"]["model"] == settings.WHISPER_MODEL
        assert kwargs["data"]["language"] == "ar"


def test_transcribe_openai_api_error_handling(client, monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-key-12345")

    mock_resp = AsyncMock()
    mock_resp.status_code = 401
    mock_resp.text = '{"error": {"message": "Invalid API key"}}'

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post:
        mock_post.return_value = mock_resp

        files = {"audio": ("recording.webm", io.BytesIO(b"webm bytes"), "audio/webm")}
        response = client.post("/api/v1/voice-notes/transcribe", files=files)
        assert response.status_code == 502
        assert "Whisper" in response.json()["detail"]


# =============================================================================
# 3. Endpoint Tests: /api/v1/voice-notes/process
# =============================================================================


def test_process_endpoint_success(client):
    """Test user-confirmed transcript is routed into SmartCampus agent/LLM pipeline."""
    payload = {
        "transcript_id": "vn-12345",
        "final_transcript": "Quelles sont les filières d'ingénierie informatique à l'IIT ?",
        "campus_scope": "IIT",
        "mode": "fr",
        "session_id": "session-test-01",
    }

    response = client.post("/api/v1/voice-notes/process", json=payload)
    assert response.status_code == 200
    res_data = response.json()

    assert res_data["transcript_id"] == "vn-12345"
    assert res_data["campus_scope"] == "IIT"
    assert res_data["mode"] == "fr"
    assert res_data["final_transcript"] == payload["final_transcript"]
    assert "reply" in res_data
    assert "subAgent" in res_data
    assert len(res_data["reply"]) > 0
    assert res_data["detectedDialect"] == "French"


def test_process_endpoint_derja_arabizi(client):
    payload = {
        "transcript_id": "vn-derja-1",
        "final_transcript": "3aslema, nheb na3ref kifech nsajel fi l'ISB w chnowa les licences ?",
        "campus_scope": "ISB",
        "mode": "derja",
    }
    response = client.post("/api/v1/voice-notes/process", json=payload)
    assert response.status_code == 200
    res_data = response.json()
    assert res_data["detectedDialect"] in {"Arabizi", "Tunisian_Derja"}
    assert len(res_data["reply"]) > 0


def test_process_endpoint_empty_transcript(client):
    """Ensure non-empty final_transcript validation is enforced."""
    payload = {
        "transcript_id": "vn-empty",
        "final_transcript": "   ",
        "campus_scope": "all",
    }
    response = client.post("/api/v1/voice-notes/process", json=payload)
    assert response.status_code == 422


# =============================================================================
# 4. Settings & Provider Config Alignment Tests
# =============================================================================


def test_whisper_settings_inheritance(monkeypatch):
    """Whisper inherits LLM_BASE_URL (Groq) and LLM_API_KEY when STT settings are empty."""
    monkeypatch.setattr(settings, "WHISPER_BASE_URL", "")
    monkeypatch.setattr(settings, "WHISPER_API_KEY", "")
    monkeypatch.setattr(settings, "STT_API_KEY", "")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setattr(settings, "LLM_API_KEY", "gsk_groq_shared_key_123")

    assert settings.WHISPER_MODEL == "whisper-large-v3"
    assert settings.effective_whisper_base_url == "https://api.groq.com/openai/v1"
    assert settings.effective_whisper_api_key == "gsk_groq_shared_key_123"

    # OpenAI override via .env
    monkeypatch.setattr(settings, "WHISPER_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-openai-key-456")
    monkeypatch.setattr(settings, "WHISPER_MODEL", "whisper-1")

    assert settings.WHISPER_MODEL == "whisper-1"
    assert settings.effective_whisper_base_url == "https://api.openai.com/v1"
    assert settings.effective_whisper_api_key == "sk-openai-key-456"


# =============================================================================
# 5. Bonus-S2-4: End-to-End Voice-to-RAG & Multi-Turn Memory Tests
# =============================================================================


def _make_grounded_rag_response(query: str, campus_scope: str = "IIT"):
    from uuid import uuid4

    from app.services.rag_retrieval_service import HybridSearchHit, HybridSearchResponse

    passage = (
        "L'IIT Sfax propose le Cycle Ingénieur en Génie Logiciel (GLID), "
        "Data Science et IA (SDIA), et Génie Civil."
    )
    hit = HybridSearchHit(
        chunk_id=uuid4(),
        document_id=uuid4(),
        version_id=uuid4(),
        document_code="IIT-WEB-FILIERES-INGENIEUR",
        document_title="Filières d'Ingénieur à Sfax | Formations IIT",
        source_document="Filières d'Ingénieur à Sfax | Formations IIT",
        school_code="iit",
        category="programme",
        chunk_index=0,
        section_ref="Filières Ingénieur",
        page_number=2,
        snippet=passage,
        content=passage,
        score=0.91,
        rrf_score=0.91,
        dense_score=0.89,
        lexical_score=0.88,
        final_score=0.91,
    )
    return HybridSearchResponse(
        query=query,
        normalized_query=query,
        campus_scope=campus_scope,
        crag_status="GROUNDED",
        has_grounding=True,
        top_score=0.91,
        dense_weight=0.55,
        lexical_weight=0.45,
        rrf_k=60,
        hits=[hit],
    )


def test_process_multipart_audio_end_to_end_voice_to_rag(client, monkeypatch):
    """Bonus-S2-4: Single-call multipart audio -> Whisper -> SA-96 -> SA-61 RAG -> Cited VISION."""
    monkeypatch.setattr(settings, "WHISPER_PROVIDER", "openai_compatible")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "sk-test-whisper")
    monkeypatch.setattr(settings, "LLM_PROVIDER", "ollama")

    transcript_text = "3aslema, chnowa les filières d'ingénieur fi l'IIT ?"
    rag_response = _make_grounded_rag_response(transcript_text, campus_scope="IIT")

    mock_whisper_resp = AsyncMock()
    mock_whisper_resp.status_code = 200
    mock_whisper_resp.json = lambda: {"text": transcript_text}

    with (
        patch("httpx.AsyncClient.post", new=AsyncMock(return_value=mock_whisper_resp)),
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(return_value=rag_response),
        ) as rag_mock,
        patch(
            "app.services.llm_service._call_openai_compatible_api",
            new=AsyncMock(
                return_value=(
                    "Hasb [Source 1], l'IIT Sfax t9adem GLID, SDIA w Génie Civil.",
                    "smartcampus-aya-v2",
                )
            ),
        ),
    ):
        response = client.post(
            "/api/v1/voice-notes/process",
            files={"audio": ("question.webm", io.BytesIO(b"WEBM audio bytes"), "audio/webm")},
            data={
                "mode": "auto",
                "campus_scope": "IIT",
                "session_id": "voice-rag-e2e-01",
            },
        )

    assert response.status_code == 200
    data = response.json()
    rag_mock.assert_awaited_once()
    assert data["transcript_id"].startswith("vn-")
    assert data["final_transcript"] == transcript_text
    assert data["session_id"] == "voice-rag-e2e-01"
    assert data["crag_status"] == "GROUNDED"
    assert data["has_grounding"] is True
    assert len(data["citations"]) == 1
    assert data["citations"][0]["school_code"] == "iit"
    assert data["citations"][0]["page_number"] == 2
    assert data["rolling_summary"] is not None
    assert data["normalized_query"] is not None
    assert "[Source 1]" in data["reply_text"]


def test_process_json_reviewed_transcript_returns_rag_citations_and_summary(client, monkeypatch):
    """2-step reviewed transcript flow returns citations, crag_status, and rolling_summary."""
    monkeypatch.setattr(settings, "LLM_PROVIDER", "ollama")
    transcript_text = "شنوة اختصاصات الهندسة في IIT؟"
    rag_response = _make_grounded_rag_response(transcript_text, campus_scope="IIT")

    with (
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(return_value=rag_response),
        ) as rag_mock,
        patch(
            "app.services.llm_service._call_openai_compatible_api",
            new=AsyncMock(
                return_value=(
                    "حسب [Source 1]، في IIT فما GLID و SDIA و Génie Civil.",
                    "smartcampus-aya-v2",
                )
            ),
        ),
    ):
        response = client.post(
            "/api/v1/voice-notes/process",
            json={
                "transcript_id": "vn-json-rag-1",
                "final_transcript": transcript_text,
                "campus_scope": "IIT",
                "mode": "derja",
                "session_id": "voice-json-rag-01",
            },
        )

    assert response.status_code == 200
    data = response.json()
    rag_mock.assert_awaited_once()
    assert data["crag_status"] == "GROUNDED"
    assert data["has_grounding"] is True
    assert len(data["citations"]) == 1
    assert data["rolling_summary"] is not None
    assert data["normalized_query"] is not None
    assert data["detectedDialect"] == "Tunisian_Derja"


def test_voice_and_text_turns_share_session_memory(client, monkeypatch):
    """Multi-turn memory continuity across a voice note turn followed by a text chat turn."""
    monkeypatch.setattr(settings, "LLM_PROVIDER", "ollama")
    monkeypatch.setattr(settings, "WHISPER_PROVIDER", "mock")

    shared_session = "voice-text-memory-shared-01"
    rag_response = _make_grounded_rag_response("filières ingénieur IIT", campus_scope="IIT")

    with (
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(return_value=rag_response),
        ),
        patch(
            "app.services.llm_service._call_openai_compatible_api",
            new=AsyncMock(
                return_value=(
                    "Selon [Source 1], l'IIT propose GLID et SDIA.",
                    "smartcampus-aya-v2",
                )
            ),
        ),
    ):
        voice_resp = client.post(
            "/api/v1/voice-notes/process",
            files={"audio": ("turn1.wav", io.BytesIO(b"RIFF voice turn 1"), "audio/wav")},
            data={"mode": "fr", "campus_scope": "IIT", "session_id": shared_session},
        )
        assert voice_resp.status_code == 200
        voice_data = voice_resp.json()
        assert voice_data["session_id"] == shared_session
        assert voice_data["rolling_summary"] is not None

        text_resp = client.post(
            "/api/v1/chat/message",
            json={
                "message": "Et quelle est la durée de GLID ?",
                "campus_scope": "IIT",
                "session_id": shared_session,
            },
        )
        assert text_resp.status_code == 200
        text_data = text_resp.json()
        assert text_data["session_id"] == shared_session
        assert text_data["rolling_summary"] is not None


def test_process_voice_conversational_closing_skips_rag(client, monkeypatch):
    """Pure social closing via voice ('merci') skips RAG retrieval cleanly."""
    monkeypatch.setattr(settings, "LLM_PROVIDER", "ollama")
    rag_spy = AsyncMock()
    with (
        patch("app.services.rag_retrieval_service.search_knowledge_base", new=rag_spy),
        patch(
            "app.services.llm_service._call_openai_compatible_api",
            new=AsyncMock(
                return_value=("Avec plaisir ! N'hésitez pas si besoin.", "smartcampus-aya-v2")
            ),
        ),
    ):
        resp = client.post(
            "/api/v1/voice-notes/process",
            json={
                "transcript_id": "vn-merci-1",
                "final_transcript": "merci",
                "campus_scope": "all",
                "mode": "fr",
            },
        )
    assert resp.status_code == 200
    data = resp.json()
    rag_spy.assert_not_awaited()
    assert data["crag_status"] is None
    assert data["citations"] == []


def test_process_multipart_validation_and_authenticated_anti_idor(client, monkeypatch):
    """Validate multipart errors and JWT identity binding on multipart voice processing."""
    from uuid import uuid4

    from app.core.deps import create_access_token

    # Missing audio field -> 422
    bad_resp = client.post(
        "/api/v1/voice-notes/process",
        data={"mode": "fr", "campus_scope": "IIT"},
    )
    assert bad_resp.status_code == 422

    # Invalid mode -> 422
    bad_mode = client.post(
        "/api/v1/voice-notes/process",
        files={"audio": ("note.wav", io.BytesIO(b"RIFF data"), "audio/wav")},
        data={"mode": "es", "campus_scope": "IIT"},
    )
    assert bad_mode.status_code == 422

    # Authenticated candidate stays bound to JWT candidate_id (anti-IDOR)
    monkeypatch.setattr(settings, "WHISPER_PROVIDER", "mock")
    cand_id = str(uuid4())
    token = create_access_token(account_id=str(uuid4()), candidate_id=cand_id, role="student")
    auth_resp = client.post(
        "/api/v1/voice-notes/process",
        headers={"Authorization": f"Bearer {token}"},
        files={"audio": ("note.wav", io.BytesIO(b"RIFF data"), "audio/wav")},
        data={"mode": "fr", "campus_scope": "IIT", "session_id": "spoofed-guest-sid"},
    )
    assert auth_resp.status_code == 200
    assert auth_resp.json()["session_id"] == cand_id


# =============================================================================
# 6. Embedded Local faster-whisper, Hallucination Filter & BDR Alignment Tests
# =============================================================================


def test_voice_notes_health_endpoint(client, monkeypatch):
    """GET /api/v1/voice-notes/health reports embedded faster-whisper readiness."""
    monkeypatch.setattr(settings, "WHISPER_PROVIDER", "local")
    monkeypatch.setattr(settings, "WHISPER_ENGINE", "faster_whisper")
    monkeypatch.setattr(settings, "WHISPER_MODEL", "whisper-large-v3-turbo")

    resp = client.get("/api/v1/voice-notes/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["provider"] == "local"
    assert data["engine"] == "faster_whisper"
    assert data["model"] == "large-v3-turbo"
    assert data["vad_filter"] is True


def test_transcribe_with_embedded_faster_whisper_and_hallucination_cleanup(client, monkeypatch):
    """WHISPER_PROVIDER=local decodes audio via embedded faster-whisper + cleans hallucinations."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.services import whisper_service

    whisper_service.reset_faster_whisper_cache()
    monkeypatch.setattr(settings, "WHISPER_PROVIDER", "local")
    monkeypatch.setattr(settings, "WHISPER_ENGINE", "faster_whisper")
    monkeypatch.setattr(settings, "WHISPER_MODEL", "whisper-large-v3-turbo")
    monkeypatch.setattr(settings, "WHISPER_BASE_URL", "")

    fake_model = MagicMock()
    fake_model.transcribe.return_value = (
        [SimpleNamespace(text="  Bonjour, quel est le tarif GLID à l'IIT ?  ")],
        SimpleNamespace(language="fr", language_probability=0.9821, duration=3.4),
    )
    fake_cls = MagicMock(return_value=fake_model)
    monkeypatch.setattr(whisper_service, "WhisperModel", fake_cls)

    resp = client.post(
        "/api/v1/voice-notes/transcribe",
        files={"audio": ("question.wav", io.BytesIO(b"RIFF data fake audio"), "audio/wav")},
        data={"mode": "auto", "campus_scope": "IIT"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["transcript"] == "Bonjour, quel est le tarif GLID à l'IIT ?"
    assert body["provider"] == "faster_whisper"
    assert body["model_used"] == "large-v3-turbo"
    assert body["detected_language"] == "fr"
    assert body["duration_seconds"] == 3.4
    fake_cls.assert_called_once()
    assert fake_model.transcribe.call_args.kwargs["vad_filter"] is True

    # Silence hallucination watermark gets scrubbed cleanly
    fake_model.transcribe.return_value = (
        [SimpleNamespace(text="Sous-titres réalisés par la communauté d'Amara.org")],
        SimpleNamespace(language="fr", language_probability=0.51, duration=2.0),
    )
    silent_resp = client.post(
        "/api/v1/voice-notes/transcribe",
        files={"audio": ("silence.wav", io.BytesIO(b"RIFF silence data"), "audio/wav")},
        data={"mode": "fr", "campus_scope": "all"},
    )
    assert silent_resp.status_code == 200
    assert silent_resp.json()["transcript"] == "(Aucune parole détectée dans l'enregistrement)"
    whisper_service.reset_faster_whisper_cache()


def test_local_auto_engine_falls_back_from_unreachable_http_to_faster_whisper(
    client, monkeypatch
):
    """When WHISPER_ENGINE=auto and local HTTP :8001 is down, fallback to faster-whisper."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import httpx

    from app.services import whisper_service

    whisper_service.reset_faster_whisper_cache()
    monkeypatch.setattr(settings, "WHISPER_PROVIDER", "local")
    monkeypatch.setattr(settings, "WHISPER_ENGINE", "auto")
    monkeypatch.setattr(settings, "WHISPER_BASE_URL", "http://host.docker.internal:8001/v1")
    monkeypatch.setattr(settings, "WHISPER_MODEL", "whisper-large-v3-turbo")

    fake_model = MagicMock()
    fake_model.transcribe.return_value = (
        [SimpleNamespace(text="3aslema, nheb na3ref les filières.")],
        SimpleNamespace(language="ar", language_probability=0.89, duration=2.5),
    )
    monkeypatch.setattr(whisper_service, "WhisperModel", MagicMock(return_value=fake_model))

    with patch(
        "httpx.AsyncClient.post",
        new=AsyncMock(side_effect=httpx.ConnectError("Connection refused")),
    ):
        resp = client.post(
            "/api/v1/voice-notes/transcribe",
            files={"audio": ("voice.webm", io.BytesIO(b"WEBM dummy bytes"), "audio/webm")},
            data={"mode": "auto", "campus_scope": "IIT"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["provider"] == "faster_whisper"
    assert body["transcript"] == "3aslema, nheb na3ref les filières."
    whisper_service.reset_faster_whisper_cache()


def test_voice_process_skips_eager_bdv_rag_on_bdr_fee_query_when_enabled(client, monkeypatch):
    """When AGENT_BDR_FIRST_ROUTING=True, structured fee voice queries skip BDV pre-RAG."""
    from unittest.mock import MagicMock

    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", True)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)

    with (
        patch(
            "app.services.rag_retrieval_service.search_knowledge_base",
            new=AsyncMock(),
        ) as rag_spy,
        patch(
            "app.services.llm_service.generate_chat_reply",
            new=AsyncMock(
                return_value=MagicMock(
                    session_id="sess-bdr-voice",
                    sessionId="sess-bdr-voice",
                    reply_text="Frais GLID IIT : 778 TND (BDR).",
                    sub_agent="1.2_Librarian",
                    subAgent="1.2_Librarian",
                    detected_language="fr",
                    detectedDialect="French",
                    intent="INQUIRE_PROGRAMS",
                    citations=[],
                    tool_calls=[{"tool_name": "get_program_prerequisites_and_fees_tool"}],
                    suggested_actions=[],
                    actionPrompt=None,
                    provider="mock",
                    model_used="mock",
                    latency_ms=12,
                    used_fallback=False,
                    comprehension_confidence=0.95,
                    needs_reformulation=False,
                    reformulation_prompt=None,
                    guardrail_triggered=False,
                    guardrail_action=None,
                    actor_stage="VISITOR",
                    candidate_status="ANONYMOUS",
                    crag_status=None,
                    has_grounding=None,
                    rolling_summary=None,
                    history_turn_count=1,
                )
            ),
        ),
    ):
        resp = client.post(
            "/api/v1/voice-notes/process",
            json={
                "transcript_id": "vn-bdr-01",
                "final_transcript": "Quel est le prix du cycle ingénieur GLID à l'IIT ?",
                "campus_scope": "IIT",
                "mode": "fr",
            },
        )

    assert resp.status_code == 200
    assert resp.json()["tool_calls"] == [{"tool_name": "get_program_prerequisites_and_fees_tool"}]
    rag_spy.assert_not_awaited()


def test_whisper_prompts_and_english_bdr_bdv_cues(monkeypatch):
    """Whisper prompts cover NAU acronyms and BDR/BDV routing handles English voice queries."""
    from unittest.mock import MagicMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.schemas.agent import ToolExecutionContext
    from app.services.agent_tools_service import (
        AgentToolDispatcher,
        is_regulatory_policy_query,
    )
    from app.services.whisper_service import WHISPER_PROMPTS

    class _FakeDb(AsyncSession):
        def __init__(self) -> None:
            pass

    for mode_key in ("auto", "fr", "derja", "ar"):
        assert "GLID" in WHISPER_PROMPTS[mode_key]
        assert "SDIA" in WHISPER_PROMPTS[mode_key]

    monkeypatch.setattr(settings, "AGENT_BDR_FIRST_ROUTING", True)
    monkeypatch.setattr(settings, "RAG_REGULATORY_ONLY", True)
    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(
        session_id="sess-en",
        campus_scope="IIT",
        db=MagicMock(spec=_FakeDb),
    )
    en_calls = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="What are the engineering programs available at IIT Sfax?",
        intent="INQUIRE_PROGRAMS",
        campus_scope="IIT",
        context=ctx,
    )
    assert [c.tool_name for c in en_calls] == ["list_school_programs_tool"]
    assert is_regulatory_policy_query("What is the internal regulation on exam absences?")
    assert not is_regulatory_policy_query("What are the tuition fees for GLID at IIT?")


def test_normalize_whisper_domain_acronyms_and_hotwords(client, monkeypatch):
    """Phonetic acronym normalization fixes ETA/EET/USB/GLIDALITY safely and passes hotwords."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.services import whisper_service
    from app.services.agent_tools_service import _extract_requested_degree_level

    normalize = whisper_service.normalize_whisper_domain_acronyms
    assert (
        normalize("So, hello, what are the courses of ETA that offers in engineering?")
        == "So, hello, what are the courses of IIT that offers in engineering?"
    )
    assert (
        normalize("Bonjour, quels sont les frais de l'EET et de l'USB ?")
        == "Bonjour, quels sont les frais de l'IIT et de l'ISB ?"
    )
    assert (
        normalize("عسلامة نحب نسجل في آي آي تي و آي إس بي")
        == "عسلامة نحب نسجل في IIT و ISB"
    )
    assert (
        normalize("Bonjour, quel est le prix du programme GLIDALITY ?")
        == "Bonjour, quel est le prix du programme GLID à l'IIT ?"
    )
    assert (
        normalize("Hello, so what are the courses that offers IIT or ESB and what you recommend?")
        == "Hello, so what are the courses that offers IIT or ISB and what you recommend?"
    )
    assert (
        normalize("نحب نعرف ما هو الفرق بين ليتي و ليزا و ليزبا")
        == "نحب نعرف ما هو الفرق بين IIT و ISA و ISB"
    )
    assert (
        normalize("السلام، نحب نعرف شنو الفرق بين IIT واللياسبي وشنو تنصحني نعمل خيرا")
        == "السلام، نحب نعرف شنو الفرق بين IIT و ISB وشنو تنصحني نعمل خيرا"
    )
    assert (
        normalize("شنو الفرق بين الليتي واللياسبي والليزا؟")
        == "شنو الفرق بين IIT و ISB و ISA؟"
    )
    assert (
        normalize("نحب نسجل بليتي و فليزبا و وليازا")
        == "نحب نسجل ب IIT و ف ISB و و ISA"
    )
    # Normal FR/EN text must remain strictly untouched
    assert (
        normalize("Bonjour, est-ce que it is good et facile ?")
        == "Bonjour, est-ce que it is good et facile ?"
    )
    assert (
        _extract_requested_degree_level("what are the courses of IIT that offers in engineering?")
        == "cycle_ingenieur"
    )

    whisper_service.reset_faster_whisper_cache()
    monkeypatch.setattr(settings, "WHISPER_PROVIDER", "local")
    monkeypatch.setattr(settings, "WHISPER_ENGINE", "faster_whisper")
    monkeypatch.setattr(settings, "WHISPER_MODEL", "whisper-large-v3-turbo")
    monkeypatch.setattr(settings, "WHISPER_BASE_URL", "")

    raw_line = "So, hello, what are the courses of ETA that offers in engineering?"
    fake_model = MagicMock()
    fake_model.transcribe.return_value = (
        [SimpleNamespace(text=raw_line)],
        SimpleNamespace(language="en", language_probability=0.99, duration=4.2),
    )
    monkeypatch.setattr(whisper_service, "WhisperModel", MagicMock(return_value=fake_model))

    resp = client.post(
        "/api/v1/voice-notes/transcribe",
        files={"audio": ("question.wav", io.BytesIO(b"RIFF fake data"), "audio/wav")},
        data={"mode": "auto", "campus_scope": "all"},
    )
    assert resp.status_code == 200
    assert (
        resp.json()["transcript"]
        == "So, hello, what are the courses of IIT that offers in engineering?"
    )
    assert fake_model.transcribe.call_args.kwargs["hotwords"] == (
        whisper_service.WHISPER_DOMAIN_HOTWORDS
    )
    whisper_service.reset_faster_whisper_cache()


def test_real_voice_recordings_normalization_and_bdr_routing():
    """Verify real-voice phonetic normalizations and BDR tool routing across 4 spoken queries."""
    from unittest.mock import MagicMock

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.schemas.agent import ToolExecutionContext
    from app.services.agent_tools_service import AgentToolDispatcher
    from app.services.whisper_service import normalize_whisper_domain_acronyms

    class _FakeDb(AsyncSession):
        def __init__(self) -> None:
            pass

    # Real Whisper raw variants observed across small & large-v3-turbo
    assert (
        normalize_whisper_domain_acronyms("سوف نعرف ما هو LITI تقدم كـDiformation")
        == "سوف نعرف ما هو IIT تقدم كـ des formations"
    )
    assert (
        normalize_whisper_domain_acronyms("عسلامة، نحب نعرف شنوة ليتي تقدم كده فرمسيون.")
        == "عسلامة، نحب نعرف شنوة IIT تقدم كـ des formations."
    )
    assert (
        normalize_whisper_domain_acronyms("Bonjour, je veux avoir les freins de l'ISB.")
        == "Bonjour, je veux avoir les frais de l'ISB."
    )
    # Non-academic French phrase must stay untouched
    assert (
        normalize_whisper_domain_acronyms("Les freins de la voiture sont neufs.")
        == "Les freins de la voiture sont neufs."
    )

    dispatcher = AgentToolDispatcher()
    ctx = ToolExecutionContext(
        session_id="sess-real-voice",
        campus_scope="all",
        db=MagicMock(spec=_FakeDb),
    )

    # m1: Derja + French IIT formations
    c1 = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="عسلامة، نحب نعرف شنوة IIT تقدم كـ des formations.",
        intent="INQUIRE_PROGRAMS",
        campus_scope="all",
        context=ctx,
    )
    assert c1[0].tool_name == "list_school_programs_tool"
    assert c1[0].arguments["school_code"] == "iit"

    # m2: French ISB frais
    c2 = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="Bonjour, je veux avoir les frais de l'ISB.",
        intent="INQUIRE_FEES",
        campus_scope="all",
        context=ctx,
    )
    assert c2[0].tool_name == "list_school_programs_tool"
    assert c2[0].arguments["school_code"] == "isb"

    # m3: English ISA courses
    c3 = dispatcher.select_tools_deterministic(
        sub_agent="1.2_Librarian",
        message="So, hello, can you give me some information about the courses that offer the ISA?",
        intent="INQUIRE_PROGRAMS",
        campus_scope="all",
        context=ctx,
    )
    assert c3[0].tool_name == "list_school_programs_tool"
    assert c3[0].arguments["school_code"] == "isa"

    # m4: Mixed Derja + French multi-school IIT + ISB comparison
    c4 = dispatcher.select_tools_deterministic(
        sub_agent="1.5_Advisor",
        message=(
            "سلامة، نحب نعرف الفرمات التي أفضل دفعة IIT ISB، "
            "ونحب نعرف شنوات فرق بين الفكرة ومازوس."
        ),
        intent="COMPARE_PROGRAMS",
        campus_scope="all",
        context=ctx,
    )
    assert c4[0].tool_name == "list_school_programs_tool"
    assert c4[0].arguments["school_code"] is None
    assert c4[0].arguments["limit"] == 40


def test_derja_specialist_normalization_dual_routing_and_gpu_fallback(client, monkeypatch):
    """Verify Tunisian Derja repairs, dual-model auto language routing, and CUDA->CPU fallback."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.services import whisper_service

    normalize = whisper_service.normalize_whisper_domain_acronyms
    assert (
        normalize("عسلامة نحب نعرف شنوا إلي إي تي تقدم ك ديفورمسيون")
        == "عسلامة نحب نعرف شنوا IIT تقدم كـ des formations"
    )
    assert (
        normalize("السلام بالله نحب نعرف les formations دابريا إيط ISB و إي ي ت إي اسب")
        == "السلام بالله نحب نعرف les formations دابريا IIT ISB و IIT ISB"
    )
    mixed_in = (
        "السلام بالله نحب نعرف les formations qui offre d'après IIT ISB "
        "et aussi نحب نعرف شنوا الفرق بين بين les deux facultés هذوما نزوص"
    )
    mixed_expected = (
        "السلام بالله نحب نعرف les formations qui offre d'après IIT ISB "
        "et aussi نحب نعرف شنوا الفرق بين les deux facultés هذوما الزوز"
    )
    assert normalize(mixed_in) == mixed_expected

    # 1) Dual-model auto routing: AR/Derja triggers WHISPER_DERJA_MODEL with beam=2
    whisper_service.reset_faster_whisper_cache()
    monkeypatch.setattr(settings, "WHISPER_PROVIDER", "local")
    monkeypatch.setattr(settings, "WHISPER_ENGINE", "faster_whisper")
    monkeypatch.setattr(settings, "WHISPER_MODEL", "whisper-small")
    monkeypatch.setattr(
        settings,
        "WHISPER_DERJA_MODEL",
        "TheBiggyBang/whisper-small-tunisian-derja-ct2",
    )
    monkeypatch.setattr(settings, "WHISPER_DEVICE", "cpu")
    monkeypatch.setattr(settings, "WHISPER_BEAM_SIZE", 1)
    monkeypatch.setattr(settings, "WHISPER_DERJA_BEAM_SIZE", 2)
    monkeypatch.setattr(settings, "WHISPER_BASE_URL", "")

    primary_model = MagicMock()
    primary_model.detect_language.return_value = ("ar", 0.84, [("ar", 0.84), ("fr", 0.10)])
    primary_model.transcribe.return_value = (
        [SimpleNamespace(text="Bonjour, je veux avoir les frais de l'ISB.")],
        SimpleNamespace(language="fr", language_probability=0.98, duration=4.0),
    )
    derja_model = MagicMock()
    derja_model.transcribe.return_value = (
        [SimpleNamespace(text="عسلامة نحب نعرف شنوا إلي إي تي تقدم ك ديفورمسيون")],
        SimpleNamespace(language="ar", language_probability=0.99, duration=5.0),
    )

    def _model_factory(name: str, **kwargs):
        if "tunisian-derja" in name:
            return derja_model
        return primary_model

    fake_cls = MagicMock(side_effect=_model_factory)
    monkeypatch.setattr(whisper_service, "WhisperModel", fake_cls)

    ar_resp = client.post(
        "/api/v1/voice-notes/transcribe",
        files={"audio": ("derja.wav", io.BytesIO(b"RIFF fake data"), "audio/wav")},
        data={"mode": "auto", "campus_scope": "all"},
    )
    assert ar_resp.status_code == 200
    ar_body = ar_resp.json()
    assert ar_body["model_used"] == "TheBiggyBang/whisper-small-tunisian-derja-ct2"
    assert ar_body["transcript"] == "عسلامة نحب نعرف شنوا IIT تقدم كـ des formations"
    assert derja_model.transcribe.call_args.kwargs["language"] == "ar"
    assert derja_model.transcribe.call_args.kwargs["beam_size"] == 2

    # French clip skips Derja model cleanly and uses primary_model directly with language="fr"
    derja_model.reset_mock()
    primary_model.detect_language.return_value = ("fr", 0.98, [("fr", 0.98), ("ar", 0.0)])
    fr_resp = client.post(
        "/api/v1/voice-notes/transcribe",
        files={"audio": ("fr.wav", io.BytesIO(b"RIFF fake fr"), "audio/wav")},
        data={"mode": "auto", "campus_scope": "all"},
    )
    assert fr_resp.status_code == 200
    assert fr_resp.json()["model_used"] == "small"
    assert fr_resp.json()["transcript"] == "Bonjour, je veux avoir les frais de l'ISB."
    derja_model.transcribe.assert_not_called()
    assert primary_model.transcribe.call_args.kwargs["language"] == "fr"

    # 2) WHISPER_DEVICE=auto resolves CPU when CUDA unavailable, and falls back on CUDA error
    whisper_service.reset_faster_whisper_cache()
    monkeypatch.setattr(settings, "WHISPER_DEVICE", "auto")
    monkeypatch.setattr(settings, "WHISPER_COMPUTE_TYPE", "int8")
    with patch.object(whisper_service, "_get_cuda_device_count", return_value=0):
        assert whisper_service._resolve_whisper_device_and_compute() == ("cpu", "int8")

    with patch.object(whisper_service, "_get_cuda_device_count", return_value=1):
        assert whisper_service._resolve_whisper_device_and_compute() == ("cuda", "int8_float16")

        def _cuda_oom_then_cpu(name: str, **kwargs):
            if kwargs.get("device") == "cuda":
                raise RuntimeError("CUDA out of memory")
            return primary_model

        monkeypatch.setattr(
            whisper_service,
            "WhisperModel",
            MagicMock(side_effect=_cuda_oom_then_cpu),
        )
        loaded_model, _, actual_device = whisper_service._get_faster_whisper_model_with_device(
            "whisper-small"
        )
        assert loaded_model is primary_model
        assert actual_device == "cpu"
    whisper_service.reset_faster_whisper_cache()





