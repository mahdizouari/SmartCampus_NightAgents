"""Unit and Recall@5 benchmark tests for SA-96 (Bonus-S2-5):
Bilingual Arabizi / Tunisian Derja Query Expansion before RAG retrieval.

Covers all acceptance criteria from Issue #76:
1. Arabizi and Tunisian Derja queries are expanded with canonical French academic keywords
   before querying pgvector (dense_query) and PostgreSQL FTS (fts_tokens / fts_query_expr).
2. Academic acronyms (IIT, ISB, ISA, GLID, SDIA, ARSI, L3, Bac+3) are strictly preserved.
3. Original student dialect register is preserved untouched for VISION's final response.
4. Automated benchmark proves strictly higher Recall@5 hit rate on Arabizi & Derja queries
   against French official NAU brochure chunks compared to raw unexpanded queries.
"""

from __future__ import annotations

import re

import pytest

from app.schemas.chat import ChatMessageRequest
from app.services.arabizi_normalizer import (
    DialectQueryExpansion,
    expand_dialect_query_for_rag,
)
from app.services.llm_service import _build_messages
from app.services.rag_retrieval_service import (
    _fold_accents,
    preprocess_rag_query,
)
from app.services.rag_retrieval_service import (
    expand_dialect_query_for_rag as rag_expand_dialect_query,
)


def test_reexport_consistency():
    """expand_dialect_query_for_rag is exported identically from both modules."""
    assert rag_expand_dialect_query is expand_dialect_query_for_rag


@pytest.mark.parametrize(
    ("query", "expected_register", "expected_terms"),
    [
        (
            "شنوة شروط الباسرال؟",
            "DERJA",
            ["passerelle", "conditions d'admission"],
        ),
        (
            "نحب نعرف على البريبا في IIT",
            "DERJA",
            ["cycle préparatoire", "prépa"],
        ),
        (
            "شنوة الإجازة ولا ليسونس في الإعلامية؟",
            "DERJA",
            ["licence", "informatique"],
        ),
        (
            "كيفاش نبعث الرولفي متاع الباك؟",
            "DERJA",
            ["relevé de notes", "baccalauréat"],
        ),
        (
            "قداش معاليم القراية في GLID؟",
            "DERJA",
            ["frais de scolarité", "formation"],
        ),
        (
            "9adech les frais mte3 GLID?",
            "ARABIZI",
            [],
        ),
        (
            "aaslema nheb ne9ra fi l iit fech tensahni",
            "ARABIZI",
            ["formation", "filière", "orientation"],
        ),
        (
            "kifech nsob rolvi w chrout el basrel fi L3 IIT?",
            "ARABIZI",
            ["relevé de notes", "conditions d'admission", "passerelle"],
        ),
        (
            "9adech m3alim el briba w lisans fi IIT?",
            "ARABIZI",
            ["frais de scolarité", "cycle préparatoire", "licence"],
        ),
    ],
)
def test_expand_dialect_query_maps_canonical_french_terms(
    query: str,
    expected_register: str,
    expected_terms: list[str],
):
    """Issue #76: Derja & Arabizi academic terms expand to canonical French RAG keywords."""
    res = expand_dialect_query_for_rag(query)
    assert isinstance(res, DialectQueryExpansion)
    assert res.original_query == query.strip()
    assert res.detected_register == expected_register
    assert res.is_dialect_expanded is True

    canonical_lower = [t.lower() for t in res.canonical_french_terms]
    for term in expected_terms:
        assert term.lower() in canonical_lower, (
            f"Expected '{term}' in canonical_french_terms={res.canonical_french_terms}"
        )
        assert term.lower() in res.expanded_bilingual_query.lower()


def test_academic_acronyms_strictly_preserved():
    """IIT, ISB, ISA, GLID, SDIA, ARSI, L3, Bac+3 must never be mangled during expansion."""
    query = "3andi Bac+3 w L3 n7eb nod5el GLID walla SDIA walla ARSI fi IIT, ISB, ISA"
    res = expand_dialect_query_for_rag(query)

    for acronym in ("Bac+3", "L3", "GLID", "SDIA", "ARSI", "IIT", "ISB", "ISA"):
        assert acronym in res.preserved_acronyms
        assert acronym in res.normalized_french
        assert acronym in res.expanded_bilingual_query

    # Must not corrupt digits inside L3 or Bac+3 into Arabic 'ع'
    assert "Bac+ع" not in res.expanded_bilingual_query
    assert "Lع" not in res.expanded_bilingual_query


