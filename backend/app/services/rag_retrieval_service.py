"""Hybrid RAG document retrieval engine (1.2_Librarian retrieval core — SA-61).

Deterministic code component (NOT an AI agent):
- Pre-processes multilingual queries (French, Modern Standard Arabic, Tunisian Derja,
  and Arabizi) via ``arabizi_normalizer`` + non-hallucinatory bilingual academic term
  expansion (strictly linguistic search expansion — never invents institutional facts).
- Executes dual-channel retrieval over active, published ``knowledge.chunks``:
  1. Dense semantic search via ``pgvector`` HNSW cosine similarity (``SA-54``).
  2. Lexical full-text search via PostgreSQL ``TSVECTOR`` (``content_tsv`` GIN index)
     and ``ts_rank_cd`` with concept-group coverage and NAU official acronym boosting
     (``GLID``, ``SDIA``, ``ARSI``, ``Passerelle``, ``Prépa``, ``IIT``, ``ISB``, ``ISA``).
- Fuses both ranked lists via weighted Reciprocal Rank Fusion (RRF), optionally applies
  a Cross-Encoder reranking hook (``BAAI/bge-reranker-v2-m3``), and enforces a Corrective
  RAG (CRAG) relevance gate (``GROUNDED`` | ``LOW_CONFIDENCE`` | ``NO_MATCH``) so
  downstream ``SA-62`` / ``SA-63`` prompt builders never hallucinate on out-of-corpus traps.
"""

from __future__ import annotations

import inspect
import logging
import re
import time
import unicodedata
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field
from sqlalchemy import func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.documents_rag import CorpusDocument, KnowledgeChunk
from app.services.arabizi_normalizer import (
    DialectQueryExpansion,
    expand_dialect_query_for_rag,
)
from app.services.embedding_service import (
    VectorSearchHit,
    _normalize_school_filter,
    search_chunks_dense,
)

logger = logging.getLogger(__name__)

CragStatus = Literal["GROUNDED", "LOW_CONFIDENCE", "NO_MATCH"]
RerankCallable = Callable[
    [str, Sequence[str]],
    Sequence[float] | Awaitable[Sequence[float]],
]

# Official regulatory/policy corpus categories scoped to vector RAG (BDV) when BDR handles
# structured catalog, pricing, prerequisite, and dossier lookups via SQL tools.
REGULATORY_RAG_CATEGORIES: tuple[str, ...] = (
    "reglement",
    "admission_rules",
    "equivalence_grid",
    "faq",
)

# Official NAU / SmartCampus domain acronyms & institutional terms (Issue #65 / SA-61)
NAU_OFFICIAL_TERMS: frozenset[str] = frozenset(
    {
        "glid",
        "sdia",
        "arsi",
        "passerelle",
        "prepa",
        "preparatoire",
        "iit",
        "isb",
        "isa",
        "nau",
        "lmd",
        "ingenieur",
        "licence",
        "master",
        "architecture",
    }
)

# High-specificity acronyms whose exact verbatim presence strongly anchors relevance
NAU_HIGH_SPECIFICITY_ACRONYMS: frozenset[str] = frozenset(
    {
        "glid",
        "sdia",
        "arsi",
        "passerelle",
        "prepa",
        "preparatoire",
        "iit",
        "isb",
        "isa",
        "nau",
        "lmd",
    }
)

