"""Pydantic v2 request and response schemas for the SA-63 RAG Q&A Citations API (1.2_Librarian)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from app.schemas.chat import (
    CragStatus,
    DetectedDialect,
    LanguageHint,
    LlmHealthResponse,
)
from app.schemas.session import ActorStage

RagCampusScope = Literal["all", "IIT", "ISB", "ISA", "iit", "isb", "isa", "nau_common"]


class RagCitation(BaseModel):
    """Structured official corpus source citation aligned with `[Source N]` prompt markers."""

    index: int = Field(..., ge=1, description="1-based citation index matching [Source N] markers.")
    document_id: str = Field(..., description="UUID of the official corpus document.")
    chunk_id: str = Field(..., description="UUID of the retrieved knowledge chunk.")
    source_document: str = Field(..., description="Official document title or source reference.")
    document_code: str | None = Field(
        default=None,
        description="Canonical corpus document code (e.g. IIT_PREPA).",
    )
    school_code: str = Field(
        ...,
        description="School scope code of the cited document (iit, isb, isa, nau_common).",
    )
    category: str | None = Field(
        default=None,
        description="Corpus document category (e.g. program_catalog, admissions_guide).",
    )
    page_number: int | None = Field(
        default=None,
        ge=1,
        description="1-based source page number when available.",
    )
    section_ref: str | None = Field(
        default=None,
        description="Section heading or reference within the official document.",
    )
    snippet: str = Field(..., description="Verbatim excerpt from the official corpus chunk.")
    relevance_score: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Calibrated hybrid relevance score in [0.0, 1.0].",
    )
    dense_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Dense pgvector cosine similarity score in [0.0, 1.0].",
    )
    lexical_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="PostgreSQL FTS lexical relevance score in [0.0, 1.0].",
    )


class RagAskRequest(BaseModel):
    """Request payload for `POST /api/v1/rag/ask` (accepts `question` or `query`)."""

    model_config = ConfigDict(
        populate_by_name=True,
        json_schema_extra={
            "example": {
                "question": (
                    "Quelles sont les spécialités du cycle ingénieur génie informatique à l'IIT ?"
                ),
                "campus_scope": "IIT",
                "language_hint": "auto",
                "top_k": 5,
            }
        },
    )

    question: str = Field(
        ...,
        min_length=1,
        max_length=4000,
        validation_alias=AliasChoices("question", "query"),
        description="Student or visitor question in French, Arabic, Tunisian Derja, or Arabizi.",
    )
    campus_scope: RagCampusScope = Field(
        default="all",
        description="School scope filter (all, IIT, ISB, ISA, iit, isb, isa, nau_common).",
    )
    category: str | None = Field(
        default=None,
        max_length=64,
        description="Optional official corpus document category filter.",
    )
    language_hint: LanguageHint = Field(
        default="auto",
        description="Optional language override (auto, fr, derja, arabizi).",
    )
    top_k: int = Field(
        default=5,
        ge=1,
        le=20,
        description="Maximum number of ranked passages retrieved before prompt token budgeting.",
    )
    min_score: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Optional CRAG minimum relevance cutoff override.",
    )
    include_nau_common: bool = Field(
        default=True,
        description="Include shared nau_common documents when filtering by a specific school.",
    )
    enable_rerank: bool | None = Field(
        default=None,
        description="Optional override for Cross-Encoder reranking.",
    )
    max_context_tokens: int = Field(
        default=1500,
        ge=256,
        le=4000,
        description="Strict token budget for injected RAG context chunks (SA-62).",
    )

    @model_validator(mode="after")
    def normalize_fields(self) -> RagAskRequest:
        cleaned = self.question.strip()
        if not cleaned:
            raise ValueError("question must not be blank or whitespace only.")
        self.question = cleaned
        if self.category is not None:
            stripped_cat = self.category.strip()
            self.category = stripped_cat or None
        return self


class RagAskResponse(BaseModel):
    """Grounded RAG Q&A response with structured official citations and CRAG status."""

    question: str
    normalized_query: str
    answer: str
    sub_agent: Literal["1.2_Librarian"] = "1.2_Librarian"
    campus_scope: str
    detected_language: str
    detected_dialect: DetectedDialect
    crag_status: CragStatus
    has_grounding: bool
    refused: bool = False
    refusal_reason: str | None = None
    citations: list[RagCitation] = Field(default_factory=list)
    total_candidates: int = Field(default=0, ge=0)
    reranker_used: bool = False
    guardrail_triggered: bool = False
    guardrail_action: str | None = None
    provider: str
    model_used: str
    used_fallback: bool = False
    retrieval_latency_ms: int = Field(default=0, ge=0)
    total_latency_ms: int = Field(default=0, ge=0)
    actor_stage: ActorStage = "VISITOR"


class RagHealthResponse(BaseModel):
    """Readiness report for the RAG Q&A stack (LLM + embeddings + reranker + CRAG thresholds)."""

    status: Literal["ready", "degraded"]
    llm: LlmHealthResponse
    embedding: dict[str, Any]
    reranker_model: str
    reranker_enabled: bool
    min_relevance_score: float
    strong_relevance_score: float