def test_pure_french_and_english_queries_not_polluted():
    """Pure French or English queries must remain untouched (is_dialect_expanded=False)."""
    fr_query = "Quelles sont les conditions d'admission en cycle ingénieur à l'IIT ?"
    fr_verb_query = "Nous lisons la brochure officielle de l'IIT Sfax."
    en_query = "What engineering programs are available at IIT Sfax?"

    res_fr = expand_dialect_query_for_rag(fr_query)
    res_fr_verb = expand_dialect_query_for_rag(fr_verb_query)
    res_en = expand_dialect_query_for_rag(en_query)

    assert res_fr.detected_register == "FRENCH_OR_OTHER"
    assert res_fr.is_dialect_expanded is False
    assert res_fr.expanded_bilingual_query == fr_query

    assert res_fr_verb.detected_register == "FRENCH_OR_OTHER"
    assert res_fr_verb.is_dialect_expanded is False
    assert res_fr_verb.expanded_bilingual_query == fr_verb_query

    assert res_en.detected_register == "FRENCH_OR_OTHER"
    assert res_en.is_dialect_expanded is False
    assert res_en.expanded_bilingual_query == en_query


def test_preprocess_rag_query_enriches_both_dense_and_fts():
    """preprocess_rag_query injects canonical French terms into both pgvector & FTS channels."""
    prepared = preprocess_rag_query("شنوة شروط الباسرال والرولفي في IIT؟")

    assert prepared.raw_query == "شنوة شروط الباسرال والرولفي في IIT؟"
    assert prepared.dialect_expansion is not None
    assert prepared.dialect_expansion.is_dialect_expanded is True
    assert prepared.dialect_expansion.detected_register == "DERJA"

    dense_lower = prepared.dense_query.lower()
    assert "passerelle" in dense_lower
    assert "relevé de notes" in dense_lower
    assert "conditions" in dense_lower
    assert "iit" in dense_lower
    # Bilingual: original dialect query is preserved in dense_query for bge-m3 alignment
    assert "الباسرال" in prepared.dense_query

    # FTS tokens must contain canonical French terms for PostgreSQL TSVECTOR matching
    assert prepared.fts_query_expr is not None
    fts_lower = prepared.fts_query_expr.lower()
    assert "passerelle" in fts_lower
    assert "releve" in fts_lower
    assert "conditions" in fts_lower
    assert "iit" in fts_lower


def test_original_student_dialect_register_preserved_for_vision():
    """Original Arabizi/Derja message and lang_code remain intact for VISION's response."""
    raw_arabizi = "aaslema nheb ne9ra fi l iit fech tensahni"
    prepared = preprocess_rag_query(raw_arabizi)

    # Retrieval uses expanded bilingual query, while raw_query keeps student's exact wording
    assert prepared.raw_query == raw_arabizi
    assert "formation" in prepared.dense_query.lower()
    assert "filière" in prepared.dense_query.lower()

    # Downstream LLM prompt builder keeps the student's original Arabizi message & register
    payload = ChatMessageRequest(message=raw_arabizi, session_id="sa96-dialect-preserve")
    messages = _build_messages(
        payload=payload,
        lang_code="ar-TN-arabizi",
        detected_dialect="Arabizi",
        intent="INQUIRE_PROGRAMS",
    )
    user_msg = next(m["content"] for m in messages if m["role"] == "user")
    assert user_msg == raw_arabizi


# ---------------------------------------------------------------------------
# Benchmark Test: Recall@5 Improvement on Arabizi & Tunisian Derja Queries
# ---------------------------------------------------------------------------

_FRENCH_CORPUS_CHUNKS: list[dict[str, str]] = [
    {
        "id": "iit-passerelle",
        "title": "Conditions d'admission et Passerelle IIT",
        "content": (
            "L'admission en cycle ingénieur à l'IIT via la passerelle est ouverte aux "
            "titulaires d'une licence (Bac+3 / L3) avec étude de dossier et relevé de notes."
        ),
    },
    {
        "id": "iit-prepa",
        "title": "Cycle Préparatoire Intégré IIT Sfax",
        "content": (
            "Le cycle préparatoire (Prépa) de l'IIT dure 2 ans et prépare les bacheliers "
            "aux études d'ingénieur en informatique, génie industriel et génie civil."
        ),
    },
    {
        "id": "iit-licences",
        "title": "Licences Informatique et Sciences IIT",
        "content": (
            "L'IIT propose une licence en sciences informatiques (3 ans) offrant une "
            "formation solide en programmation, développement logiciel et systèmes."
        ),
    },
    {
        "id": "iit-glid",
        "title": "Cycle Ingénieur Génie Logiciel (GLID)",
        "content": (
            "La spécialité GLID (Génie Logiciel et Informatique Décisionnelle) forme des "
            "ingénieurs en développement logiciel, architecture logicielle et informatique."
        ),
    },
    {
        "id": "iit-sdia",
        "title": "Cycle Ingénieur Data Science & Intelligence Artificielle (SDIA)",
        "content": (
            "La filière SDIA forme des ingénieurs spécialisés en data science, machine "
            "learning et intelligence artificielle avec de forts débouchés métiers."
        ),
    },
    {
        "id": "iit-arsi",
        "title": "Cycle Ingénieur Réseaux et Cybersécurité (ARSI)",
        "content": (
            "La filière ARSI prépare aux métiers des réseaux, cloud et cybersécurité "
            "au sein du cycle ingénieur de l'IIT Sfax."
        ),
    },
    {
        "id": "iit-frais-bourses",
        "title": "Frais de scolarité, Tarifs et Bourses NAU",
        "content": (
            "Les frais de scolarité et tarifs d'inscription ainsi que les bourses d'excellence "
            "sont communiqués par le secrétariat des admissions NAU selon le dossier."
        ),
    },
    {
        "id": "iit-releve-dossier",
        "title": "Constitution du dossier et Relevé de notes",
        "content": (
            "Pour finaliser votre inscription et préinscription, déposez votre relevé de notes "
            "officiel du baccalauréat avec votre moyenne générale pour évaluation."
        ),
    },
    {
        "id": "isb-business",
        "title": "Licences Business, Finance et Marketing ISB",
        "content": (
            "L'ISB propose des formations en gestion, management, finance, comptabilité "
            "et marketing adaptées aux métiers de l'entreprise."
        ),
    },
    {
        "id": "iit-orientation",
        "title": "Orientation et Choix de Filière IIT",
        "content": (
            "Le service d'orientation accompagne chaque candidat dans le choix de sa filière "
            "et de sa formation à l'IIT selon son baccalauréat et son projet professionnel."
        ),
    },
]