# Strictly linguistic bilingual dictionary (Arabic / Derja / Arabizi / unaccented FR -> FR).
# Contains NO institutional facts, fees, thresholds, or deadlines — only lexical equivalents
# so cross-lingual & unaccented queries match official French documents in ``knowledge.chunks``
# (PostgreSQL ``to_tsvector('french', ...)`` preserves French accents during stemming).
MULTILINGUAL_SEARCH_SYNONYMS: dict[str, tuple[str, ...]] = {
    # Engineering & tracks
    "هندسة": ("ingénieur", "génie"),
    "مهندس": ("ingénieur", "génie"),
    "انجينيور": ("ingénieur", "génie"),
    "أنجينيور": ("ingénieur", "génie"),
    "ingenieur": ("ingénieur", "génie"),
    "ingenieurs": ("ingénieur", "génie"),
    "genie": ("génie", "ingénieur"),
    "اعلامية": ("informatique",),
    "إعلامية": ("informatique",),
    "انفورماتيك": ("informatique",),
    "أنفورماتيك": ("informatique",),
    "info": ("informatique",),
    "ميكانيك": ("mécanique",),
    "ميكانيكية": ("mécanique",),
    "mecanique": ("mécanique",),
    "مدنية": ("civil",),
    "مدني": ("civil",),
    "سيفيل": ("civil",),
    "صناعية": ("industriel",),
    "صناعي": ("industriel",),
    "طاقوية": ("énergétique",),
    "طاقة": ("énergétique",),
    "energetique": ("énergétique",),
    "procedes": ("procédés",),
    "معمارية": ("architecture",),
    "عمارة": ("architecture",),
    "ارشيتكتور": ("architecture",),
    "أرشيتكتور": ("architecture",),
    "اركيتكتور": ("architecture",),
    "أركيتكتور": ("architecture",),
    # Degrees & cycles
    "بريبا": ("prépa", "préparatoire"),
    "تحضيرية": ("prépa", "préparatoire"),
    "تحضيري": ("prépa", "préparatoire"),
    "prepa": ("prépa", "préparatoire"),
    "preparatoire": ("préparatoire", "prépa"),
    "ليسونس": ("licence",),
    "اجازة": ("licence",),
    "إجازة": ("licence",),
    "ماستر": ("master",),
    "ماجستير": ("master",),
    "باسرال": ("passerelle",),
    "باسريل": ("passerelle",),
    "جسور": ("passerelle",),
    "باك": ("bac", "baccalauréat"),
    "بكالوريا": ("bac", "baccalauréat"),
    "baccalaureat": ("baccalauréat", "bac"),
    # Specializations & business
    "تسيير": ("gestion", "management", "business"),
    "بيزنس": ("business", "management"),
    "مالية": ("finance",),
    "محاسبة": ("comptabilité",),
    "comptabilite": ("comptabilité",),
    "تسويق": ("marketing",),
    "داتا": ("data", "sdia", "informatique"),
    "ذكاء": ("intelligence", "artificielle", "sdia"),
    "اصطناعي": ("artificielle", "intelligence", "sdia"),
    "برمجة": ("logiciel", "développement", "glid", "informatique"),
    "تطوير": ("développement", "logiciel", "glid"),
    "developpement": ("développement", "logiciel"),
    "شبكات": ("réseaux", "arsi"),
    "reseaux": ("réseaux", "arsi"),
    "سيبراني": ("cybersécurité", "sécurité", "arsi"),
    "cybersecurite": ("cybersécurité", "sécurité", "arsi"),
    # Admissions & student inquiries
    "تسجيل": ("inscription", "préinscription", "admission"),
    "ترسيم": ("inscription", "admission"),
    "قبول": ("admission", "éligibilité"),
    "eligibilite": ("éligibilité", "admission"),
    "شروط": ("conditions", "admission", "accès"),
    "acces": ("accès", "admission"),
    "مصاريف": ("frais", "scolarité", "tarifs"),
    "معاليم": ("frais", "scolarité", "tarifs"),
    "سوم": ("frais", "scolarité", "tarifs"),
    "scolarite": ("scolarité", "frais"),
    "منحة": ("bourse", "bourses"),
    "منح": ("bourse", "bourses"),
    "المنح": ("bourse", "bourses"),
    "بورس": ("bourse", "bourses"),
    "rembourse": ("remboursement", "frais", "inscription"),
    "rembourser": ("remboursement", "frais", "inscription"),
    "abandonne": ("abandon", "abondon", "remboursement", "inscription"),
    "abandonner": ("abandon", "abondon", "remboursement", "inscription"),
    "شعبة": ("filière", "spécialité", "programme"),
    "شعب": ("filière", "spécialité", "programme"),
    "فيليار": ("filière", "spécialité", "formation"),
    "فيليارات": ("filière", "spécialité", "formation"),
    "تكوين": ("formation", "programme", "filière"),
    "تكوينات": ("formation", "programme", "filière"),
    "نقرا": ("formation", "filière", "études"),
    "قراية": ("formation", "filière", "études"),
    "تنصحني": ("orientation", "filière", "formation"),
    "نصحني": ("orientation", "filière", "formation"),
    "filiere": ("filière", "spécialité"),
    "filieres": ("filière", "spécialité"),
    "اختصاص": ("spécialité", "filière"),
    "اختصاصات": ("spécialité", "filière"),
    "specialite": ("spécialité", "filière"),
    "specialites": ("spécialité", "filière"),
    "افاق": ("débouchés", "métiers", "carrière"),
    "آفاق": ("débouchés", "métiers", "carrière"),
    "debouches": ("débouchés", "métiers"),
    "metiers": ("métiers", "débouchés"),
    "كشف": ("relevé", "notes"),
    "رولفي": ("relevé", "notes"),
    "releve": ("relevé", "notes"),
    "دبلوم": ("diplôme",),
    "شهادة": ("diplôme",),
    "نوتات": ("notes", "moyenne"),
    "معدل": ("moyenne",),
    "صفاقس": ("sfax",),
}

# Conversational stopwords stripped before FTS query building so polite greetings
# never dilute lexical recall or trigger spurious matches.
_CONVERSATIONAL_STOPWORDS: frozenset[str] = frozenset(
    {
        # French function & conversational words
        "le",
        "la",
        "les",
        "un",
        "une",
        "des",
        "du",
        "de",
        "d",
        "l",
        "au",
        "aux",
        "en",
        "et",
        "ou",
        "etant",
        "dans",
        "sur",
        "pour",
        "par",
        "avec",
        "sans",
        "chez",
        "vers",
        "ce",
        "cet",
        "cette",
        "ces",
        "mon",
        "ma",
        "mes",
        "ton",
        "ta",
        "tes",
        "son",
        "sa",
        "ses",
        "notre",
        "votre",
        "vos",
        "leur",
        "leurs",
        "je",
        "tu",
        "il",
        "elle",
        "on",
        "nous",
        "vous",
        "ils",
        "elles",
        "me",
        "te",
        "se",
        "moi",
        "toi",
        "qui",
        "que",
        "quoi",
        "quel",
        "quelle",
        "quels",
        "quelles",
        "comment",
        "combien",
        "quand",
        "pourquoi",
        "est",
        "sont",
        "etre",
        "avoir",
        "ai",
        "as",
        "avez",
        "ont",
        "suis",
        "es",
        "sommes",
        "etes",
        "fait",
        "faire",
        "peut",
        "peux",
        "puis",
        "pouvez",
        "veux",
        "veut",
        "voudrais",
        "souhaite",
        "savoir",
        "connaitre",
        "bonjour",
        "bonsoir",
        "salut",
        "merci",
        "svp",
        "plait",
        "sil",
        "bienvenue",
        "donnez",
        "parlez",
        "expliquez",
        "dire",
        "plus",
        "tout",
        "tous",
        "toutes",
        "tres",
        "bien",
        "aussi",
        "pas",
        "ne",
        "ni",
        "y",
        "a",
        "coutent",
        "trouve",
        "actuellement",
        "maintenant",
        "beaucoup",
        "peu",
        "chaque",
        "seulement",
        # Residual Arabizi connectors
        "3aslema",
        "aslema",
        "3slm",
        "slm",
        "bellehi",
        "blhi",
        "brbi",
        "chnowa",
        "chnoma",
        "chnouma",
        "chnouwa",
        "kifech",
        "kifeh",
        "n7eb",
        "nheb",
        "fama",
        "famach",
        "3la",
        "ala",
        "fel",
        "fi",
        "mel",
        "men",
        "lel",
        "mte3",
        "mta3",
        "bech",
        "bch",
        "walla",
        "wala",
        "tawa",
        "za3ma",
        "3andi",
        "3andkom",
        # Arabic / Derja connectors & greetings
        "في",
        "من",
        "على",
        "الى",
        "إلى",
        "عن",
        "مع",
        "هل",
        "ما",
        "ماذا",
        "كيف",
        "كيفاش",
        "شنوة",
        "شنية",
        "شنيما",
        "قداش",
        "بربي",
        "نحب",
        "نجم",
        "تنجم",
        "فما",
        "متاع",
        "باش",
        "عسلامة",
        "سلام",
        "مرحبا",
        "شكرا",
        "اريد",
        "أريد",
        "معلومات",
        "حول",
        "بخصوص",
    }
)

