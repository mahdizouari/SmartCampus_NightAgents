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


