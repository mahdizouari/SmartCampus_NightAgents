"""Tests for conversational turn gating, decoding params, indecisive routing & school scoping."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import settings
from app.models.catalog import Program
from app.schemas.chat import ChatMessageRequest, ChatTurnInput
from app.services import llm_service, rag_qa_service, rag_retrieval_service
from app.services.rag_retrieval_service import HybridSearchResponse
from app.services.vision_supervisor import (
    _infer_explicit_school_scope,
    _load_school_catalog_fallback_chunks,
)


@pytest.mark.parametrize(
    ("text", "expected_kind"),
    [
        ("ok", "acknowledgement"),
        ("Okay!", "acknowledgement"),
        ("d'accord", "acknowledgement"),
        ("behi", "acknowledgement"),
        ("mrgl", "acknowledgement"),
        ("تمام", "acknowledgement"),
        ("واضح", "acknowledgement"),
        ("merci", "gratitude"),
        ("Merci beaucoup!", "gratitude"),
        ("thanks", "gratitude"),
        ("thank you so much", "gratitude"),
        ("yaaychek", "gratitude"),
        ("ya3tik sa7a", "gratitude"),
        ("يعيشك", "gratitude"),
        ("شكرا", "gratitude"),
        ("parfait", "gratitude"),
        ("ok merci", "gratitude"),
        ("behi yaaychek", "gratitude"),
        ("bonjour", "greeting"),
        ("3aslema", "greeting"),
        ("مرحبا", "greeting"),
        # Real academic prompts MUST NOT skip RAG
        ("behy chnoum les formations eli fel isb?", None),
        ("ok mais chnouma les frais mta3 el iit?", None),
        ("merci, sinon kifech el préinscription fel iit?", None),
        ("nheb na9ra fel iit ama mouch 3aref chnou bech na9Ra", None),
    ],
)
def test_classify_conversational_turn(text: str, expected_kind: str | None) -> None:
    assert llm_service.classify_conversational_turn(text) == expected_kind
    assert llm_service.is_no_rag_conversational_turn(text) is (expected_kind is not None)


@pytest.mark.parametrize("text", ["ok", "behi", "yaaychek", "يعيشك", "شكرا", "merci", "thanks"])
def test_conversational_turns_never_trigger_reformulation(text: str) -> None:
    lang_code, _ = llm_service.detect_dialect(text)
    confidence, needs_reformulation = llm_service.assess_comprehension_confidence(
        text,
        lang_code=lang_code,
        intent="GENERAL_ORIENTATION",
    )
    assert confidence >= 0.9
    assert needs_reformulation is False


def test_detect_dialect_preserves_short_english_gratitude_and_tun_registers() -> None:
    assert llm_service.detect_dialect("thanks")[0] == "en"
    assert llm_service.detect_dialect("thank you")[0] == "en"
    assert llm_service.detect_dialect("merci")[0] == "fr"
    assert llm_service.detect_dialect("yaaychek") == ("ar-TN-arabizi", "Arabizi")
    assert llm_service.detect_dialect("يعيشك") == ("ar-TN", "Tunisian_Derja")
    assert llm_service.detect_dialect("kadeh l frais fl isb") == ("ar-TN-arabizi", "Arabizi")
    assert llm_service.detect_dialect("nheb nakra fel isb") == ("ar-TN-arabizi", "Arabizi")
    assert rag_qa_service.is_specific_factual_academic_query("kadeh l frais fl isb") is True


def test_indecisive_arabizi_orientation_routes_to_advisor() -> None:
    intent, sub_agent, _, _ = llm_service.classify_intent_and_subagent(
        "nheb na9ra fel iit ama mouch 3aref chnou bech na9Ra",
        is_authenticated=False,
    )
    assert intent == "TRACK_RECOMMENDATION"
    assert sub_agent == "1.5_Advisor"


def test_build_messages_uses_conversational_directive_and_isolates_prior_history() -> None:
    prior_history = [
        ChatTurnInput(role="user", content="kifech el 9raya fel isb"),
        ChatTurnInput(role="assistant", content="Hasb [Source 1], l'ISB..."),
    ]
    for prompt, expected_marker in (
        ("ok", "ACQUITTEMENT / CLÔTURE"),
        ("merci", "REMERCIEMENT / COMPLIMENT"),
        ("thanks", "CONVERSATIONAL TURN — GRATITUDE / COMPLIMENT"),
        ("yaaychek", "TUNISIAN ARABIZI GRATITUDE"),
    ):
        lang_code, dialect = llm_service.detect_dialect(prompt)
        msgs = llm_service._build_messages(
            ChatMessageRequest(message=prompt, history=prior_history),
            lang_code,
            dialect,
            "GENERAL_ORIENTATION",
            history_turns=prior_history,
        )
        assert expected_marker in msgs[0]["content"]
        assert "Aucun extrait spécifique fourni pour ce tour" not in msgs[0]["content"]
        assert "CONTINUITÉ DE CONVERSATION" in msgs[0]["content"]
        # Social turns preserve up to 6 prior turns (system + 2 prior turns + current message)
        assert len(msgs) == 4
        assert msgs[-1] == {"role": "user", "content": prompt}


def test_infer_explicit_school_scope() -> None:
    assert _infer_explicit_school_scope("kifech el 9raya fel isb", "all") == "ISB"
    assert _infer_explicit_school_scope("no9sod isb", "all") == "ISB"
    # ISA official docs (architecture-2.md) are stored under school='iit', so ISA stays 'all'
    assert _infer_explicit_school_scope("chnouma les frais mta3 el ISA?", "all") == "all"
    assert (
        _infer_explicit_school_scope(
            "nheb na9ra fel iit ama mouch 3aref chnou bech na9Ra",
            "all",
        )
        == "IIT"
    )
    # Multi-school comparison keeps 'all'
    assert _infer_explicit_school_scope("comparaison entre IIT et ISB", "all") == "all"
    # Explicit caller scope is preserved
    assert _infer_explicit_school_scope("kifech el 9raya fel isb", "IIT") == "IIT"


@pytest.mark.asyncio
async def test_call_openai_compatible_api_forwards_top_p_and_frequency_penalty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_json: dict[str, Any] = {}

    class _FakeResp:
        status_code = 200
        text = "ok"

        @staticmethod
        def json() -> dict[str, Any]:
            return {
                "model": "smartcampus-aya-v2",
                "choices": [{"message": {"content": "You're welcome! Ask anytime."}}],
            }

    class _FakeAsyncClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, _url: str, *, headers: dict[str, str], json: dict[str, Any]) -> Any:
            captured_json.update(json)
            return _FakeResp()

    monkeypatch.setattr(llm_service.httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(settings, "LLM_TOP_P", 0.3)
    monkeypatch.setattr(settings, "LLM_FREQUENCY_PENALTY", 0.2)

    reply, model_used = await llm_service._call_openai_compatible_api(
        [{"role": "user", "content": "thanks"}],
        temperature=0.2,
    )
    assert reply == "You're welcome! Ask anytime."
    assert model_used == "smartcampus-aya-v2"
    assert captured_json["top_p"] == 0.3
    assert captured_json["frequency_penalty"] == 0.2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("prompt", "llm_generated_reply"),
    [
        ("ok", "Great, if you have anything else, don't hesitate to ask!"),
        ("merci", "Avec plaisir ! N'hésite pas si tu as d'autres questions."),
        ("thanks", "You're welcome! Feel free to ask if you need anything else."),
        ("yaaychek", "Bara barka, ken t7eb tsa2el 3la ay haja okhra mar7ba bik!"),
    ],
)
async def test_supervisor_skips_rag_on_closing_and_thanks_and_calls_llm(
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    llm_generated_reply: str,
) -> None:
    rag_spy = AsyncMock()
    monkeypatch.setattr(rag_retrieval_service, "search_knowledge_base", rag_spy)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "ollama")
    llm_spy = AsyncMock(return_value=(llm_generated_reply, "smartcampus-aya-v2"))
    monkeypatch.setattr(llm_service, "_call_openai_compatible_api", llm_spy)

    fake_db = MagicMock()
    res = await llm_service.generate_chat_reply(
        ChatMessageRequest(message=prompt, campus_scope="all"),
        session_id=f"conv-gating-{prompt}",
        is_authenticated=False,
        db=fake_db,
    )

    rag_spy.assert_not_awaited()
    llm_spy.assert_awaited_once()
    assert res.crag_status is None
    assert res.has_grounding is None
    assert res.reply_text == llm_generated_reply
    assert res.sub_agent == "1.1_Listener"


@pytest.mark.asyncio
async def test_supervisor_indecisive_orientation_uses_advisor_not_no_match_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_scopes: list[str] = []

    async def _fake_rag(
        _db: Any,
        *,
        query: str,
        campus_scope: str,
        top_k: int = 5,
        **_kwargs: Any,
    ) -> Any:
        captured_scopes.append(campus_scope)
        return HybridSearchResponse(
            query=query,
            normalized_query=query,
            campus_scope=campus_scope,
            crag_status="NO_MATCH",
            has_grounding=False,
            top_score=0.0,
            hits=[],
        )

    monkeypatch.setattr(rag_retrieval_service, "search_knowledge_base", _fake_rag)
    monkeypatch.setattr(settings, "LLM_PROVIDER", "ollama")
    advisor_reply = (
        "Mar7ba bik! Bech n3awnek ta5tar el filière eli twalmek fel IIT, "
        "qolli chnowa el Bac mte3ek, el moyenne, w chnou el domaines eli t7ebhom?"
    )
    llm_spy = AsyncMock(return_value=(advisor_reply, "smartcampus-aya-v2"))
    monkeypatch.setattr(llm_service, "_call_openai_compatible_api", llm_spy)

    res = await llm_service.generate_chat_reply(
        ChatMessageRequest(
            message="nheb na9ra fel iit ama mouch 3aref chnou bech na9Ra",
            campus_scope="all",
        ),
        session_id="conv-gating-indecisive-advisor",
        is_authenticated=False,
        db=MagicMock(),
    )

    assert captured_scopes == ["IIT"]
    assert res.sub_agent == "1.5_Advisor"
    assert res.used_fallback is False
    assert res.reply_text == advisor_reply
    llm_spy.assert_awaited_once()


@pytest.mark.asyncio
async def test_school_catalog_fallback_hydrates_isb_programs_from_core_program() -> None:
    isb_prog = Program(
        code="ISB-LIC-BUSINESS",
        school_code="isb",
        title="Licence Administration des Affaires",
        degree_level="licence",
        degree_title="Licence",
        duration_years=3,
        study_modes=["presentiel"],
        description="Management international et entrepreneuriat.",
        source_document="Catalogue ISB",
        is_active=True,
    )

    class _FakeScalars:
        def all(self) -> list[Program]:
            return [isb_prog]

    class _FakeExecResult:
        def scalars(self) -> _FakeScalars:
            return _FakeScalars()

    class _FakeDb:
        async def execute(self, _stmt: Any) -> _FakeExecResult:
            return _FakeExecResult()

    chunks = await _load_school_catalog_fallback_chunks(_FakeDb(), campus_scope="ISB")
    assert len(chunks) == 1
    assert chunks[0]["school_code"] == "isb"
    assert "Licence Administration des Affaires" in chunks[0]["content"]
    assert "ISB-LIC-BUSINESS" in chunks[0]["content"]