_RAW_TOKEN_RE = re.compile(r"[A-Za-z0-9\u00C0-\u024F\u0621-\u064A\u0671-\u06D3]+", re.UNICODE)
_SAFE_TSQUERY_TOKEN_RE = re.compile(
    r"^[A-Za-z0-9\u00C0-\u024F\u0621-\u064A\u0671-\u06D3]+$",
    re.UNICODE,
)
_MAX_FTS_TOKENS = 24


class HybridSearchHit(BaseModel):
    """Single ranked passage returned by the hybrid RAG retrieval engine (SA-61)."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    source_document: str
    document_code: str
    school_code: str
    category: str
    section_ref: str | None = None
    page_number: int | None = None
    chunk_index: int
    snippet: str
    score: float = Field(ge=0.0, le=1.0)
    dense_score: float = Field(default=0.0, ge=0.0, le=1.0)
    lexical_score: float = Field(default=0.0, ge=0.0, le=1.0)
    rrf_score: float = Field(default=0.0, ge=0.0)
    acronym_boost: float = Field(default=0.0, ge=0.0)
    rerank_score: float | None = Field(default=None, ge=0.0, le=1.0)
    matched_terms: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def to_chat_context_chunk(self) -> dict[str, Any]:
        """Serialize to dict compatible with ``llm_service._build_citations()`` and SA-62/SA-63."""
        return {
            "id": str(self.chunk_id),
            "chunk_id": str(self.chunk_id),
            "document_id": str(self.document_id),
            "documentTitle": self.source_document,
            "source_document": self.source_document,
            "document_code": self.document_code,
            "school": self.school_code.upper(),
            "school_code": self.school_code,
            "category": self.category,
            "section": self.section_ref,
            "section_ref": self.section_ref,
            "page": self.page_number,
            "page_number": self.page_number,
            "snippet": self.snippet,
            "content": self.snippet,
            "score": self.score,
            "relevance_score": self.score,
        }


class HybridSearchResponse(BaseModel):
    """Structured retrieval response with CRAG grounding status and fusion diagnostics (SA-61)."""

    query: str
    normalized_query: str
    expanded_terms: list[str] = Field(default_factory=list)
    detected_nau_terms: list[str] = Field(default_factory=list)
    campus_scope: str
    total_candidates: int = 0
    dense_candidates: int = 0
    lexical_candidates: int = 0
    hits: list[HybridSearchHit] = Field(default_factory=list)
    crag_status: CragStatus
    has_grounding: bool
    dense_weight: float
    lexical_weight: float
    rrf_k: int
    reranker_used: bool = False
    latency_ms: int = 0

    def to_chat_context_chunks(self) -> list[dict[str, Any]]:
        """Return list of citation-ready passage dicts for ``SA-62`` / ``SA-63`` prompt wiring."""
        return [hit.to_chat_context_chunk() for hit in self.hits]


def format_rag_context_for_prompt(
    chunks: list[Any] | None,
    max_tokens: int = 1500,
) -> str:
    """Delegate prompt formatting & token budgeting (SA-62) to ``llm_service``."""
    from app.services.llm_service import format_rag_context_for_prompt as _fmt

    return _fmt(chunks, max_tokens=max_tokens)


@dataclass(frozen=True)
class PreparedRagQuery:
    """Normalized query representation for dual-channel dense + lexical retrieval."""

    raw_query: str
    normalized_query: str
    dense_query: str
    fts_query_expr: str | None
    fts_tokens: list[str] = field(default_factory=list)
    expanded_terms: list[str] = field(default_factory=list)
    detected_nau_terms: list[str] = field(default_factory=list)
    concept_groups: list[frozenset[str]] = field(default_factory=list)
    dialect_expansion: DialectQueryExpansion | None = None


@dataclass
class LexicalSearchHit:
    """Intermediate PostgreSQL FTS lexical retrieval hit prior to RRF fusion."""

    chunk_id: uuid.UUID
    document_id: uuid.UUID
    version_id: uuid.UUID
    school_code: str
    category: str
    source_title: str
    document_code: str
    section_ref: str | None
    page_number: int | None
    chunk_index: int
    snippet: str
    raw_fts_rank: float
    lexical_score: float
    matched_terms: list[str]
    metadata: dict[str, Any]


def _fold_accents(text: str) -> str:
    """Strip Latin diacritics while keeping Arabic letters intact."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn").lower()


