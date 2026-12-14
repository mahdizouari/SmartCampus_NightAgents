"""Grounded RAG Q&A service with official source citations and CRAG refusal (1.2_Librarian — SA-63).

Combines:
- Input guardrail pre-filtering (`guardrail_service.check_input_guardrail`)
- Multilingual hybrid retrieval (`rag_retrieval_service.search_knowledge_base`)
- Strict SA-62 token-budget context formatting (`llm_service._select_and_format_rag_chunks`)
- Deterministic zero-hallucination `NO_MATCH` refusal and `LOW_CONFIDENCE` disclaimers across
  French, Modern Standard Arabic (Fusha), Tunisian Derja (Arabic script), and Arabizi
- Local-first open-source LLM generation (`ollama` / `openai_compatible`) with offline
  deterministic grounded fallback quoting retrieved official passages verbatim
- Output guardrail post-filtering (HITL no-admission-promise + fee verification)
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.schemas.chat import CragStatus, DetectedDialect
from app.schemas.rag import (
    RagAskRequest,
    RagAskResponse,
    RagCitation,
    RagHealthResponse,
)
from app.schemas.session import ActorStage
from app.services import embedding_service, llm_service, rag_retrieval_service
from app.services.arabizi_normalizer import normalize_arabizi_to_french
from app.services.guardrail_service import (
    check_input_guardrail,
    check_output_guardrail,
)
from app.services.rag_retrieval_service import (
    HybridSearchResponse,
    RerankCallable,
)

logger = logging.getLogger(__name__)

_SOURCE_REF_RE = re.compile(r"\[Source\s+(\d+)(?:[^\]]*)\]", re.IGNORECASE)

# Generic school/inquiry tokens that appear across many corpus pages and cannot by
# themselves prove grounding when none of the query's substantive topic terms match.
_BOILERPLATE_ANCHOR_TERMS: frozenset[str] = frozenset(
    {
        "iit",
        "isb",
        "isa",
        "nau",
        "sfax",
        "tarif",
        "tarifs",
        "frais",
        "prix",
        "cout",
        "coute",
        "horaire",
        "horaires",
        "date",
        "dates",
        "delai",
        "delais",
        "exact",
        "exacte",
        "officiel",
        "officielle",
        "condition",
        "conditions",
        "montant",
        "combien",
        "mensuel",
        "mensuelle",
        "universitaire",
        "prive",
        "privee",
        "partenaire",
        "2025",
        "2026",
        "2027",
    }
)

# Specific factual academic cues used by VisionSupervisor to trigger deterministic
# NO_MATCH refusal even when intent routed outside 1.2_Librarian.
_SPECIFIC_FACTUAL_ACADEMIC_RE = re.compile(
    r"("
    r"frais|tarif|prix|co[ûu]t|scolarit[ée]|9adech|9adeh|gaddech|kadeh|kadech|qadeh|qadech|"
    r"قداش|معاليم|مصاريف|"
    r"seuil|moyenne\s+minimale|note\s+minimale|عتبة|معدل\s+أدنى|"
    r"date\s+limite|dates\s+limites|calendrier|d[ée]lai|cl[ôo]ture|آخر\s+أجل|آجال|"
    r"bourse|bourses|منحة|بورس|"
    r"conditions?\s+d['’]acc[èe]s|conditions?\s+d['’]admission|"
    r"pr[ée]requis|passerelle|passerelles|شروط\s+(?:القبول|التسجيل)|باسرال"
    r")",
    re.IGNORECASE,
)

LIBRARIAN_QA_ADDON = (
    "[SOUS-AGENT ACTIF : 1.2_Librarian — RAG Q&A CITÉ]\n"
    "Réponds EXCLUSIVEMENT à partir des extraits officiels fournis dans "
    "[CONTEXTE OFFICIEL RAG / CATALOGUE].\n"
    "- Cite systématiquement tes sources en ligne avec les marqueurs exacts "
    "[Source 1], [Source 2], etc.\n"
    "- N'invente JAMAIS de frais, seuils chiffrés, dates limites, bourses ou filières absentes "
    "des extraits fournis.\n"
    "- Ne promets JAMAIS l'admission : seul le NAU Responsable humain décide.\n"
    "- Réponds exactement dans la langue ou le registre du visiteur/candidat "
    "(Français, Arabe standard, Derja tunisienne ou Arabizi — jamais en Fusha pour une "
    "question en Derja ou Arabizi)."
)


def _canonical_scope_value(campus_scope: str | None) -> str:
    if not campus_scope:
        return "all"
    cleaned = campus_scope.strip()
    lower = cleaned.lower()
    if not lower or lower == "all":
        return "all"
    if lower == "nau_common":
        return "nau_common"
    return lower.upper()


def _scope_display(campus_scope: str | None, lang_code: str, dialect: DetectedDialect) -> str:
    canonical = _canonical_scope_value(campus_scope)
    if canonical in {"all", "nau_common"}:
        if lang_code == "ar":
            return "مجمع NAU (IIT / ISB / ISA)"
        if lang_code == "ar-TN":
            return "الـ NAU (IIT / ISB / ISA)"
        return "NAU (IIT / ISB / ISA)"

    if lang_code == "ar":
        if canonical == "ISB":
            return "مدرسة ISB (مجمع NAU)"
        return f"معهد {canonical} (مجمع NAU)"
    if lang_code == "ar-TN":
        return f"الـ {canonical} (مجمع الـ NAU)"
    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return f"l'{canonical} (groupe NAU)"
    return f"l'{canonical} (groupe NAU)"


def is_specific_factual_academic_query(text: str) -> bool:
    """Return True when the query asks for specific factual academic/catalog data."""
    return bool(_SPECIFIC_FACTUAL_ACADEMIC_RE.search(text or ""))


def has_sufficient_concept_grounding(
    question: str,
    retrieval: HybridSearchResponse,
) -> bool:
    """Verify retrieved hits cover substantive query concepts, rejecting boilerplate-only overlaps.

    Preserves 100% compatibility with mocked unit fixtures (when `matched_terms` is empty)
    and live cross-encoder / high-confidence dense semantic matches (`dense_score >= 0.70`).
    """
    if not retrieval.hits or retrieval.crag_status == "NO_MATCH":
        return False

    if retrieval.reranker_used:
        return True

    top_hit = retrieval.hits[0]
    if not top_hit.matched_terms:
        # Mocked or dense-only hit without lexical term attribution: defer to SA-61 CRAG status.
        return True

    if top_hit.dense_score >= 0.70:
        return True

    try:
        prepared = rag_retrieval_service.preprocess_rag_query(question)
    except ValueError:
        return False

    n_groups = len(prepared.concept_groups)
    if n_groups < 4:
        return True

    coverage = len(top_hit.matched_terms) / n_groups
    substantive_matched = [
        term for term in top_hit.matched_terms if term not in _BOILERPLATE_ANCHOR_TERMS
    ]
    query_substantive_groups = [
        grp
        for grp in prepared.concept_groups
        if not all(tok in _BOILERPLATE_ANCHOR_TERMS for tok in grp)
    ]

    # Reject boilerplate-only overlaps whenever the query asked about substantive
    # concepts that did not match at all (e.g. 'loyer' / 'chambres' / 'foyer' where
    # only 'iit' + 'universitaire' + 'prive' + '2026' matched), or when coverage is low.
    if not substantive_matched and (query_substantive_groups or coverage <= 0.45):
        return False
    return True


def _has_valid_source_ref(answer: str, max_index: int) -> bool:
    """Return True if answer cites at least one valid [Source N] marker within 1..max_index."""
    if max_index < 1:
        return False
    for match in _SOURCE_REF_RE.finditer(answer):
        try:
            idx = int(match.group(1))
        except ValueError:
            continue
        if 1 <= idx <= max_index:
            return True
    return False


def build_no_match_refusal_reply(
    lang_code: str,
    dialect: DetectedDialect,
    campus_scope: str | None = None,
) -> str:
    """Deterministic zero-hallucination refusal in the exact user language/register."""
    if settings.LLM_FORCE_FRENCH_OUTPUT:
        lang_code, dialect = "fr", "French"
    scope_text = _scope_display(campus_scope, lang_code, dialect)

    if lang_code == "ar":
        return (
            f"لا يتوفر أي نص رسمي في قاعدة الوثائق الحالية الخاصة بـ {scope_text} يؤكد هذه "
            "المعلومة بدقة. وحرصاً على عدم اختلاق أي رسوم دراسية أو عتبات قبول أو آجال غير "
            "موثقة، لا يمكنني الإجابة دون مصدر رسمي. يُرجى التثبت مباشرة لدى مسؤول NAU "
            "(NAU Responsable) أو الكتابة الإدارية للمؤسسة."
        )

    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return (
            f"Samahni, ma famach hatta document officiel fel corpus el 7ali mte3 {scope_text} "
            "y2aked el ma3louma hedhi. Bech ma na5tare3ch frais, seuils d'admission walla "
            "dates limites men 3andi, ma najamch njewbek men ghir source officielle. "
            "Bellehi thabet directement m3a el NAU Responsable walla el secrétariat mte3 el école."
        )

    if lang_code == "ar-TN" or dialect == "Tunisian_Derja":
        return (
            f"سامحني، ما فماش حتى وثيقة رسمية في الكاتالوغ الحالي متاع {scope_text} تأكد "
            "المعلومة هذي. باش ما نعطيكش معاليم ولا معدلات ولا آجال غالطة من عندي، ما نجمش "
            "نجاوبك من غير مصدر رسمي. بربي ثبت مباشرة مع مسؤول الـ NAU (NAU Responsable) "
            "ولا إدارة المؤسسة."
        )

    return (
        f"Je ne dispose d'aucun passage officiel dans le corpus actuel de {scope_text} "
        "permettant de confirmer cette information. Afin de ne jamais inventer de frais, "
        "seuils d'admission, dates limites ou conditions non vérifiées, je ne peux pas "
        "répondre sans source officielle. Veuillez confirmer directement auprès du "
        "NAU Responsable ou du secrétariat administratif de l'établissement."
    )


def build_low_confidence_disclaimer(
    lang_code: str,
    dialect: DetectedDialect,
) -> str:
    """Concise register-matched caution appended on LOW_CONFIDENCE CRAG retrieval."""
    if settings.LLM_FORCE_FRENCH_OUTPUT:
        lang_code, dialect = "fr", "French"

    if lang_code == "ar":
        return (
            "ملاحظة: تطابق هذه المعلومات مع الوثائق الرسمية المتوفرة حالياً محدود "
            "(ثقة منخفضة). يُرجى تأكيد التفاصيل الدقيقة لدى مسؤول NAU (NAU Responsable) "
            "أو الكتابة الإدارية."
        )

    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return (
            "Mola7dha: el ma3loumet hedhi matching mte3ha m3a les documents officiels ma7doud "
            "chwaya (confiance limitée). Bellehi akked el tafasil m3a el NAU Responsable walla "
            "el secrétariat."
        )

    if lang_code == "ar-TN" or dialect == "Tunisian_Derja":
        return (
            "ملاحظة: المعلومات هذي مطابقتها مع الوثائق الرسمية المتوفرة محدودة شوية. "
            "بربي أكد التفاصيل الدقيقة مع مسؤول الـ NAU (NAU Responsable) ولا إدارة المؤسسة."
        )

    return (
        "Remarque : la correspondance avec les extraits officiels disponibles est partielle "
        "(confiance limitée). Veuillez confirmer ces détails auprès du NAU Responsable ou "
        "du secrétariat de l'établissement."
    )


def _format_citation_label(citation: RagCitation) -> str:
    parts = [citation.source_document]
    if citation.page_number is not None:
        parts.append(f"p.{citation.page_number}")
    if citation.section_ref:
        parts.append(f"§{citation.section_ref}")
    return ", ".join(parts)


def _truncate_snippet(snippet: str, max_chars: int = 320) -> str:
    cleaned = " ".join(snippet.split())
    if len(cleaned) <= max_chars:
        return cleaned
    cut = cleaned[:max_chars].rsplit(" ", 1)[0].strip() or cleaned[:max_chars]
    return f"{cut}..."


def build_grounded_fallback_answer(
    lang_code: str,
    dialect: DetectedDialect,
    citations: list[RagCitation],
) -> str:
    """Deterministic offline grounded answer quoting retrieved official passages verbatim."""
    if not citations:
        return build_no_match_refusal_reply(lang_code, dialect)

    top_citations = citations[:3]
    lines: list[str] = []
    for cit in top_citations:
        label = _format_citation_label(cit)
        excerpt = _truncate_snippet(cit.snippet)
        lines.append(f"- [Source {cit.index}] ({label}) : « {excerpt} »")
    bullet_block = "\n".join(lines)

    if lang_code == "ar":
        return (
            "استناداً إلى المقاطع الرسمية المتوفرة في قاعدة معطيات NAU:\n"
            f"{bullet_block}\n\n"
            "لأي تفاصيل إضافية أو تأكيد إداري، يُرجى التواصل مع مسؤول NAU (NAU Responsable)."
        )

    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return (
            "7asb les documents officiels fel corpus mte3 NAU :\n"
            f"{bullet_block}\n\n"
            "Ken t7eb tafasil okhra walla confirmation officielle, tnajem tetwasel m3a "
            "el NAU Responsable."
        )

    if lang_code == "ar-TN" or dialect == "Tunisian_Derja":
        return (
            "حسب الوثائق الرسمية الموجودة في الكاتالوغ متاع الـ NAU:\n"
            f"{bullet_block}\n\n"
            "كان تحب تفاصيل أخرى ولا تأكيد رسمي، تنجم تتواصل مع مسؤول الـ NAU "
            "(NAU Responsable)."
        )

    return (
        "D'après les extraits officiels du corpus NAU :\n"
        f"{bullet_block}\n\n"
        "Pour toute précision complémentaire ou validation administrative, veuillez contacter "
        "le NAU Responsable de l'établissement."
    )


def _build_source_footer(
    lang_code: str,
    dialect: DetectedDialect,
    citations: list[RagCitation],
) -> str:
    items = [f"[Source {c.index}] {_format_citation_label(c)}" for c in citations]
    if lang_code in {"ar", "ar-TN"}:
        return "\n\nالمصادر الرسمية: " + " ؛ ".join(items)
    if lang_code == "ar-TN-arabizi" or dialect == "Arabizi":
        return "\n\nSources officielles : " + " ; ".join(items)
    return "\n\nSources officielles : " + " ; ".join(items)


def _build_rag_qa_messages(
    *,
    question: str,
    formatted_context: str,
    lang_code: str,
    dialect: DetectedDialect,
    campus_scope: str,
) -> list[dict[str, str]]:
    register_instruction = llm_service._expected_register_label(lang_code, dialect)
    system_content = (
        f"{llm_service.VISION_SYSTEM_PROMPT}\n\n"
        f"{LIBRARIAN_QA_ADDON}\n\n"
        "[MÉTADONNÉES REQUÊTE RAG]\n"
        f"- Code langue détecté : {lang_code}\n"
        f"- Dialecte détecté : {dialect}\n"
        f"- Registre de réponse obligatoire : {register_instruction}\n"
    )
    if campus_scope and campus_scope != "all":
        system_content += f"- Périmètre d'établissement ciblé : {campus_scope}\n"

    arabizi_norm = normalize_arabizi_to_french(question)
    if arabizi_norm.is_arabizi or dialect == "Arabizi":
        system_content += (
            f"- Pré-traitement Arabizi -> Français : {arabizi_norm.normalized_french}\n"
        )

    system_content += (
        "\n[CONTEXTE OFFICIEL RAG / CATALOGUE]\n"
        "CONSIGNE DE CITATION OBLIGATOIRE : Chaque affirmation factuelle doit citer le "
        "marqueur exact ([Source 1], [Source 2], etc.) issu des extraits officiels ci-dessous.\n\n"
        f"{formatted_context}\n"
    )

    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": question},
    ]


def get_rag_health() -> RagHealthResponse:
    """Combine LLM, embedding, reranker, and CRAG threshold readiness for `/api/v1/rag/health`."""
    llm_health = llm_service.get_llm_health()
    emb_health = embedding_service.get_embedding_health()
    rag_status = (
        "ready"
        if llm_health.status == "ready" and emb_health.status == "ready"
        else "degraded"
    )
    return RagHealthResponse(
        status=rag_status,
        llm=llm_health,
        embedding=emb_health.model_dump(),
        reranker_model=settings.RERANKER_MODEL,
        reranker_enabled=settings.RERANKER_ENABLED,
        min_relevance_score=settings.RAG_MIN_RELEVANCE_SCORE,
        strong_relevance_score=settings.RAG_STRONG_RELEVANCE_SCORE,
    )


async def answer_rag_question(
    db: AsyncSession,
    payload: RagAskRequest,
    *,
    actor_stage: ActorStage = "VISITOR",
    reranker: RerankCallable | None = None,
    precomputed_retrieval: HybridSearchResponse | None = None,
    dense_weight: float | None = None,
    lexical_weight: float | None = None,
    rrf_k: int | None = None,
) -> RagAskResponse:
    """Execute the end-to-end grounded RAG Q&A pipeline for `1.2_Librarian` (SA-63)."""
    started = time.perf_counter()
    canonical_scope = _canonical_scope_value(payload.campus_scope)

    # 1. Detect language & dialect register
    lang_code, dialect = llm_service.detect_dialect(
        payload.question,
        language_hint=payload.language_hint,
    )

    # 2. Deterministic input guardrail (prompt injection / out-of-corpus / off-topic)
    guard = check_input_guardrail(
        payload.question,
        lang_code=lang_code,
        dialect=dialect,
    )
    if guard.is_blocked:
        guard_action = (
            guard.guardrail_type.value if guard.guardrail_type is not None else "INPUT_BLOCKED"
        )
        total_ms = max(0, int((time.perf_counter() - started) * 1000))
        return RagAskResponse(
            question=payload.question,
            normalized_query=payload.question,
            answer=guard.refusal_message
            or build_no_match_refusal_reply(lang_code, dialect, campus_scope=canonical_scope),
            sub_agent="1.2_Librarian",
            campus_scope=canonical_scope,
            detected_language=lang_code,
            detected_dialect=dialect,
            crag_status="NO_MATCH",
            has_grounding=False,
            refused=True,
            refusal_reason=guard_action,
            citations=[],
            total_candidates=0,
            reranker_used=False,
            guardrail_triggered=True,
            guardrail_action=guard_action,
            provider="guardrail",
            model_used="deterministic-rules",
            used_fallback=True,
            retrieval_latency_ms=0,
            total_latency_ms=total_ms,
            actor_stage=actor_stage,
        )

    # 3. Hybrid RAG retrieval (pgvector + PostgreSQL FTS + RRF + optional reranker + CRAG)
    if precomputed_retrieval is not None:
        retrieval = precomputed_retrieval
    else:
        retrieval = await rag_retrieval_service.search_knowledge_base(
            db,
            query=payload.question,
            campus_scope=payload.campus_scope,
            category=payload.category,
            top_k=payload.top_k,
            min_score=payload.min_score,
            include_nau_common=payload.include_nau_common,
            dense_weight=dense_weight,
            lexical_weight=lexical_weight,
            rrf_k=rrf_k,
            enable_rerank=payload.enable_rerank,
            reranker=reranker,
        )

    # 4. CRAG zero-hallucination NO_MATCH refusal (zero LLM call)
    if (
        not retrieval.hits
        or retrieval.crag_status == "NO_MATCH"
        or not has_sufficient_concept_grounding(payload.question, retrieval)
    ):
        total_ms = max(retrieval.latency_ms, int((time.perf_counter() - started) * 1000))
        return RagAskResponse(
            question=payload.question,
            normalized_query=retrieval.normalized_query,
            answer=build_no_match_refusal_reply(
                lang_code,
                dialect,
                campus_scope=retrieval.campus_scope,
            ),
            sub_agent="1.2_Librarian",
            campus_scope=retrieval.campus_scope,
            detected_language=lang_code,
            detected_dialect=dialect,
            crag_status="NO_MATCH",
            has_grounding=False,
            refused=True,
            refusal_reason="NO_OFFICIAL_CORPUS_MATCH",
            citations=[],
            total_candidates=retrieval.total_candidates,
            reranker_used=retrieval.reranker_used,
            guardrail_triggered=False,
            guardrail_action=None,
            provider="crag_guard",
            model_used="deterministic-refusal",
            used_fallback=True,
            retrieval_latency_ms=retrieval.latency_ms,
            total_latency_ms=total_ms,
            actor_stage=actor_stage,
        )

    # 5. SA-62 strict token-budget context selection aligned 1:1 with [Source 1]..[Source N]
    formatted_context, selected_chunks = llm_service._select_and_format_rag_chunks(
        retrieval.to_chat_context_chunks(),
        max_tokens=payload.max_context_tokens,
    )
    if not formatted_context or not selected_chunks:
        total_ms = max(retrieval.latency_ms, int((time.perf_counter() - started) * 1000))
        return RagAskResponse(
            question=payload.question,
            normalized_query=retrieval.normalized_query,
            answer=build_no_match_refusal_reply(
                lang_code,
                dialect,
                campus_scope=retrieval.campus_scope,
            ),
            sub_agent="1.2_Librarian",
            campus_scope=retrieval.campus_scope,
            detected_language=lang_code,
            detected_dialect=dialect,
            crag_status="NO_MATCH",
            has_grounding=False,
            refused=True,
            refusal_reason="NO_OFFICIAL_CORPUS_MATCH",
            citations=[],
            total_candidates=retrieval.total_candidates,
            reranker_used=retrieval.reranker_used,
            guardrail_triggered=False,
            guardrail_action=None,
            provider="crag_guard",
            model_used="deterministic-refusal",
            used_fallback=True,
            retrieval_latency_ms=retrieval.latency_ms,
            total_latency_ms=total_ms,
            actor_stage=actor_stage,
        )

    hits_by_chunk_id = {str(hit.chunk_id): hit for hit in retrieval.hits}
    citations: list[RagCitation] = []
    for idx, chunk in enumerate(selected_chunks, start=1):
        cid = str(chunk.get("chunk_id") or chunk.get("id") or f"chunk-{idx}")
        hit = hits_by_chunk_id.get(cid)
        raw_score: Any = (
            hit.score
            if hit is not None
            else chunk.get("relevance_score", chunk.get("score", 0.0))
        )
        bounded_score = round(max(0.0, min(1.0, float(raw_score or 0.0))), 4)

        citations.append(
            RagCitation(
                index=idx,
                document_id=(
                    str(hit.document_id)
                    if hit is not None
                    else str(chunk.get("document_id") or "")
                ),
                chunk_id=cid,
                source_document=(
                    hit.source_document
                    if hit is not None
                    else str(
                        chunk.get("source_document")
                        or chunk.get("documentTitle")
                        or "Corpus_NAU"
                    )
                ),
                document_code=(
                    hit.document_code if hit is not None else chunk.get("document_code")
                ),
                school_code=(
                    hit.school_code
                    if hit is not None
                    else str(chunk.get("school_code") or chunk.get("school") or "nau_common")
                ).lower(),
                category=hit.category if hit is not None else chunk.get("category"),
                page_number=(
                    hit.page_number
                    if hit is not None
                    else (
                        chunk.get("page_number")
                        if chunk.get("page_number") is not None
                        else chunk.get("page")
                    )
                ),
                section_ref=(
                    hit.section_ref
                    if hit is not None
                    else (chunk.get("section_ref") or chunk.get("section"))
                ),
                snippet=(
                    hit.snippet
                    if hit is not None
                    else str(chunk.get("snippet") or chunk.get("content") or "")
                ),
                relevance_score=bounded_score,
                dense_score=(
                    round(max(0.0, min(1.0, float(hit.dense_score))), 4)
                    if hit is not None
                    else None
                ),
                lexical_score=(
                    round(max(0.0, min(1.0, float(hit.lexical_score))), 4)
                    if hit is not None
                    else None
                ),
            )
        )

    # 6. Local-first LLM generation or deterministic grounded fallback
    active_settings = llm_service.settings
    provider = str(active_settings.LLM_PROVIDER).lower().strip()
    api_key_set = bool(str(active_settings.LLM_API_KEY).strip())
    can_call_remote = provider == "ollama" or (provider == "openai_compatible" and api_key_set)

    used_fallback = False
    model_used = "smartcampus-rag-fallback-v1"

    if provider == "mock" or (
        not can_call_remote and bool(active_settings.LLM_FALLBACK_TO_MOCK)
    ):
        answer = build_grounded_fallback_answer(lang_code, dialect, citations)
        used_fallback = True
    elif not can_call_remote:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="LLM_API_KEY is not configured and LLM_FALLBACK_TO_MOCK is disabled.",
        )
    else:
        messages = _build_rag_qa_messages(
            question=payload.question,
            formatted_context=formatted_context,
            lang_code=lang_code,
            dialect=dialect,
            campus_scope=retrieval.campus_scope,
        )
        try:
            answer, model_used = await llm_service._call_openai_compatible_api(
                messages,
                temperature=0.1,
                max_tokens=1024,
            )
            used_fallback = False
        except HTTPException:
            if not bool(active_settings.LLM_FALLBACK_TO_MOCK):
                raise
            logger.warning(
                "RAG LLM provider '%s' unavailable; using deterministic grounded fallback.",
                provider,
            )
            answer = build_grounded_fallback_answer(lang_code, dialect, citations)
            model_used = "smartcampus-rag-fallback-v1"
            used_fallback = True

    # Ensure explicit valid [Source N] attribution if live LLM omitted or invented markers
    if not _has_valid_source_ref(answer, len(citations)):
        answer = answer.rstrip() + _build_source_footer(lang_code, dialect, citations)

    effective_crag_status: CragStatus = retrieval.crag_status
    if effective_crag_status == "LOW_CONFIDENCE":
        disclaimer = build_low_confidence_disclaimer(lang_code, dialect)
        if disclaimer not in answer:
            answer = f"{answer.rstrip()}\n\n{disclaimer}"

    # 7. Output guardrail (SA-46 HITL no-promise lock + SA-97 RAG grounding verification)
    out_guard = check_output_guardrail(
        answer,
        context_chunks=selected_chunks,
        has_rag_grounding=True,
        lang_code=lang_code,
        dialect=dialect,
    )
    guardrail_triggered = False
    guardrail_action: str | None = None
    if out_guard.was_modified:
        answer = out_guard.sanitized_text
        guardrail_triggered = True
        guardrail_action = (
            out_guard.guardrail_type.value
            if out_guard.guardrail_type is not None
            else "OUTPUT_MODIFIED"
        )

    total_ms = max(retrieval.latency_ms, int((time.perf_counter() - started) * 1000))
    return RagAskResponse(
        question=payload.question,
        normalized_query=retrieval.normalized_query,
        answer=answer,
        sub_agent="1.2_Librarian",
        campus_scope=retrieval.campus_scope,
        detected_language=lang_code,
        detected_dialect=dialect,
        crag_status=effective_crag_status,
        has_grounding=True,
        refused=False,
        refusal_reason=None,
        citations=citations,
        total_candidates=retrieval.total_candidates,
        reranker_used=retrieval.reranker_used,
        guardrail_triggered=guardrail_triggered,
        guardrail_action=guardrail_action,
        provider=provider,
        model_used=model_used,
        used_fallback=used_fallback,
        retrieval_latency_ms=retrieval.latency_ms,
        total_latency_ms=total_ms,
        actor_stage=actor_stage,
    )
