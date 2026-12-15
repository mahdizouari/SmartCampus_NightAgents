"""Unit tests for Fine-Tune V3 `LLM_FORCE_FRENCH_OUTPUT` policy in `llm_service`."""

from __future__ import annotations

from app.core.config import settings
from app.schemas.chat import ChatMessageRequest
from app.services.llm_service import _build_messages, _expected_register_label


def test_expected_register_label_respects_force_french_flag(monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", False)
    assert "Arabizi" in _expected_register_label("ar-TN-arabizi", "Arabizi")

    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", True)
    label = _expected_register_label("ar-TN-arabizi", "Arabizi")
    assert "Clear, formal, professional French ONLY" in label


def test_build_messages_forces_french_directive_on_arabizi_and_greeting(monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", True)
    req = ChatMessageRequest(message="ahla", language_hint="auto")
    msgs = _build_messages(req, "ar-TN-arabizi", "Arabizi", "GREETING")
    sys_prompt = msgs[0]["content"]
    assert "ALWAYS reply ONLY in clear, formal, professional French" in sys_prompt
    assert "CONSIGNE DE TOUR CONVERSATIONNEL — SALUTATION" in sys_prompt
    assert "CONVERSATIONAL TURN — TUNISIAN GREETING" not in sys_prompt


def test_build_messages_preserves_legacy_register_when_disabled(monkeypatch) -> None:
    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", False)
    req = ChatMessageRequest(message="ahla", language_hint="auto")
    msgs = _build_messages(req, "ar-TN-arabizi", "Arabizi", "GREETING")
    sys_prompt = msgs[0]["content"]
    assert "CONVERSATIONAL TURN — TUNISIAN GREETING" in sys_prompt


def test_build_messages_compacts_history_on_rag_turns() -> None:
    long_shortlist = "Voici votre pré-évaluation indicative : " + ("ISB-LIC-MARKETING " * 60)
    history = [
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "resp 1"},
        {"role": "user", "content": "turn 2"},
        {"role": "assistant", "content": "resp 2"},
        {"role": "user", "content": "turn 3"},
        {"role": "assistant", "content": long_shortlist},
    ]
    req = ChatMessageRequest(
        message="frais isa",
        history=history,
        context_chunks=[
            {
                "content": "ISA frais national : 776 DT / 9 mois.",
                "source_document": "https://iit.tn/architecture-2/",
            }
        ],
    )
    msgs = _build_messages(req, "fr", "French", "GENERAL_ORIENTATION")
    # system + max 16 history messages + current user message = 18
    assert len(msgs) <= 18
    assistant_hist = [m["content"] for m in msgs[1:-1] if m["role"] == "assistant"]
    assert assistant_hist and len(assistant_hist[-1]) <= 900
    assert not assistant_hist[-1].endswith("...")

    fee_msgs = _build_messages(req, "fr", "French", "FEE_AND_SCHOLARSHIP_INFO")
    assert len(fee_msgs) == 8


def test_score_response_arabizi_v3_french_output(monkeypatch) -> None:
    from app.services.llm_benchmark_service import score_response

    item = {
        "id": "Q-ARZ-1",
        "language_group": "arabizi",
        "query": "chnouma les parcours fel génie informatique fi IIT sfax?",
        "ground_truth": "IIT Sfax Génie Informatique GLID ARSI SDIA",
    }
    french_reply = (
        "À l'IIT Sfax, le cycle ingénieur en Génie Informatique propose les parcours "
        "GLID, ARSI et SDIA."
    )

    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", True)
    scored_v3 = score_response(item, french_reply)
    assert scored_v3["language_alignment_25"] == 25
    assert scored_v3["total_100"] >= 85

    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", False)
    scored_legacy = score_response(item, french_reply)
    assert scored_legacy["language_alignment_25"] == 0


def test_arabizi_moyenne_mte3i_updates_stale_average():
    """'moyenne mte3i 12' must parse average=12.0 and overwrite stale 15.0."""
    from app.services.orientation_journey_service import extract_profile_facts_from_message

    fresh, fresh_newly = extract_profile_facts_from_message("moyenne mte3i 12")
    assert fresh["declared_overall_avg"] == 12.0
    assert "average" in fresh_newly

    updated, newly = extract_profile_facts_from_message(
        "moyenne mte3i 12",
        existing_facts={"bac_section": "MATH", "declared_overall_avg": 15.0},
    )
    assert updated["declared_overall_avg"] == 12.0
    assert "average" in newly


def test_cross_lingual_rag_expansion_maps_info_and_architecture():
    """Arabic and Arabizi academic phrases expand to exact French track keywords."""
    from app.services.arabizi_normalizer import expand_dialect_query_for_rag

    ar_res = expand_dialect_query_for_rag("شنوما شروط القبول في الهندسة الإعلامية")
    assert ar_res.is_dialect_expanded is True
    assert "Génie Informatique" in ar_res.expanded_bilingual_query

    arz_res = expand_dialect_query_for_rag("bac math w nheb nagra genie info")
    assert arz_res.is_dialect_expanded is True
    assert "Génie Informatique" in arz_res.expanded_bilingual_query

    arch_res = expand_dialect_query_for_rag("الهندسة المعمارية")
    assert arch_res.is_dialect_expanded is True
    assert "Architecture" in arch_res.expanded_bilingual_query


def test_chat_stream_endpoint_emits_token_and_done_events(monkeypatch):
    """POST /api/v1/chat/stream returns SSE token + done events."""
    import json

    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "LLM_PROVIDER", "mock")
    monkeypatch.setattr(settings, "LLM_FALLBACK_TO_MOCK", True)

    with TestClient(app) as client:
        with client.stream(
            "POST",
            "/api/v1/chat/stream",
            json={"message": "Bonjour, quelles sont les filières à l'IIT ?"},
        ) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers.get("content-type", "")
            events = []
            for line in resp.iter_lines():
                if line.startswith("data:"):
                    events.append(json.loads(line[5:].strip()))

    assert any(e.get("type") == "token" and e.get("content") for e in events)
    done_events = [e for e in events if e.get("type") == "done"]
    assert len(done_events) == 1
    assert done_events[0]["payload"]["reply"]