def _tokenize_folded(text: str) -> list[str]:
    """Extract lowercase accent-folded alphanumeric and Arabic tokens."""
    return [_fold_accents(tok) for tok in _RAW_TOKEN_RE.findall(text)]


def _extract_raw_tokens(text: str) -> list[str]:
    return [tok.lower() for tok in _RAW_TOKEN_RE.findall(text)]


def _normalize_arabic_alef(token: str) -> str:
    """Normalize Arabic alef variants for dictionary lookup."""
    return token.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")


def _lookup_multilingual_synonyms(raw_tok: str, folded_tok: str) -> tuple[str, ...] | None:
    """Resolve Arabic (with optional definite article/preposition prefix) or FR synonym lookup."""
    for candidate in (raw_tok, folded_tok, _normalize_arabic_alef(raw_tok)):
        if candidate in MULTILINGUAL_SEARCH_SYNONYMS:
            return MULTILINGUAL_SEARCH_SYNONYMS[candidate]

    # Strip common Arabic prefixes (وال، بال، فال، لل، ال، ب، و، ل) ONLY when the stripped stem
    # matches an explicit dictionary entry, avoiding false-positive stemming.
    if any("\u0600" <= ch <= "\u06ff" for ch in raw_tok):
        norm_ar = _normalize_arabic_alef(raw_tok)
        for prefix in ("وال", "بال", "فال", "لل", "ال", "ب", "و", "ل"):
            if norm_ar.startswith(prefix) and len(norm_ar) - len(prefix) >= 3:
                stem = norm_ar[len(prefix) :]
                if stem in MULTILINGUAL_SEARCH_SYNONYMS:
                    return MULTILINGUAL_SEARCH_SYNONYMS[stem]
    return None


def preprocess_rag_query(query: str) -> PreparedRagQuery:
    """Normalize & bilingually expand multilingual queries (FR/Derja/Arabizi) for RAG (SA-96)."""
    cleaned = query.strip()
    if not cleaned:
        raise ValueError("Search query must be non-empty.")

    # SA-96: Pre-retrieval bilingual Arabizi/Derja query expansion
    dialect_expansion = expand_dialect_query_for_rag(cleaned)
    normalized = dialect_expansion.normalized_french

    raw_tokens = _extract_raw_tokens(normalized)
    meaningful_raw: list[str] = []
    seen_folded: set[str] = set()

    for tok in raw_tokens:
        folded = _fold_accents(tok)
        if len(folded) < 2:
            continue
        if folded in _CONVERSATIONAL_STOPWORDS or tok in _CONVERSATIONAL_STOPWORDS:
            continue
        if folded not in seen_folded:
            seen_folded.add(folded)
            meaningful_raw.append(tok)

    # Fallback if the query consisted exclusively of stopwords
    if not meaningful_raw:
        for tok in raw_tokens:
            folded = _fold_accents(tok)
            if len(folded) >= 2 and folded not in seen_folded:
                seen_folded.add(folded)
                meaningful_raw.append(tok)

    expanded_terms: list[str] = []
    expanded_seen: set[str] = set(seen_folded)
    detected_nau_terms: list[str] = []
    nau_seen: set[str] = set()
    concept_groups: list[frozenset[str]] = []
    fts_tokens: list[str] = []
    fts_seen: set[str] = set()

    def _add_fts_token(candidate: str) -> None:
        if len(fts_tokens) >= _MAX_FTS_TOKENS:
            return
        lowered = candidate.lower()
        if len(lowered) < 2:
            return
        if not _SAFE_TSQUERY_TOKEN_RE.match(lowered):
            return
        if lowered not in fts_seen:
            fts_seen.add(lowered)
            fts_tokens.append(lowered)

    for tok in meaningful_raw:
        folded = _fold_accents(tok)
        group_members: set[str] = {folded}
        _add_fts_token(tok)
        if folded != tok:
            _add_fts_token(folded)

        if folded in NAU_OFFICIAL_TERMS and folded not in nau_seen:
            nau_seen.add(folded)
            detected_nau_terms.append(folded)

        synonyms = _lookup_multilingual_synonyms(tok, folded)
        if synonyms:
            for syn in synonyms:
                syn_folded = _fold_accents(syn)
                group_members.add(syn_folded)
                _add_fts_token(syn)
                if syn_folded != syn:
                    _add_fts_token(syn_folded)
                if syn_folded not in expanded_seen:
                    expanded_seen.add(syn_folded)
                    expanded_terms.append(syn)
                if syn_folded in NAU_OFFICIAL_TERMS and syn_folded not in nau_seen:
                    nau_seen.add(syn_folded)
                    detected_nau_terms.append(syn_folded)

        concept_groups.append(frozenset(group_members))

    # SA-96: Inject canonical French academic keywords from bilingual dialect expansion
    # into FTS tokens & expanded_terms (without diluting pure French/English queries).
    if dialect_expansion.is_dialect_expanded and dialect_expansion.canonical_french_terms:
        for phrase in dialect_expansion.canonical_french_terms:
            for sub_tok in _extract_raw_tokens(phrase):
                sub_folded = _fold_accents(sub_tok)
                if len(sub_folded) < 2 or sub_folded in _CONVERSATIONAL_STOPWORDS:
                    continue
                _add_fts_token(sub_tok)
                if sub_folded != sub_tok:
                    _add_fts_token(sub_folded)
                if sub_folded not in expanded_seen:
                    expanded_seen.add(sub_folded)
                    expanded_terms.append(sub_tok)
                if sub_folded in NAU_OFFICIAL_TERMS and sub_folded not in nau_seen:
                    nau_seen.add(sub_folded)
                    detected_nau_terms.append(sub_folded)

    if dialect_expansion.is_dialect_expanded and dialect_expansion.expanded_bilingual_query:
        dense_query = dialect_expansion.expanded_bilingual_query
        if expanded_terms:
            dense_lower = dense_query.lower()
            extra = [t for t in expanded_terms if t.lower() not in dense_lower]
            if extra:
                dense_query = f"{dense_query} {' '.join(extra)}"
    else:
        dense_query = normalized
        if expanded_terms:
            dense_query = f"{normalized} {' '.join(expanded_terms)}"

    fts_query_expr = " | ".join(fts_tokens) if fts_tokens else None

    return PreparedRagQuery(
        raw_query=cleaned,
        normalized_query=normalized,
        dense_query=dense_query,
        fts_query_expr=fts_query_expr,
        fts_tokens=fts_tokens,
        expanded_terms=expanded_terms,
        detected_nau_terms=detected_nau_terms,
        concept_groups=concept_groups,
        dialect_expansion=dialect_expansion,
    )