_BENCHMARK_DIALECT_QUERIES: list[tuple[str, str]] = [
    ("شنوة شروط الباسرال؟", "iit-passerelle"),
    ("قداش معاليم القراية والمنح؟", "iit-frais-bourses"),
    ("نحب نعرف على البريبا", "iit-prepa"),
    ("كيفاش نبعث الرولفي متاع الباك والمعدل؟", "iit-releve-dossier"),
    ("شنوة الليسونس في الإعلامية؟", "iit-licences"),
    ("نحب نقرا ذكاء اصطناعي وداتا", "iit-sdia"),
    ("شنوة اختصاص الشبكات والسيبراني؟", "iit-arsi"),
    ("نحب تسيير ومالية وتسويق", "isb-business"),
    ("kifech nsob rolvi w mo3adel lel tasjil?", "iit-releve-dossier"),
    ("9adech m3alim w man7a?", "iit-frais-bourses"),
    ("chrout el basrel lel ijaza", "iit-passerelle"),
    ("aaslema nheb ne9ra fi l iit fech tensahni", "iit-orientation"),
]


def _tokenize_simple(text: str) -> set[str]:
    return {
        _fold_accents(tok)
        for tok in re.findall(r"[A-Za-z0-9\u00C0-\u024F\u0600-\u06FF]+", text)
        if len(tok) >= 2
    }


def _rank_top_k_lexical(query_tokens: set[str], k: int = 5) -> list[str]:
    scored: list[tuple[int, str]] = []
    for chunk in _FRENCH_CORPUS_CHUNKS:
        doc_tokens = _tokenize_simple(f"{chunk['title']} {chunk['content']}")
        overlap = len(query_tokens & doc_tokens)
        if overlap > 0:
            scored.append((overlap, chunk["id"]))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [doc_id for _, doc_id in scored[:k]]


def test_benchmark_recall_at_5_improves_on_arabizi_and_derja_queries():
    """Automated Recall@5 benchmark: SA-96 expansion strictly outperforms raw dialect queries."""
    baseline_hits = 0
    expanded_hits = 0

    for query, expected_doc_id in _BENCHMARK_DIALECT_QUERIES:
        # Baseline: raw unexpanded tokens only
        raw_tokens = _tokenize_simple(query)
        if expected_doc_id in _rank_top_k_lexical(raw_tokens, k=5):
            baseline_hits += 1

        # SA-96: preprocess_rag_query with bilingual Arabizi/Derja query expansion
        prepared = preprocess_rag_query(query)
        expanded_tokens = _tokenize_simple(
            f"{prepared.dense_query} {' '.join(prepared.fts_tokens)}"
        )
        if expected_doc_id in _rank_top_k_lexical(expanded_tokens, k=5):
            expanded_hits += 1

    total = len(_BENCHMARK_DIALECT_QUERIES)
    baseline_recall = baseline_hits / total
    expanded_recall = expanded_hits / total

    assert expanded_recall > baseline_recall, (
        f"Expected SA-96 Recall@5 ({expanded_recall:.2%}) > baseline ({baseline_recall:.2%})"
    )
    assert baseline_recall <= 0.25, f"Unexpectedly high baseline Recall@5: {baseline_recall:.2%}"
    assert expanded_recall >= 0.90, (
        f"SA-96 Recall@5 ({expanded_recall:.2%}) should be >= 90% on dialect queries"
    )