def test_low_confidence_disclaimer_forced_french(monkeypatch):
    """Mola7dha Arabizi disclaimer must never leak when LLM_FORCE_FRENCH_OUTPUT=True."""
    from app.core.config import settings
    from app.services.rag_qa_service import build_low_confidence_disclaimer

    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", True)
    msg = build_low_confidence_disclaimer("ar-TN-arabizi", "Arabizi")
    assert "Mola7dha" not in msg
    assert "Remarque" in msg


def test_whole_sentence_arabizi_lexicon_and_correction_prompts(monkeypatch):
    """Arabizi conversational tokens translate cleanly and user corrections reset RAG history."""
    from app.core.config import settings
    from app.schemas.chat import ChatMessageRequest
    from app.services.arabizi_normalizer import normalize_arabizi_to_french
    from app.services.llm_service import _build_messages

    norm = normalize_arabizi_to_french("behi esma3ni famechi cycle ing f isb?")
    lowered = norm.normalized_french.lower()
    assert "écoutez-moi" in lowered
    assert "y a-t-il" in lowered
    assert "cycle ingénieur" in lowered
    assert "isb" in lowered

    monkeypatch.setattr(settings, "LLM_FORCE_FRENCH_OUTPUT", True)
    req = ChatMessageRequest(
        message="non, tu te trompes c'est faux, tu as oublié des filières",
        history=[
            {"role": "user", "content": "chfama f iit?"},
            {"role": "assistant", "content": "Ancienne réponse répétitive à ne pas copier."},
        ],
        context_chunks=[
            {
                "content": "Formations IIT: GLID, ARSI, SDIA, Génie Civil, Génie Mécanique.",
                "source_document": "Catalogue officiel NAU (IIT)",
            }
        ],
    )
    msgs = _build_messages(req, "fr", "French", "INQUIRE_PROGRAMS")
    sys_msg = msgs[0]["content"]
    assert "[CORRECTION UTILISATEUR DÉTECTÉE]" in sys_msg
    assert "Ancienne réponse répétitive" not in " ".join(m["content"] for m in msgs[1:-1])