def _token_matches_doc(term: str, doc_tokens: set[str]) -> bool:
    """Match exact token or (for Latin words >= 5 chars) shared 5-char stem prefix."""
    if term in doc_tokens:
        return True
    if len(term) >= 5 and term.isascii():
        prefix = term[:5]
        return any(dt.startswith(prefix) for dt in doc_tokens if len(dt) >= 5 and dt.isascii())
    return False


def _compute_concept_coverage(
    prepared: PreparedRagQuery,
    *,
    content: str,
    title: str,
    section_ref: str | None,
) -> tuple[float, list[str]]:
    """Compute fraction of query concept groups matched in chunk content, title, or section."""
    if not prepared.concept_groups:
        return 0.0, []

    combined_text = f"{title} {section_ref or ''} {content}"
    doc_tokens = set(_tokenize_folded(combined_text))
    if not doc_tokens:
        return 0.0, []

    matched_terms: list[str] = []
    matched_groups = 0
    for group in prepared.concept_groups:
        hit_term = next(
            (term for term in sorted(group) if _token_matches_doc(term, doc_tokens)),
            None,
        )
        if hit_term is not None:
            matched_groups += 1
            matched_terms.append(hit_term)

    coverage = matched_groups / len(prepared.concept_groups)
    return coverage, matched_terms


def _compute_nau_acronym_boost(
    detected_nau_terms: Sequence[str],
    *,
    content: str,
    title: str,
    section_ref: str | None,
) -> float:
    """Compute bounded boost [0.0, 0.12] when requested official NAU acronyms match verbatim."""
    if not detected_nau_terms:
        return 0.0

    doc_tokens = set(_tokenize_folded(f"{title} {section_ref or ''} {content}"))
    if not doc_tokens:
        return 0.0

    boost = 0.0
    for term in detected_nau_terms:
        if term in doc_tokens:
            boost += 0.06 if term in NAU_HIGH_SPECIFICITY_ACRONYMS else 0.03
    return round(min(0.12, boost), 4)


