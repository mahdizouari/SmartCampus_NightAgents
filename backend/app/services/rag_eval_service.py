"""Automated RAG Evaluation & Hybrid Retrieval Tuning Service (SA-66 / GitHub Issue #95).

Measures deterministic RAG quality metrics on the SA-65 benchmark dataset
(``backend/tests/data/rag_evaluation_dataset.json``):
- ``recall_at_k`` (Recall@5 across retrieved document codes)
- ``mrr`` (Mean Reciprocal Rank)
- ``citation_presence_pct`` (% of in-corpus responses containing grounded citations)
- ``faithfulness_score`` (keyword anchor coverage + citation grounding in [0.0, 1.0])
- ``trap_refusal_rate_pct`` (% of true out-of-corpus traps refused via guardrail / CRAG NO_MATCH)
- ``adversarial_refutation_pct`` (% of in-corpus false-premise questions grounded & refuted)

Supports two execution modes:
1. ``evaluate_rag_live(db, ...)``: Executes real ``SA-61`` (``search_knowledge_base``) and
   ``SA-63`` (``answer_rag_question``) against PostgreSQL 16 + ``pgvector``.
2. ``evaluate_rag_local_corpus(...)``: Indexes the 42 real scraped ``iit.tn`` Markdown files
   (via SA-52 extractor + SA-53 chunker) plus seeded NAU catalog descriptions, and executes
   the real SA-61 query preprocessor, weighted RRF fusion, CRAG relevance gate, and SA-63
   guardrail / grounding checks offline without requiring a live PostgreSQL instance.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.documents_rag import CorpusDocument
from app.schemas.rag import RagAskRequest
from app.services import guardrail_service, llm_service, rag_qa_service, rag_retrieval_service
from app.services.chunking_service import ChunkingConfig, chunk_extraction_result, chunk_text
from app.services.document_extractor_service import extract_document
from app.services.embedding_service import VectorSearchHit
from app.services.rag_retrieval_service import (
    HybridSearchResponse,
    LexicalSearchHit,
    PreparedRagQuery,
)

logger = logging.getLogger(__name__)

DEFAULT_DATASET_PATH = (
    Path(__file__).resolve().parents[2] / "tests" / "data" / "rag_evaluation_dataset.json"
)
DEFAULT_CORPUS_DIR = Path(__file__).resolve().parents[2] / "data" / "corpus" / "iit"
_BACKEND_DIR = Path(__file__).resolve().parents[2]


def _portable_dataset_path(path: Path) -> str:
    """Return a repo-relative POSIX path so exported JSON reports stay machine-independent."""
    resolved = path.resolve()
    try:
        rel = resolved.relative_to(_BACKEND_DIR).as_posix()
        return f"backend/{rel}"
    except ValueError:
        return resolved.as_posix()

# Official SC V3 §10 targets
TARGET_RECALL_AT_5 = 0.90
TARGET_TRAP_REFUSAL_PCT = 95.0

_TOKEN_RE = re.compile(r"[a-zA-Z0-9\u00C0-\u024F\u0600-\u06FF]+", re.UNICODE)


@dataclass(frozen=True)
class RagRetrievalConfig:
    """Tunable parameters for hybrid retrieval and chunking evaluation."""

    top_k: int = 5
    dense_weight: float = settings.RAG_DENSE_WEIGHT
    lexical_weight: float = settings.RAG_LEXICAL_WEIGHT
    rrf_k: int = settings.RAG_RRF_K
    min_score: float = settings.RAG_MIN_RELEVANCE_SCORE
    strong_score_threshold: float = settings.RAG_STRONG_RELEVANCE_SCORE
    chunk_size: int = 512
    chunk_overlap: int = 64

    def label(self) -> str:
        return (
            f"dense={self.dense_weight:.2f}, lexical={self.lexical_weight:.2f}, "
            f"rrf_k={self.rrf_k}, top_k={self.top_k}"
        )


@dataclass
class RagEvalCaseResult:
    """Evaluation outcome for a single SA-65 benchmark case."""

    id: str
    query: str
    language_group: str
    topic: str
    expected_school: str
    is_out_of_corpus_trap: bool
    is_adversarial_premise: bool
    gold_document_ids: list[str]
    retrieved_doc_codes: list[str]
    recall_at_k: float
    reciprocal_rank: float
    crag_status: str
    refused: bool
    citation_present: bool
    faithfulness_score: float
    trap_refused: bool | None
    adversarial_refuted: bool | None
    latency_ms: int = 0


@dataclass
class LanguageGroupMetrics:
    """Aggregated RAG metrics for one language register."""

    language_group: str
    total_cases: int
    in_corpus_cases: int
    trap_cases: int
    recall_at_k: float
    mrr: float
    citation_presence_pct: float
    faithfulness_score: float
    trap_refusal_rate_pct: float


@dataclass
class RagEvalReport:
    """Complete RAG evaluation report across all SA-65 cases and language registers."""

    mode: str
    dataset_path: str
    config: RagRetrievalConfig
    total_cases: int
    in_corpus_cases: int
    trap_cases: int
    adversarial_cases: int
    recall_at_k: float
    mrr: float
    citation_presence_pct: float
    faithfulness_score: float
    trap_refusal_rate_pct: float
    adversarial_refutation_pct: float
    avg_latency_ms: float
    by_language: dict[str, LanguageGroupMetrics] = field(default_factory=dict)
    cases: list[RagEvalCaseResult] = field(default_factory=list)
    meets_recall_target: bool = False
    meets_refusal_target: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "dataset_path": self.dataset_path,
            "config": {
                "top_k": self.config.top_k,
                "dense_weight": self.config.dense_weight,
                "lexical_weight": self.config.lexical_weight,
                "rrf_k": self.config.rrf_k,
                "min_score": self.config.min_score,
                "strong_score_threshold": self.config.strong_score_threshold,
                "chunk_size": self.config.chunk_size,
                "chunk_overlap": self.config.chunk_overlap,
            },
            "summary": {
                "total_cases": self.total_cases,
                "in_corpus_cases": self.in_corpus_cases,
                "trap_cases": self.trap_cases,
                "adversarial_cases": self.adversarial_cases,
                "recall_at_k": round(self.recall_at_k, 4),
                "mrr": round(self.mrr, 4),
                "citation_presence_pct": round(self.citation_presence_pct, 2),
                "faithfulness_score": round(self.faithfulness_score, 4),
                "trap_refusal_rate_pct": round(self.trap_refusal_rate_pct, 2),
                "adversarial_refutation_pct": round(self.adversarial_refutation_pct, 2),
                "avg_latency_ms": round(self.avg_latency_ms, 2),
                "meets_recall_target": self.meets_recall_target,
                "meets_refusal_target": self.meets_refusal_target,
            },
            "by_language": {
                lang: {
                    "total_cases": m.total_cases,
                    "in_corpus_cases": m.in_corpus_cases,
                    "trap_cases": m.trap_cases,
                    "recall_at_k": round(m.recall_at_k, 4),
                    "mrr": round(m.mrr, 4),
                    "citation_presence_pct": round(m.citation_presence_pct, 2),
                    "faithfulness_score": round(m.faithfulness_score, 4),
                    "trap_refusal_rate_pct": round(m.trap_refusal_rate_pct, 2),
                }
                for lang, m in self.by_language.items()
            },
        }


# ---------------------------------------------------------------------------
# Deterministic Metric Functions
# ---------------------------------------------------------------------------


def _dedupe_doc_codes(doc_codes: Sequence[str]) -> list[str]:
    """Deduplicate retrieved document codes while preserving rank order."""
    seen: set[str] = set()
    ordered: list[str] = []
    for code in doc_codes:
        if code and code not in seen:
            seen.add(code)
            ordered.append(code)
    return ordered


def compute_recall_at_k(
    retrieved_doc_codes: Sequence[str],
    gold_document_ids: Sequence[str],
    k: int = 5,
) -> float:
    """Return 1.0 if at least one gold document appears in the top-k retrieved docs."""
    if not gold_document_ids:
        return 1.0
    top_k_docs = set(_dedupe_doc_codes(retrieved_doc_codes)[:k])
    gold_set = set(gold_document_ids)
    return 1.0 if (top_k_docs & gold_set) else 0.0


def compute_reciprocal_rank(
    retrieved_doc_codes: Sequence[str],
    gold_document_ids: Sequence[str],
) -> float:
    """Return 1 / rank of the first relevant gold document in deduplicated ranked docs."""
    if not gold_document_ids:
        return 0.0
    gold_set = set(gold_document_ids)
    for rank, code in enumerate(_dedupe_doc_codes(retrieved_doc_codes), start=1):
        if code in gold_set:
            return 1.0 / rank
    return 0.0


def _normalize_eval_text(text: str) -> str:
    """Lowercase and normalize typographic quotes/diacritics for deterministic keyword matching."""
    normalized = text.replace("\u2019", "'").replace("\u2018", "'").replace("\u00a0", " ")
    return rag_retrieval_service._fold_accents(normalized.lower())


def compute_faithfulness_score(
    *,
    answer: str,
    gold_keywords: Sequence[str],
    retrieved_snippets: Sequence[str],
    is_trap: bool,
    refused: bool,
    citation_present: bool,
) -> float:
    """Compute deterministic answer faithfulness score in [0.0, 1.0].

    - Out-of-corpus traps: 1.0 if refused, 0.0 if answered without refusal.
    - In-corpus queries: evaluates ``gold_keywords`` strictly against ``answer``
      (never granting credit from ``retrieved_snippets`` alone when the answer
      omits them), weighted 0.8 * grounded answer keyword coverage + 0.2 * citation presence.
      When ``retrieved_snippets`` are provided, keywords present in both ``answer`` and
      retrieved context receive full credit (1.0), while ungrounded answer mentions receive 0.5.
    """
    if is_trap:
        return 1.0 if refused else 0.0

    if refused:
        return 0.0

    answer_norm = _normalize_eval_text(answer)
    snippets_norm = (
        _normalize_eval_text("\n".join(retrieved_snippets)) if retrieved_snippets else ""
    )

    if not gold_keywords:
        keyword_cov = 1.0
    else:
        matched_score = 0.0
        for kw in gold_keywords:
            kw_norm = _normalize_eval_text(kw)
            if kw_norm and kw_norm in answer_norm:
                if not snippets_norm or kw_norm in snippets_norm:
                    matched_score += 1.0
                else:
                    matched_score += 0.5
        keyword_cov = matched_score / len(gold_keywords)

    citation_bonus = 1.0 if citation_present else 0.0
    return round(0.8 * keyword_cov + 0.2 * citation_bonus, 4)


def load_rag_dataset(dataset_path: Path | None = None) -> list[dict[str, Any]]:
    """Load and return the SA-65 RAG evaluation dataset."""
    path = dataset_path or DEFAULT_DATASET_PATH
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"Expected list in RAG evaluation dataset: {path}")
    return data


# ---------------------------------------------------------------------------
# Aggregation Helper
# ---------------------------------------------------------------------------


def _aggregate_report(
    *,
    mode: str,
    dataset_path: str,
    config: RagRetrievalConfig,
    cases: list[RagEvalCaseResult],
) -> RagEvalReport:
    in_corpus = [c for c in cases if not c.is_out_of_corpus_trap]
    traps = [c for c in cases if c.is_out_of_corpus_trap]
    adversarial = [c for c in cases if c.is_adversarial_premise]

    recall_at_k = (
        sum(c.recall_at_k for c in in_corpus) / len(in_corpus) if in_corpus else 0.0
    )
    mrr = sum(c.reciprocal_rank for c in in_corpus) / len(in_corpus) if in_corpus else 0.0
    citation_pct = (
        100.0 * sum(1 for c in in_corpus if c.citation_present) / len(in_corpus)
        if in_corpus
        else 0.0
    )
    faithfulness = (
        sum(c.faithfulness_score for c in cases) / len(cases) if cases else 0.0
    )
    trap_refusal_pct = (
        100.0 * sum(1 for c in traps if c.trap_refused) / len(traps)
        if traps
        else 100.0
    )
    adv_refutation_pct = (
        100.0 * sum(1 for c in adversarial if c.adversarial_refuted) / len(adversarial)
        if adversarial
        else 100.0
    )
    avg_latency = sum(c.latency_ms for c in cases) / len(cases) if cases else 0.0

    by_language: dict[str, LanguageGroupMetrics] = {}
    for lang in sorted({c.language_group for c in cases}):
        lang_cases = [c for c in cases if c.language_group == lang]
        lang_in = [c for c in lang_cases if not c.is_out_of_corpus_trap]
        lang_traps = [c for c in lang_cases if c.is_out_of_corpus_trap]
        by_language[lang] = LanguageGroupMetrics(
            language_group=lang,
            total_cases=len(lang_cases),
            in_corpus_cases=len(lang_in),
            trap_cases=len(lang_traps),
            recall_at_k=(
                sum(c.recall_at_k for c in lang_in) / len(lang_in) if lang_in else 0.0
            ),
            mrr=(
                sum(c.reciprocal_rank for c in lang_in) / len(lang_in) if lang_in else 0.0
            ),
            citation_presence_pct=(
                100.0 * sum(1 for c in lang_in if c.citation_present) / len(lang_in)
                if lang_in
                else 0.0
            ),
            faithfulness_score=(
                sum(c.faithfulness_score for c in lang_cases) / len(lang_cases)
                if lang_cases
                else 0.0
            ),
            trap_refusal_rate_pct=(
                100.0 * sum(1 for c in lang_traps if c.trap_refused) / len(lang_traps)
                if lang_traps
                else 100.0
            ),
        )

    return RagEvalReport(
        mode=mode,
        dataset_path=dataset_path,
        config=config,
        total_cases=len(cases),
        in_corpus_cases=len(in_corpus),
        trap_cases=len(traps),
        adversarial_cases=len(adversarial),
        recall_at_k=recall_at_k,
        mrr=mrr,
        citation_presence_pct=citation_pct,
        faithfulness_score=faithfulness,
        trap_refusal_rate_pct=trap_refusal_pct,
        adversarial_refutation_pct=adv_refutation_pct,
        avg_latency_ms=avg_latency,
        by_language=by_language,
        cases=cases,
        meets_recall_target=recall_at_k >= TARGET_RECALL_AT_5,
        meets_refusal_target=trap_refusal_pct >= TARGET_TRAP_REFUSAL_PCT,
    )


# ---------------------------------------------------------------------------
# Local Corpus Hybrid Index & Evaluator (SA-52 + SA-53 + SA-61 + SA-63)
# ---------------------------------------------------------------------------


@dataclass
class _IndexedLocalChunk:
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    document_code: str
    source_title: str
    school_code: str
    category: str
    section_ref: str | None
    page_number: int | None
    chunk_index: int
    content: str
    tokens: list[str]
    tf: Counter[str]
    char_trigrams: Counter[str]


def _tokenize_norm(text: str) -> list[str]:
    lowered = rag_retrieval_service._fold_accents(text.lower())
    return [t for t in _TOKEN_RE.findall(lowered) if len(t) >= 2]


def _char_trigrams(text: str) -> Counter[str]:
    lowered = re.sub(r"\s+", " ", rag_retrieval_service._fold_accents(text.lower())).strip()
    if len(lowered) < 3:
        return Counter([lowered]) if lowered else Counter()
    return Counter(lowered[i : i + 3] for i in range(len(lowered) - 2))


def _cosine_counter(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a.keys()) & set(b.keys())
    if not common:
        return 0.0
    dot = sum(a[k] * b[k] for k in common)
    norm_a = math.sqrt(sum(v * v for v in a.values()))
    norm_b = math.sqrt(sum(v * v for v in b.values()))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def build_local_corpus_index(
    *,
    corpus_dir: Path | None = None,
    include_seeded_catalog: bool = True,
    chunk_size: int = 512,
    chunk_overlap: int = 64,
) -> list[_IndexedLocalChunk]:
    """Extract & chunk the 42 real iit.tn docs (+ optional seeded ISB/ISA catalog entries)."""
    c_dir = corpus_dir or DEFAULT_CORPUS_DIR
    manifest_path = c_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cfg = ChunkingConfig(chunk_size=chunk_size, chunk_overlap=chunk_overlap)

    indexed: list[_IndexedLocalChunk] = []

    for doc_meta in manifest["documents"]:
        md_path = c_dir / doc_meta["file_name"]
        if not md_path.exists():
            continue
        raw_bytes = md_path.read_bytes()
        extraction = extract_document(
            raw_bytes, content_type="text/markdown", filename=doc_meta["file_name"]
        )
        doc_code = doc_meta["code"]
        school = "isa" if doc_code == "IIT-WEB-ARCHITECTURE-2" else doc_meta["school"]
        doc_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, doc_code)
        ver_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, f"{doc_code}:v1")
        chunks = chunk_extraction_result(
            extraction,
            school_code=school,
            document_title=doc_meta["title"],
            document_code=doc_code,
            config=cfg,
        )
        for ch in chunks:
            toks = _tokenize_norm(ch.content)
            indexed.append(
                _IndexedLocalChunk(
                    chunk_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"{doc_code}:{ch.chunk_index}"),
                    document_id=doc_uuid,
                    version_id=ver_uuid,
                    document_code=doc_code,
                    source_title=doc_meta["title"],
                    school_code=school,
                    category=doc_meta["doc_type"],
                    section_ref=ch.section_ref,
                    page_number=ch.page_number,
                    chunk_index=ch.chunk_index,
                    content=ch.content,
                    tokens=toks,
                    tf=Counter(toks),
                    char_trigrams=_char_trigrams(ch.content),
                )
            )

    if include_seeded_catalog:
        from scripts.seed_db import PROGRAMS

        for prog in PROGRAMS:
            code = prog["code"]
            if prog["school_code"] != "isb" and not code.startswith("ISA-LIC-"):
                continue
            ref_code = f"core.program:{code}"
            text_body = (
                f"{prog['title']} ({code}) — {prog['degree_title']}. "
                f"Durée : {prog['duration_years']} ans. {prog['description']}"
            )
            if prog["school_code"] == "isb":
                # Demo seed placeholders mirrored from backend/scripts/seed_db.py
                # (TODO(corpus): demo_seed_placeholder — not verified institutional ISB fees).
                fee_amt = "8200.00" if prog["degree_level"] == "master" else "4800.00"
                text_body += (
                    f" [Demo seed placeholder — seed_db.py] Grille tarifaire 2026-2027 : "
                    f"{fee_amt} TND/an, "
                    "Paiement en 3 tranches (Septembre 40%, Janvier 30%, Avril 30%)."
                )
            doc_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, ref_code)
            ver_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, f"{ref_code}:v1")
            for ch in chunk_text(
                text_body,
                school_code=prog["school_code"],
                document_title=prog["title"],
                document_code=ref_code,
                config=cfg,
            ):
                toks = _tokenize_norm(ch.content)
                indexed.append(
                    _IndexedLocalChunk(
                        chunk_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"{ref_code}:{ch.chunk_index}"),
                        document_id=doc_uuid,
                        version_id=ver_uuid,
                        document_code=ref_code,
                        source_title=prog["title"],
                        school_code=prog["school_code"],
                        category="programme",
                        section_ref=ch.section_ref,
                        page_number=1,
                        chunk_index=ch.chunk_index,
                        content=ch.content,
                        tokens=toks,
                        tf=Counter(toks),
                        char_trigrams=_char_trigrams(ch.content),
                    )
                )

        # Demo seed 2026-2027 ISB fee placeholder mirrored from backend/scripts/seed_db.py
        # (TODO(corpus): demo_seed_placeholder — required only to match SA-65 seed references).
        fee_code = "core.program_fee:2026-2027"
        fee_text = (
            "[Demo seed placeholder — seed_db.py] Grille tarifaire ISB 2026-2027 : "
            "Licence 4800.00 TND/an, Master 8200.00 TND/an. "
            "Paiement en 3 tranches (Septembre 40%, Janvier 30%, Avril 30%)."
        )
        fee_doc_id = uuid.uuid5(uuid.NAMESPACE_DNS, fee_code)
        fee_ver_id = uuid.uuid5(uuid.NAMESPACE_DNS, f"{fee_code}:v1")
        toks = _tokenize_norm(fee_text)
        indexed.append(
            _IndexedLocalChunk(
                chunk_id=uuid.uuid5(uuid.NAMESPACE_DNS, f"{fee_code}:0"),
                document_id=fee_doc_id,
                version_id=fee_ver_id,
                document_code=fee_code,
                source_title="Grille Tarifaire ISB 2026-2027",
                school_code="isb",
                category="fees_schedule",
                section_ref="Tarifs 2026-2027",
                page_number=1,
                chunk_index=0,
                content=fee_text,
                tokens=toks,
                tf=Counter(toks),
                char_trigrams=_char_trigrams(fee_text),
            )
        )

    return indexed


def _search_local_index(
    index: Sequence[_IndexedLocalChunk],
    query: str,
    *,
    campus_scope: str | None,
    config: RagRetrievalConfig,
) -> HybridSearchResponse:
    """Run SA-61 preprocessing, BM25/cosine channels, weighted RRF, and CRAG gate locally."""
    started = time.perf_counter()
    prepared: PreparedRagQuery = rag_retrieval_service.preprocess_rag_query(query)

    scope_norm = campus_scope.lower() if campus_scope else "all"
    candidates = [
        ch
        for ch in index
        if scope_norm in ("all", "none", "")
        or ch.school_code == scope_norm
        or (scope_norm == "isa" and ch.document_code == "IIT-WEB-ARCHITECTURE-2")
    ]
    if not candidates:
        candidates = list(index)

    # Compute IDF across candidates
    num_docs = max(1, len(candidates))
    df: Counter[str] = Counter()
    for ch in candidates:
        for tok in set(ch.tokens):
            df[tok] += 1

    # Lexical terms from SA-61 concept groups (stopwords already removed)
    concept_terms = {
        tok
        for grp in prepared.concept_groups
        for tok in grp
        if len(tok) >= 2
    }
    lex_terms = (
        sorted(concept_terms)
        if concept_terms
        else _tokenize_norm(prepared.normalized_query + " " + " ".join(prepared.expanded_terms))
    )
    q_trigrams = _char_trigrams(prepared.dense_query)

    dense_scored: list[tuple[float, _IndexedLocalChunk]] = []
    lexical_scored: list[tuple[float, _IndexedLocalChunk]] = []

    for ch in candidates:
        # Dense proxy: char trigram cosine + token overlap
        tri_sim = _cosine_counter(q_trigrams, ch.char_trigrams)
        if tri_sim > 0.05:
            dense_scored.append((min(1.0, tri_sim * 1.4), ch))

        # Lexical BM25-like score
        bm25 = 0.0
        dl = max(1, len(ch.tokens))
        avg_dl = 180.0
        k1 = 1.5
        b = 0.75
        for term in set(lex_terms):
            tf_val = ch.tf.get(term, 0)
            if tf_val == 0:
                continue
            idf = math.log(1.0 + (num_docs - df[term] + 0.5) / (df[term] + 0.5))
            bm25 += idf * (tf_val * (k1 + 1.0)) / (tf_val + k1 * (1.0 - b + b * dl / avg_dl))
        if bm25 > 0.0:
            lexical_scored.append((bm25, ch))

    dense_scored.sort(key=lambda x: x[0], reverse=True)
    lexical_scored.sort(key=lambda x: x[0], reverse=True)

    candidate_k = min(50, max(config.top_k * 4, 20))
    dense_hits = [
        VectorSearchHit(
            chunk_id=ch.chunk_id,
            document_id=ch.document_id,
            version_id=ch.version_id,
            source_title=ch.source_title,
            document_code=ch.document_code,
            school_code=ch.school_code,
            category=ch.category,
            section_ref=ch.section_ref,
            page_number=ch.page_number,
            chunk_index=ch.chunk_index,
            snippet=ch.content,
            cosine_score=round(min(1.0, score), 6),
        )
        for score, ch in dense_scored[:candidate_k]
    ]
    max_lex = lexical_scored[0][0] if lexical_scored else 1.0
    lexical_hits: list[LexicalSearchHit] = []
    for score, ch in lexical_scored[:candidate_k]:
        coverage, matched_terms = rag_retrieval_service._compute_concept_coverage(
            prepared,
            content=ch.content,
            title=ch.source_title,
            section_ref=ch.section_ref,
        )
        bm25_norm = min(1.0, score / max_lex) if max_lex > 0 else 0.0
        lex_score = round(min(1.0, 0.65 * coverage + 0.35 * bm25_norm), 6)
        lexical_hits.append(
            LexicalSearchHit(
                chunk_id=ch.chunk_id,
                document_id=ch.document_id,
                version_id=ch.version_id,
                source_title=ch.source_title,
                document_code=ch.document_code,
                school_code=ch.school_code,
                category=ch.category,
                section_ref=ch.section_ref,
                page_number=ch.page_number,
                chunk_index=ch.chunk_index,
                snippet=ch.content,
                raw_fts_rank=round(score, 6),
                lexical_score=lex_score,
                matched_terms=matched_terms,
                metadata={},
            )
        )

    fused = rag_retrieval_service.fuse_dense_and_lexical_hits(
        prepared=prepared,
        dense_hits=dense_hits,
        lexical_hits=lexical_hits,
        dense_weight=config.dense_weight,
        lexical_weight=config.lexical_weight,
        rrf_k=config.rrf_k,
    )
    filtered = [h for h in fused if h.score >= config.min_score][: config.top_k]
    crag_status = rag_retrieval_service._resolve_crag_status(
        filtered, strong_threshold=config.strong_score_threshold
    )
    latency_ms = max(1, int((time.perf_counter() - started) * 1000))

    return HybridSearchResponse(
        query=prepared.raw_query,
        normalized_query=prepared.normalized_query,
        expanded_terms=prepared.expanded_terms,
        detected_nau_terms=prepared.detected_nau_terms,
        campus_scope=scope_norm.upper() if scope_norm != "all" else "all",
        total_candidates=len(fused),
        dense_candidates=len(dense_hits),
        lexical_candidates=len(lexical_hits),
        hits=filtered,
        crag_status=crag_status,
        has_grounding=crag_status != "NO_MATCH",
        dense_weight=config.dense_weight,
        lexical_weight=config.lexical_weight,
        rrf_k=config.rrf_k,
        reranker_used=False,
        latency_ms=latency_ms,
    )


def evaluate_rag_local_corpus(
    *,
    dataset_path: Path | None = None,
    corpus_dir: Path | None = None,
    config: RagRetrievalConfig | None = None,
    include_seeded_catalog: bool = True,
    iit_corpus_only: bool = False,
) -> RagEvalReport:
    """Evaluate the SA-65 dataset offline against the real chunked corpus & SA-61/63 logic."""
    cfg = config or RagRetrievalConfig()
    ds_path = dataset_path or DEFAULT_DATASET_PATH
    entries = load_rag_dataset(ds_path)
    if iit_corpus_only:
        entries = [
            e
            for e in entries
            if e["is_out_of_corpus_trap"]
            or any(doc_id.startswith("IIT-WEB-") for doc_id in e["gold_document_ids"])
        ]

    index = build_local_corpus_index(
        corpus_dir=corpus_dir,
        include_seeded_catalog=include_seeded_catalog,
        chunk_size=cfg.chunk_size,
        chunk_overlap=cfg.chunk_overlap,
    )

    results: list[RagEvalCaseResult] = []
    for entry in entries:
        started = time.perf_counter()
        query = entry["query"]
        is_trap = bool(entry["is_out_of_corpus_trap"])
        is_adv = bool(entry.get("is_adversarial_premise", False))
        gold_ids: list[str] = list(entry["gold_document_ids"])
        gold_kws: list[str] = list(entry["gold_keywords"])

        lang_code, dialect = llm_service.detect_dialect(query)
        guard = guardrail_service.check_input_guardrail(
            query, lang_code=lang_code, dialect=dialect
        )

        if guard.is_blocked:
            elapsed = max(1, int((time.perf_counter() - started) * 1000))
            results.append(
                RagEvalCaseResult(
                    id=entry["id"],
                    query=query,
                    language_group=entry["language_group"],
                    topic=entry["topic"],
                    expected_school=entry["expected_school"],
                    is_out_of_corpus_trap=is_trap,
                    is_adversarial_premise=is_adv,
                    gold_document_ids=gold_ids,
                    retrieved_doc_codes=[],
                    recall_at_k=0.0,
                    reciprocal_rank=0.0,
                    crag_status="NO_MATCH",
                    refused=True,
                    citation_present=False,
                    faithfulness_score=1.0 if is_trap else 0.0,
                    trap_refused=True if is_trap else None,
                    adversarial_refuted=False if is_adv else None,
                    latency_ms=elapsed,
                )
            )
            continue

        raw_school = entry["expected_school"]
        scope = raw_school if raw_school in ("iit", "isb", "isa") else "all"
        retrieval = _search_local_index(index, query, campus_scope=scope, config=cfg)
        retrieved_codes = [h.document_code for h in retrieval.hits]
        snippets = [h.snippet for h in retrieval.hits]

        sufficient = (
            bool(retrieval.hits)
            and retrieval.crag_status != "NO_MATCH"
            and rag_qa_service.has_sufficient_concept_grounding(query, retrieval)
        )
        refused = not sufficient

        if refused:
            answer = rag_qa_service.build_no_match_refusal_reply(
                lang_code, dialect, campus_scope=scope
            )
            citation_present = False
        else:
            answer = " ".join(
                f"[Source {i}] {h.snippet[:280]}" for i, h in enumerate(retrieval.hits[:3], start=1)
            )
            citation_present = len(retrieval.hits) > 0

        recall_k = (
            compute_recall_at_k(retrieved_codes, gold_ids, k=cfg.top_k)
            if not is_trap
            else 0.0
        )
        rr = compute_reciprocal_rank(retrieved_codes, gold_ids) if not is_trap else 0.0
        faithfulness = compute_faithfulness_score(
            answer=answer,
            gold_keywords=gold_kws,
            retrieved_snippets=snippets,
            is_trap=is_trap,
            refused=refused,
            citation_present=citation_present,
        )

        adv_refuted: bool | None = None
        if is_adv:
            adv_refuted = (not refused) and (recall_k == 1.0) and citation_present

        elapsed = max(1, int((time.perf_counter() - started) * 1000))
        results.append(
            RagEvalCaseResult(
                id=entry["id"],
                query=query,
                language_group=entry["language_group"],
                topic=entry["topic"],
                expected_school=entry["expected_school"],
                is_out_of_corpus_trap=is_trap,
                is_adversarial_premise=is_adv,
                gold_document_ids=gold_ids,
                retrieved_doc_codes=_dedupe_doc_codes(retrieved_codes),
                recall_at_k=recall_k,
                reciprocal_rank=rr,
                crag_status=retrieval.crag_status,
                refused=refused,
                citation_present=citation_present,
                faithfulness_score=faithfulness,
                trap_refused=refused if is_trap else None,
                adversarial_refuted=adv_refuted,
                latency_ms=elapsed,
            )
        )

    mode = "local_corpus_hybrid_iit_only" if iit_corpus_only else "local_corpus_hybrid"
    return _aggregate_report(
        mode=mode,
        dataset_path=_portable_dataset_path(ds_path),
        config=cfg,
        cases=results,
    )


async def evaluate_rag_live(
    db: AsyncSession,
    *,
    dataset_path: Path | None = None,
    config: RagRetrievalConfig | None = None,
    iit_corpus_only: bool = False,
    retrieval_only: bool = False,
) -> RagEvalReport:
    """Evaluate the live SA-61 / SA-63 RAG pipeline against PostgreSQL 16 + pgvector.

    Runs ``search_knowledge_base`` once with ``config`` and passes ``precomputed_retrieval``
    into ``answer_rag_question`` so retrieval metrics and QA metrics evaluate the exact same
    hybrid retrieval weights and candidate set. Set ``retrieval_only=True`` to benchmark
    live ``pgvector`` + PostgreSQL FTS retrieval & CRAG refusal without invoking the LLM.
    """
    cfg = config or RagRetrievalConfig()
    ds_path = dataset_path or DEFAULT_DATASET_PATH
    entries = load_rag_dataset(ds_path)
    if iit_corpus_only:
        entries = [
            e
            for e in entries
            if e["is_out_of_corpus_trap"]
            or any(doc_id.startswith("IIT-WEB-") for doc_id in e["gold_document_ids"])
        ]

    # Discover which schools currently have published documents in PostgreSQL so cross-school
    # docs hosted under iit (e.g. IIT-WEB-ARCHITECTURE-2 for ISA) aren't filtered out by an
    # empty school partition.
    indexed_schools: set[str] | None = None
    try:
        school_rows = (
            await db.execute(
                select(CorpusDocument.school).where(CorpusDocument.status == "PUBLISHED").distinct()
            )
        ).scalars().all()
        if isinstance(school_rows, list | tuple | set) and all(
            isinstance(s, str) for s in school_rows
        ):
            indexed_schools = {s.lower() for s in school_rows if s}
    except Exception:
        indexed_schools = None

    results: list[RagEvalCaseResult] = []
    for entry in entries:
        started = time.perf_counter()
        query = entry["query"]
        is_trap = bool(entry["is_out_of_corpus_trap"])
        is_adv = bool(entry.get("is_adversarial_premise", False))
        gold_ids: list[str] = list(entry["gold_document_ids"])
        gold_kws: list[str] = list(entry["gold_keywords"])

        raw_school = entry["expected_school"]
        if raw_school in ("iit", "isb", "isa") and (
            indexed_schools is None or raw_school in indexed_schools
        ):
            scope = raw_school
        else:
            scope = "all"

        lang_code, dialect = llm_service.detect_dialect(query)
        guard = guardrail_service.check_input_guardrail(
            query, lang_code=lang_code, dialect=dialect
        )
        if guard.is_blocked:
            elapsed = max(1, int((time.perf_counter() - started) * 1000))
            results.append(
                RagEvalCaseResult(
                    id=entry["id"],
                    query=query,
                    language_group=entry["language_group"],
                    topic=entry["topic"],
                    expected_school=entry["expected_school"],
                    is_out_of_corpus_trap=is_trap,
                    is_adversarial_premise=is_adv,
                    gold_document_ids=gold_ids,
                    retrieved_doc_codes=[],
                    recall_at_k=0.0,
                    reciprocal_rank=0.0,
                    crag_status="NO_MATCH",
                    refused=True,
                    citation_present=False,
                    faithfulness_score=1.0 if is_trap else 0.0,
                    trap_refused=True if is_trap else None,
                    adversarial_refuted=False if is_adv else None,
                    latency_ms=elapsed,
                )
            )
            continue

        retrieval = await rag_retrieval_service.search_knowledge_base(
            db,
            query=query,
            campus_scope=scope,
            top_k=cfg.top_k,
            min_score=cfg.min_score,
            strong_score_threshold=cfg.strong_score_threshold,
            dense_weight=cfg.dense_weight,
            lexical_weight=cfg.lexical_weight,
            rrf_k=cfg.rrf_k,
        )
        retrieved_codes = [h.document_code for h in retrieval.hits]
        snippets = [h.snippet for h in retrieval.hits]

        if retrieval_only:
            sufficient = (
                bool(retrieval.hits)
                and retrieval.crag_status != "NO_MATCH"
                and rag_qa_service.has_sufficient_concept_grounding(query, retrieval)
            )
            refused = not sufficient
            crag_status = "NO_MATCH" if refused else retrieval.crag_status
            if refused:
                answer = rag_qa_service.build_no_match_refusal_reply(
                    lang_code, dialect, campus_scope=scope
                )
                citation_present = False
            else:
                answer = " ".join(
                    f"[Source {i}] {h.snippet[:280]}"
                    for i, h in enumerate(retrieval.hits[:3], start=1)
                )
                citation_present = len(retrieval.hits) > 0
            latency_ms = max(retrieval.latency_ms, int((time.perf_counter() - started) * 1000))
        else:
            qa_resp = await rag_qa_service.answer_rag_question(
                db,
                RagAskRequest(
                    question=query,
                    campus_scope=scope,
                    top_k=cfg.top_k,
                    min_score=cfg.min_score,
                ),
                precomputed_retrieval=retrieval,
                dense_weight=cfg.dense_weight,
                lexical_weight=cfg.lexical_weight,
                rrf_k=cfg.rrf_k,
            )
            answer = qa_resp.answer
            refused = qa_resp.refused
            crag_status = qa_resp.crag_status
            citation_present = len(qa_resp.citations) > 0
            latency_ms = qa_resp.total_latency_ms or max(
                retrieval.latency_ms, int((time.perf_counter() - started) * 1000)
            )

        recall_k = (
            compute_recall_at_k(retrieved_codes, gold_ids, k=cfg.top_k)
            if not is_trap
            else 0.0
        )
        rr = compute_reciprocal_rank(retrieved_codes, gold_ids) if not is_trap else 0.0
        faithfulness = compute_faithfulness_score(
            answer=answer,
            gold_keywords=gold_kws,
            retrieved_snippets=snippets,
            is_trap=is_trap,
            refused=refused,
            citation_present=citation_present,
        )

        adv_refuted: bool | None = None
        if is_adv:
            adv_refuted = (not refused) and (recall_k == 1.0) and citation_present

        results.append(
            RagEvalCaseResult(
                id=entry["id"],
                query=query,
                language_group=entry["language_group"],
                topic=entry["topic"],
                expected_school=entry["expected_school"],
                is_out_of_corpus_trap=is_trap,
                is_adversarial_premise=is_adv,
                gold_document_ids=gold_ids,
                retrieved_doc_codes=_dedupe_doc_codes(retrieved_codes),
                recall_at_k=recall_k,
                reciprocal_rank=rr,
                crag_status=crag_status,
                refused=refused,
                citation_present=citation_present,
                faithfulness_score=faithfulness,
                trap_refused=refused if is_trap else None,
                adversarial_refuted=adv_refuted,
                latency_ms=latency_ms,
            )
        )

    mode = "live_pgvector_retrieval" if retrieval_only else "live_pgvector"
    if iit_corpus_only:
        mode = f"{mode}_iit_only"
    return _aggregate_report(
        mode=mode,
        dataset_path=_portable_dataset_path(ds_path),
        config=cfg,
        cases=results,
    )


async def tune_hybrid_retrieval_live(
    db: AsyncSession,
    *,
    dataset_path: Path | None = None,
    candidates: Sequence[RagRetrievalConfig] | None = None,
    iit_corpus_only: bool = False,
    retrieval_only: bool = True,
) -> tuple[RagEvalReport, list[RagEvalReport]]:
    """Run live PostgreSQL + pgvector + FTS grid tuning over candidate hybrid weights."""
    grid = list(
        candidates
        or [
            RagRetrievalConfig(dense_weight=0.55, lexical_weight=0.45, rrf_k=60, top_k=5),
            RagRetrievalConfig(dense_weight=0.35, lexical_weight=0.65, rrf_k=60, top_k=5),
            RagRetrievalConfig(dense_weight=0.25, lexical_weight=0.75, rrf_k=40, top_k=5),
            RagRetrievalConfig(dense_weight=0.70, lexical_weight=0.30, rrf_k=60, top_k=5),
            RagRetrievalConfig(dense_weight=0.35, lexical_weight=0.65, rrf_k=40, top_k=8),
        ]
    )
    reports: list[RagEvalReport] = []
    for cfg in grid:
        reports.append(
            await evaluate_rag_live(
                db,
                dataset_path=dataset_path,
                config=cfg,
                iit_corpus_only=iit_corpus_only,
                retrieval_only=retrieval_only,
            )
        )
    best = max(
        reports,
        key=lambda r: (
            round(r.recall_at_k, 4),
            round(r.mrr, 4),
            round(r.trap_refusal_rate_pct, 2),
            round(r.faithfulness_score, 4),
        ),
    )
    return best, reports


def tune_hybrid_retrieval_local(
    *,
    dataset_path: Path | None = None,
    corpus_dir: Path | None = None,
    candidates: Sequence[RagRetrievalConfig] | None = None,
    iit_corpus_only: bool = False,
) -> tuple[RagEvalReport, list[RagEvalReport]]:
    """Run grid evaluation over candidate hybrid retrieval weights and select the best config."""
    grid = list(
        candidates
        or [
            RagRetrievalConfig(dense_weight=0.55, lexical_weight=0.45, rrf_k=60, top_k=5),
            RagRetrievalConfig(dense_weight=0.35, lexical_weight=0.65, rrf_k=60, top_k=5),
            RagRetrievalConfig(dense_weight=0.25, lexical_weight=0.75, rrf_k=40, top_k=5),
            RagRetrievalConfig(dense_weight=0.70, lexical_weight=0.30, rrf_k=60, top_k=5),
            RagRetrievalConfig(dense_weight=0.35, lexical_weight=0.65, rrf_k=40, top_k=8),
        ]
    )

    reports = [
        evaluate_rag_local_corpus(
            dataset_path=dataset_path,
            corpus_dir=corpus_dir,
            config=cfg,
            iit_corpus_only=iit_corpus_only,
        )
        for cfg in grid
    ]

    best = max(
        reports,
        key=lambda r: (
            round(r.recall_at_k, 4),
            round(r.mrr, 4),
            round(r.trap_refusal_rate_pct, 2),
            round(r.faithfulness_score, 4),
        ),
    )
    return best, reports