async def search_chunks_lexical(
    db: AsyncSession,
    *,
    prepared: PreparedRagQuery,
    school_scope: str | None = None,
    category: str | None = None,
    categories: Sequence[str] | None = None,
    top_k: int = 20,
    include_nau_common: bool = True,
) -> list[LexicalSearchHit]:
    """Run PostgreSQL FTS over ``knowledge.chunks.content_tsv`` + document title/section.

    Strictly enforces ``knowledge.chunks.is_active = TRUE``,
    ``core.documents.status = 'PUBLISHED'``, and school-scope isolation.
    """
    if not prepared.fts_query_expr:
        return []

    normalized_school = _normalize_school_filter(school_scope)
    ts_query = func.to_tsquery("french", prepared.fts_query_expr)
    header_tsv = func.to_tsvector(
        "french",
        func.concat(
            func.coalesce(KnowledgeChunk.section_ref, ""),
            " ",
            CorpusDocument.title,
        ),
    )

    content_rank = func.ts_rank_cd(KnowledgeChunk.content_tsv, ts_query, 32)
    header_rank = func.ts_rank_cd(header_tsv, ts_query, 32)
    combined_rank = (content_rank + literal(0.5) * header_rank).label("fts_rank")

    stmt = (
        select(
            KnowledgeChunk,
            CorpusDocument.title,
            CorpusDocument.code,
            CorpusDocument.school,
            CorpusDocument.category,
            combined_rank,
        )
        .join(CorpusDocument, CorpusDocument.id == KnowledgeChunk.document_id)
        .where(
            KnowledgeChunk.is_active.is_(True),
            CorpusDocument.status == "PUBLISHED",
            or_(
                KnowledgeChunk.content_tsv.op("@@")(ts_query),
                header_tsv.op("@@")(ts_query),
            ),
        )
    )

    if normalized_school is not None:
        allowed_schools = (
            [normalized_school, "nau_common"]
            if include_nau_common and normalized_school != "nau_common"
            else [normalized_school]
        )
        stmt = stmt.where(CorpusDocument.school.in_(allowed_schools))

    normalized_categories = [
        str(c).strip() for c in (categories or ()) if c is not None and str(c).strip()
    ]
    if normalized_categories:
        stmt = stmt.where(CorpusDocument.category.in_(normalized_categories))
    elif category:
        stmt = stmt.where(CorpusDocument.category == category.strip())

    stmt = stmt.order_by(combined_rank.desc()).limit(top_k)
    rows = (await db.execute(stmt)).all()

    hits: list[LexicalSearchHit] = []
    for chunk_row, doc_title, doc_code, doc_school, doc_category, raw_rank in rows:
        fts_val = max(0.0, float(raw_rank or 0.0))
        coverage, matched_terms = _compute_concept_coverage(
            prepared,
            content=chunk_row.content,
            title=doc_title,
            section_ref=chunk_row.section_ref,
        )
        fts_norm = min(1.0, fts_val / 0.35) if fts_val > 0.0 else 0.0
        lexical_score = round(min(1.0, 0.65 * coverage + 0.35 * fts_norm), 4)

        meta = dict(chunk_row.chunk_metadata or {})
        raw_page = meta.get("page_number")
        page_num = int(raw_page) if isinstance(raw_page, int) and raw_page >= 1 else None

        hits.append(
            LexicalSearchHit(
                chunk_id=chunk_row.id,
                document_id=chunk_row.document_id,
                version_id=chunk_row.version_id,
                school_code=doc_school,
                category=doc_category,
                source_title=doc_title,
                document_code=doc_code,
                section_ref=chunk_row.section_ref,
                page_number=page_num,
                chunk_index=chunk_row.chunk_index,
                snippet=chunk_row.content,
                raw_fts_rank=round(fts_val, 6),
                lexical_score=lexical_score,
                matched_terms=matched_terms,
                metadata=meta,
            )
        )

    hits.sort(
        key=lambda h: (h.lexical_score, h.raw_fts_rank, -h.chunk_index),
        reverse=True,
    )
    return hits


def fuse_dense_and_lexical_hits(
    *,
    prepared: PreparedRagQuery,
    dense_hits: Sequence[VectorSearchHit],
    lexical_hits: Sequence[LexicalSearchHit],
    dense_weight: float,
    lexical_weight: float,
    rrf_k: int,
) -> list[HybridSearchHit]:
    """Merge dense (pgvector) and lexical (PostgreSQL FTS) hits via weighted RRF + calibration."""
    total_weight = dense_weight + lexical_weight
    if total_weight <= 0.0:
        raise ValueError("Sum of dense_weight and lexical_weight must be strictly positive.")

    dense_by_id: dict[uuid.UUID, tuple[int, VectorSearchHit]] = {
        hit.chunk_id: (rank, hit) for rank, hit in enumerate(dense_hits, start=1)
    }
    lexical_by_id: dict[uuid.UUID, tuple[int, LexicalSearchHit]] = {
        hit.chunk_id: (rank, hit) for rank, hit in enumerate(lexical_hits, start=1)
    }

    all_ids: list[uuid.UUID] = list(dict.fromkeys([*dense_by_id.keys(), *lexical_by_id.keys()]))
    max_possible_rrf = total_weight / (rrf_k + 1)

    fused: list[HybridSearchHit] = []
    for cid in all_ids:
        dense_entry = dense_by_id.get(cid)
        lexical_entry = lexical_by_id.get(cid)

        dense_rank = dense_entry[0] if dense_entry else None
        dense_hit = dense_entry[1] if dense_entry else None
        lexical_rank = lexical_entry[0] if lexical_entry else None
        lexical_hit = lexical_entry[1] if lexical_entry else None

        # Anchor shared metadata from whichever channel surfaced the chunk
        if dense_hit is not None:
            doc_id = dense_hit.document_id
            version_id = dense_hit.version_id
            source_title = dense_hit.source_title
            doc_code = dense_hit.document_code
            school_code = dense_hit.school_code
            category = dense_hit.category
            section_ref = dense_hit.section_ref
            page_number = dense_hit.page_number
            chunk_index = dense_hit.chunk_index
            snippet = dense_hit.snippet
            metadata = dict(dense_hit.metadata)
        else:
            assert lexical_hit is not None
            doc_id = lexical_hit.document_id
            version_id = lexical_hit.version_id
            source_title = lexical_hit.source_title
            doc_code = lexical_hit.document_code
            school_code = lexical_hit.school_code
            category = lexical_hit.category
            section_ref = lexical_hit.section_ref
            page_number = lexical_hit.page_number
            chunk_index = lexical_hit.chunk_index
            snippet = lexical_hit.snippet
            metadata = dict(lexical_hit.metadata)

        s_dense = max(0.0, min(1.0, dense_hit.cosine_score)) if dense_hit else 0.0
        if lexical_hit is not None:
            s_lexical = lexical_hit.lexical_score
            matched_terms = list(lexical_hit.matched_terms)
        else:
            # Compute lightweight concept coverage even for dense-only candidates
            coverage, matched_terms = _compute_concept_coverage(
                prepared,
                content=snippet,
                title=source_title,
                section_ref=section_ref,
            )
            s_lexical = round(0.5 * coverage, 4)

        rrf_raw = 0.0
        if dense_rank is not None:
            rrf_raw += dense_weight / (rrf_k + dense_rank)
        if lexical_rank is not None:
            rrf_raw += lexical_weight / (rrf_k + lexical_rank)

        rrf_norm = rrf_raw / max_possible_rrf if max_possible_rrf > 0.0 else 0.0

        raw_strength = (dense_weight * s_dense + lexical_weight * s_lexical) / total_weight
        best_channel = max(s_dense, s_lexical)
        min_channel = min(s_dense, s_lexical)
        dual_channel_bonus = (
            0.12 * rrf_norm * min(1.0, min_channel / 0.50)
            if min_channel >= 0.25
            else 0.0
        )
        acronym_boost = _compute_nau_acronym_boost(
            prepared.detected_nau_terms,
            content=snippet,
            title=source_title,
            section_ref=section_ref,
        )

        calibrated_score = round(
            min(
                1.0,
                max(
                    0.0,
                    0.65 * raw_strength + 0.35 * best_channel + dual_channel_bonus + acronym_boost,
                ),
            ),
            4,
        )

        fused.append(
            HybridSearchHit(
                chunk_id=cid,
                document_id=doc_id,
                version_id=version_id,
                source_document=source_title,
                document_code=doc_code,
                school_code=school_code,
                category=category,
                section_ref=section_ref,
                page_number=page_number,
                chunk_index=chunk_index,
                snippet=snippet,
                score=calibrated_score,
                dense_score=round(s_dense, 4),
                lexical_score=round(s_lexical, 4),
                rrf_score=round(rrf_raw, 6),
                acronym_boost=acronym_boost,
                matched_terms=matched_terms,
                metadata=metadata,
            )
        )

    fused.sort(
        key=lambda h: (h.score, h.rrf_score, h.dense_score, h.lexical_score, -h.chunk_index),
        reverse=True,
    )
    return fused


async def _call_http_reranker(
    query: str,
    documents: Sequence[str],
) -> list[float] | None:
    """Call an optional Cross-Encoder ``/rerank`` endpoint (e.g. ``BAAI/bge-reranker-v2-m3``)."""
    base_url = settings.RERANKER_BASE_URL.strip().rstrip("/")
    if not base_url:
        return None

    url = base_url if base_url.endswith("/rerank") else f"{base_url}/rerank"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if settings.RERANKER_API_KEY.strip():
        headers["Authorization"] = f"Bearer {settings.RERANKER_API_KEY.strip()}"

    payload = {
        "model": settings.RERANKER_MODEL,
        "query": query,
        "documents": list(documents),
    }

    try:
        async with httpx.AsyncClient(timeout=settings.RERANKER_TIMEOUT_SECONDS) as client:
            resp = await client.post(url, headers=headers, json=payload)
        if resp.status_code != 200:
            logger.warning("Reranker returned HTTP %s; keeping RRF order.", resp.status_code)
            return None
        body = resp.json()
        results = body.get("results") or body.get("data") or []
        scores = [0.0] * len(documents)
        for item in results:
            idx = int(item["index"])
            if 0 <= idx < len(documents):
                raw_score = float(item.get("relevance_score", item.get("score", 0.0)))
                scores[idx] = max(0.0, min(1.0, raw_score))
        return scores
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        logger.warning("Cross-encoder reranker failed (%s); falling back to RRF order.", exc)
        return None


async def _apply_reranking(
    *,
    query: str,
    hits: list[HybridSearchHit],
    reranker: RerankCallable | None,
    enable_rerank: bool,
) -> tuple[list[HybridSearchHit], bool]:
    """Optionally rerank fused candidates with a callable or configured HTTP Cross-Encoder."""
    if not hits or not enable_rerank:
        return hits, False

    docs = [hit.snippet for hit in hits]
    scores: Sequence[float] | None = None

    if reranker is not None:
        raw_out = reranker(query, docs)
        scores = await raw_out if inspect.isawaitable(raw_out) else raw_out
    else:
        scores = await _call_http_reranker(query, docs)

    if scores is None or len(scores) != len(hits):
        return hits, False

    reranked: list[HybridSearchHit] = []
    for hit, raw_score in zip(hits, scores, strict=True):
        bounded_rerank = round(max(0.0, min(1.0, float(raw_score))), 4)
        blended = round(min(1.0, max(0.0, 0.70 * bounded_rerank + 0.30 * hit.score)), 4)
        reranked.append(
            hit.model_copy(
                update={
                    "rerank_score": bounded_rerank,
                    "score": blended,
                }
            )
        )

    reranked.sort(
        key=lambda h: (h.score, h.rerank_score or 0.0, h.rrf_score, -h.chunk_index),
        reverse=True,
    )
    return reranked, True


def _resolve_crag_status(
    hits: Sequence[HybridSearchHit],
    *,
    strong_threshold: float,
) -> CragStatus:
    """Classify retrieval grounding reliability for Corrective RAG (CRAG) guardrails."""
    if not hits:
        return "NO_MATCH"
    top_score = hits[0].score
    if top_score >= strong_threshold:
        return "GROUNDED"
    return "LOW_CONFIDENCE"


async def search_knowledge_base(
    db: AsyncSession,
    query: str,
    campus_scope: str | None = "all",
    *,
    category: str | None = None,
    categories: Sequence[str] | None = None,
    top_k: int = 5,
    min_score: float | None = None,
    strong_score_threshold: float | None = None,
    include_nau_common: bool = True,
    dense_weight: float | None = None,
    lexical_weight: float | None = None,
    rrf_k: int | None = None,
    enable_rerank: bool | None = None,
    reranker: RerankCallable | None = None,
) -> HybridSearchResponse:
    """Execute hybrid RAG retrieval combining pgvector cosine + PostgreSQL FTS + RRF + CRAG.

    Args:
        db: Active async SQLAlchemy session.
        query: Raw student query (French, Modern Standard Arabic, Tunisian Derja, or Arabizi).
        campus_scope: School scope filter (``"all"``, ``"IIT"``, ``"ISB"``, ``"ISA"``, or
            ``"nau_common"``; case-insensitive).
        category: Optional ``core.documents.category`` filter.
        top_k: Maximum number of ranked passages to return (1..50).
        min_score: CRAG minimum relevance cutoff in ``[0.0, 1.0]`` (defaults to
            ``settings.RAG_MIN_RELEVANCE_SCORE``).
        strong_score_threshold: Threshold separating ``GROUNDED`` from ``LOW_CONFIDENCE``
            (defaults to ``settings.RAG_STRONG_RELEVANCE_SCORE``).
        include_nau_common: When filtering by a specific school, also include shared
            ``nau_common`` official documents (default ``True``).
        dense_weight: Weight of dense vector similarity in RRF & calibration (tunable by SA-66).
        lexical_weight: Weight of PostgreSQL FTS lexical ranking in RRF & calibration.
        rrf_k: Reciprocal Rank Fusion dampening constant (default ``60``).
        enable_rerank: Override ``settings.RERANKER_ENABLED`` for optional Cross-Encoder rerank.
        reranker: Optional callable ``(query, snippets) -> scores`` for local or test reranking.

    Returns:
        ``HybridSearchResponse`` with top-$k$ ``HybridSearchHit`` items, CRAG grounding status,
        and ``to_chat_context_chunks()`` compatibility helper for ``SA-62`` / ``SA-63``.
    """
    started = time.perf_counter()

    if top_k < 1 or top_k > 50:
        raise ValueError("top_k must be between 1 and 50.")

    resolved_min_score = settings.RAG_MIN_RELEVANCE_SCORE if min_score is None else min_score
    if not (0.0 <= resolved_min_score <= 1.0):
        raise ValueError("min_score must be between 0.0 and 1.0.")

    resolved_strong = (
        settings.RAG_STRONG_RELEVANCE_SCORE
        if strong_score_threshold is None
        else strong_score_threshold
    )
    if not (0.0 <= resolved_strong <= 1.0):
        raise ValueError("strong_score_threshold must be between 0.0 and 1.0.")

    w_dense = settings.RAG_DENSE_WEIGHT if dense_weight is None else dense_weight
    w_lexical = settings.RAG_LEXICAL_WEIGHT if lexical_weight is None else lexical_weight
    if w_dense < 0.0 or w_lexical < 0.0 or (w_dense + w_lexical) <= 0.0:
        raise ValueError("dense_weight and lexical_weight must be >= 0 with a positive sum.")

    resolved_rrf_k = settings.RAG_RRF_K if rrf_k is None else rrf_k
    if resolved_rrf_k < 1:
        raise ValueError("rrf_k must be >= 1.")

    normalized_school = _normalize_school_filter(campus_scope)
    canonical_scope = (
        "all"
        if normalized_school is None
        else ("nau_common" if normalized_school == "nau_common" else normalized_school.upper())
    )

    prepared = preprocess_rag_query(query)
    candidate_k = min(50, max(top_k * 4, 20))

    dense_hits: list[VectorSearchHit] = []
    if w_dense > 0.0:
        dense_hits = await search_chunks_dense(
            db,
            query=prepared.dense_query,
            school_scope=normalized_school,
            category=category,
            categories=categories,
            top_k=candidate_k,
            min_score=None,
            include_nau_common=include_nau_common,
        )

    lexical_hits: list[LexicalSearchHit] = []
    if w_lexical > 0.0:
        lexical_hits = await search_chunks_lexical(
            db,
            prepared=prepared,
            school_scope=normalized_school,
            category=category,
            categories=categories,
            top_k=candidate_k,
            include_nau_common=include_nau_common,
        )

    fused_hits = fuse_dense_and_lexical_hits(
        prepared=prepared,
        dense_hits=dense_hits,
        lexical_hits=lexical_hits,
        dense_weight=w_dense,
        lexical_weight=w_lexical,
        rrf_k=resolved_rrf_k,
    )

    should_rerank = (
        (reranker is not None or settings.RERANKER_ENABLED)
        if enable_rerank is None
        else enable_rerank
    )
    rerank_pool = fused_hits[: max(top_k * 3, 15)]
    reranked_hits, reranker_used = await _apply_reranking(
        query=prepared.normalized_query,
        hits=rerank_pool,
        reranker=reranker,
        enable_rerank=should_rerank,
    )

    filtered_hits = [hit for hit in reranked_hits if hit.score >= resolved_min_score][:top_k]
    crag_status = _resolve_crag_status(filtered_hits, strong_threshold=resolved_strong)
    latency_ms = int((time.perf_counter() - started) * 1000)

    return HybridSearchResponse(
        query=prepared.raw_query,
        normalized_query=prepared.normalized_query,
        expanded_terms=prepared.expanded_terms,
        detected_nau_terms=prepared.detected_nau_terms,
        campus_scope=canonical_scope,
        total_candidates=len(fused_hits),
        dense_candidates=len(dense_hits),
        lexical_candidates=len(lexical_hits),
        hits=filtered_hits,
        crag_status=crag_status,
        has_grounding=crag_status != "NO_MATCH",
        dense_weight=w_dense,
        lexical_weight=w_lexical,
        rrf_k=resolved_rrf_k,
        reranker_used=reranker_used,
        latency_ms=latency_ms,
    )
