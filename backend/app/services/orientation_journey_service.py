"""Progressive multi-turn conversational orientation journey (Steps 1–4 — SA-74 / Issue #81).

Implements the orientation dialogue manager coordinating ``1.1_Listener -> 1.3_Gatekeeper ->
1.5_Advisor`` across Steps 1–4 of the SmartCampus AI 9-step pipeline:

    ANONYMOUS -> PROFILING -> ELIGIBLE | INELIGIBLE -> ORIENTED

Key design invariants (SC V3 & AGENTS.md):
- **Give or Keep rule:** Anonymous ``VISITOR`` users build their profile, check eligibility,
  and receive their personalized top 2–3 track shortlist BEFORE any login prompt.
- **Zero invented program facts:** Eligibility verdicts and compatibility scores are computed
  strictly by ``SA-79`` (``eligibility_service.evaluate_eligibility_and_compatibility``) against
  PostgreSQL ``core.program`` and ``core.program_prerequisite`` rows.
- **Human-in-the-Loop (HITL):** Never emits ``ADMITTED``, ``WAITLIST``, or ``REJECTED``.
  Every status transition is validated through ``assert_vision_status_transition_allowed``.
- **Multilingual 4-register parity:** Progressive slot-filling prompts and shortlist explanations
  match the student's detected register: French (``fr``), Modern Standard Arabic (``ar``),
  Tunisian Derja in Arabic script (``ar-TN``), and Tunisian Arabizi (``ar-TN-arabizi``).
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.users import Candidate, CandidateProfile
from app.schemas.agent import (
    CampusScope,
    CandidateStatus,
    ToolCallRecord,
    assert_vision_status_transition_allowed,
)
from app.schemas.chat import ActionPrompt, ChatCitation, DetectedDialect, VisionSubAgent
from app.schemas.eligibility import (
    EligibilityEvaluationRequest,
    EligibilityEvaluationResponse,
    EntryTrack,
    SchoolScopeFilter,
    SubjectGradeInput,
)
from app.services.eligibility_service import (
    _INTEREST_KEYWORDS,
    _contains_arabic,
    _fold_text,
    _is_incomplete_undergrad_level,
    _keyword_matches,
    _strip_arabic_definite_article,
    evaluate_eligibility_and_compatibility,
    infer_entry_track,
    normalize_bac_section,
    normalize_subject_name,
)
from app.services.redis_service import GuestSessionService

logger = logging.getLogger(__name__)

# Statuses already past Step 4 (orientation) that must never be regressed by profiling turns.
_POST_ORIENTATION_STATUSES: frozenset[str] = frozenset(
    {"PREINSCRIBED", "QCM_DONE", "SCHEDULED", "INTERVIEWED", "ESCALATED", "WITHDRAWN"}
)
_VALID_JOURNEY_STATUSES: frozenset[str] = frozenset(
    {
        "ANONYMOUS",
        "PROFILING",
        "ELIGIBLE",
        "INELIGIBLE",
        "ORIENTED",
        "AUTHENTICATED",
        "PREINSCRIBED",
        "QCM_DONE",
        "SCHEDULED",
        "INTERVIEWED",
        "DORMANT",
        "ESCALATED",
        "WITHDRAWN",
    }
)

# ---------------------------------------------------------------------------
# Pydantic Models for Orientation Journey State & Turn Outputs
# ---------------------------------------------------------------------------


class OrientationProfileState(BaseModel):
    """Structured snapshot of a student's progressively collected orientation profile."""

    diploma_type: str | None = None
    entry_track: EntryTrack | None = None
    bac_section: str | None = None
    diploma_specialty: str | None = None
    average: float | None = Field(default=None, ge=0.0, le=20.0)
    subjects: list[SubjectGradeInput] = Field(default_factory=list)
    interests: list[str] = Field(default_factory=list)
    preferred_school: str | None = None
    journey_stage: CandidateStatus = "ANONYMOUS"
    status_history: list[CandidateStatus] = Field(default_factory=list)
    awaiting_slot: str | None = None
    missing_required_fields: list[str] = Field(default_factory=list)
    missing_optional_fields: list[str] = Field(default_factory=list)
    completeness_score: float = Field(default=0.0, ge=0.0, le=1.0)
    is_ready_for_scoring: bool = False
    shortlist: list[dict[str, Any]] = Field(default_factory=list)


class OrientationJourneyTurnResult(BaseModel):
    """Structured output returned when the orientation dialogue manager handles a turn."""

    handled: bool = True
    profile: OrientationProfileState
    next_status: CandidateStatus
    intermediate_eligibility_status: CandidateStatus | None = None
    active_sub_agent: VisionSubAgent = "1.3_Gatekeeper"
    reply_text: str = ""
    citations: list[ChatCitation] = Field(default_factory=list)
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    action_prompt: ActionPrompt | None = None
    suggested_actions: list[str] = Field(default_factory=list)
    evaluation: EligibilityEvaluationResponse | None = None
    updated_declared_facts: dict[str, Any] = Field(default_factory=dict)
    newly_extracted_fields: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Multilingual Fact Extraction & Profile Completeness Helpers (Pure / Deterministic)
# ---------------------------------------------------------------------------

_EXPLICIT_COMPARISON_RE = re.compile(
    r"(\bcompar[ea]\w*|\bdiff[ée]rence\s+entre|\bvs\.?\b|\bwalla\b|\bwela\b|"
    r"\bamakhir\b|\bama\s*(?:khir|5ir|ahsen|a7sen)\b|\bfar9\b|\bfark\b|"
    r"\bh[ée]site\s+entre|الفرق\s+بين|مقارنة\s+بين|اماهو\s+خير)",
    re.IGNORECASE,
)

# Patterns signaling a student is asking ABOUT a program (not stating they already hold it)
_TARGET_LICENCE_RE = re.compile(
    r"(entre\s+pr[ée]pa\s+et\s+licence|pr[ée]pa\s+(ou|vs\.?)\s+licence|"
    r"faire\s+une?\s+licence|int[ée]grer\s+(la\s+)?licence|"
    r"fili[èe]res?\s+licence|nheb\s+na9ra\s+licence|bech\s+na9ra\s+licence|"
    r"أريد\s+دراسة\s+إجازة|نحب\s+نقرا\s+ليسونس)",
    re.IGNORECASE,
)
_TARGET_PREPA_RE = re.compile(
    r"(entre\s+pr[ée]pa\s+et\s+licence|pr[ée]pa\s+(ou|vs\.?)\s+licence|"
    r"faire\s+(une?\s+)?pr[ée]pa|int[ée]grer\s+(la\s+)?pr[ée]pa|"
    r"frais\s+(de\s+|mte3\s+)?pr[ée]pa|نقبل\s+في\s+البريبا|ندخل\s+بريبا)",
    re.IGNORECASE,
)

_POSSESSIVE_LICENCE_RE = re.compile(
    r"(j['’]ai\s+(une?\s+|ma\s+)?(licence|bachelor)|"
    r"titulaire\s+d['’]une?\s+licence|dipl[ôo]m[ée]e?\s+(d['’]une?\s+|en\s+)?licence|"
    r"3andi\s+licence|ena\s+(fi\s+|en\s+)?(l3|licence)|"
    r"متحصل\s+على\s+إجازة|عندي\s+(إجازة|ليسونس)|"
    r"\bbac\s*\+\s*3\b|\bl3\b|^\s*(licence|bachelor|إجازة|ليسونس)\b)",
    re.IGNORECASE,
)
_POSSESSIVE_PREPA_RE = re.compile(
    r"(j['’]ai\s+(fait\s+)?(une?\s+|la\s+)?(pr[ée]pa|cpge)|"
    r"je\s+suis\s+en\s+(pr[ée]pa|cpge|2[èe]me\s+ann[ée]e\s+pr[ée]pa)|"
    r"concours\s+national|3andi\s+(pr[ée]pa|prepa|concours)|"
    r"عندي\s+(تحضيري|بريبا)|نقرا\s+(تحضيري|بريبا)|"
    r"\bcpge\b|^\s*(pr[ée]pa|prepa|تحضيري)\b)",
    re.IGNORECASE,
)
_L1_L2_RE = re.compile(
    r"(\bl1\b|\bl2\b|\bbac\s*\+\s*1\b|licence\s*[12]\b|"
    r"1[èe]re\s+ann[ée]e\s+licence|2[èe]me\s+ann[ée]e\s+licence|"
    r"سنة\s+أولى|سنة\s+ثانية)",
    re.IGNORECASE,
)
_MASTER_LEVEL_RE = re.compile(
    r"(j['’]ai\s+(un\s+|mon\s+)?(m1|master)|en\s+m1\b|\bm1\b|"
    r"3andi\s+(m1|master)|عندي\s+(ماستر|ماجستير)|^\s*(m1|master)\b)",
    re.IGNORECASE,
)
_BAC_LEVEL_RE = re.compile(
    r"(\bbac\b|\bbaccalaur[ée]at\b|\bbachelier\b|terminale|باك|بكالوريا)",
    re.IGNORECASE,
)

# Average extraction patterns (0.0 .. 20.0), guarding against years (2026) and ages (18 ans)
_AVERAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:moyenne(?:\s+g[ée]n[ée]rale|\s+du\s+bac)?|moy|moyenneti|moaddel|mo3adel|mo3adli|mo3adeli|moadli|"
        r"معدل(?:ي|ها)?|بمعدل)\s*(?:(?:mte3i|mta3i|ta3i|mte3|mta3)\s*)?(?:de|est|est\s+de|=|:|fi|في)?\s*"
        r"(\d{1,2}(?:[.,]\d{1,2})?)(?:\s*/\s*20)?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(\d{1,2}(?:[.,]\d{1,2})?)(?:\s*/\s*20)?\s+"
        r"(?:de\s+moyenne|moyenne|في\s+الباك|fil\s+bac|fel\s+bac)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:/\s*20|sur\s+20|على\s*20)"
        r"(?!\s*(?:en|f|fi|fel|fil|في)\s+[a-zA-ZÀ-ÿ\u0600-\u06ff])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:j['’]ai\s+eu|j['’]ai|avec|3andi|عندي|تحصلت\s+على|جبت)\s+"
        r"(\d{1,2}(?:[.,]\d{1,2})?)(?!\s*(?:ans|an|année|années|matière|matières|filière|"
        r"en\s+[a-zA-ZÀ-ÿ\u0600-\u06ff]|f\s+[a-zA-ZÀ-ÿ\u0600-\u06ff]|"
        r"fi\s+[a-zA-ZÀ-ÿ\u0600-\u06ff]|في\s+[\u0600-\u06ff]))",
        re.IGNORECASE,
    ),
)
_STANDALONE_AVERAGE_RE = re.compile(
    r"^\s*(?:environ\s+|~)?(\d{1,2}(?:[.,]\d{1,2})?)\s*(?:/\s*20|sur\s+20)?\s*[!?.]*$",
    re.IGNORECASE,
)

# Inline per-subject grade extraction patterns (FR / Arabic / Derja / Arabizi)
_SUBJECT_GRADE_WORDS = (
    r"math[ée]matiques|maths|math|informatique|info|algorithmes?|algo|physique-chimie|"
    r"physique|chimie|svt|[ée]conomie|eco|gestion|comptabilit[ée]|finance|fran[çc]ais|"
    r"anglais|technique|technologie|dessin|architecture|design|"
    r"رياضيات|الرياضيات|فيزياء|الفيزياء|إعلامية|اعلامية|الإعلامية|برمجة|اقتصاد|الاقتصاد|"
    r"تصرف|التصرف|مالية|المالية|فرنسية|إنجليزية|انجليزية|علوم|تقنية|"
    r"riyadhiyat|fizik|barmaja|e3lamiya|i9tisad|tasarof|maliya"
)
_SUBJECT_AFTER_GRADE_RE = re.compile(
    rf"(\d{{1,2}}(?:[.,]\d{{1,2}})?)(?:\s*/\s*20)?\s*(?:en|f|fi|fel|fil|في)\s+"
    rf"(?:les?\s+|la\s+|l['’])?({_SUBJECT_GRADE_WORDS})\b",
    re.IGNORECASE,
)
_SUBJECT_BEFORE_GRADE_RE = re.compile(
    rf"\b({_SUBJECT_GRADE_WORDS})\s*(?::|=|de|\s)\s*(\d{{1,2}}(?:[.,]\d{{1,2}})?)(?:\s*/\s*20)?",
    re.IGNORECASE,
)

_BAC_SECTION_EXPLICIT_RE = re.compile(
    r"(?:bac(?:calaur[ée]at)?|section|fili[èe]re|شعبة|باك|بكالوريا|باكالوريا)\s*"
    r"(?:en\s+|de\s+|:\s*|في\s+)?(?:ال)?"
    r"(math[ée]matiques|maths|math|sciences?\s+exp[ée]rimentales?|sciences?\s+exp|"
    r"sc\.?\s*exp|sciences?\s+de\s+l['’]informatique|sciences?\s+info|sc\.?\s*info|"
    r"informatique|info|technique|technologie|[ée]conomie\s*(?:et|&|/)\s*gestion|"
    r"[ée]conomie|eco\s*gestion|eco|gestion|lettres|sport|scientifique|sciences|"
    r"رياضيات|علوم\s+تجريبية|علوم|إعلامية|اعلامية|تقنية|اقتصاد\s+وتصرف|اقتصاد|تصرف|"
    r"آداب|اداب|رياضة|3loum|3ouloum|e3lamiya|i3lamiya|i9tisad|iktisad|tasarof|"
    r"riyadhiyat|riyadhiyet|ti9niya|m\b)",
    re.IGNORECASE,
)

_SPECIALTY_RE = re.compile(
    r"(?:\b(?:licence|bachelor|bac\s*\+\s*3|l3|m1|master|passerelle)\b|إجازة|ليسونس)\s+"
    r"(?:en\s+|de\s+|d['’]|في\s+)?([a-zA-ZÀ-ÿ\u0600-\u06ff][a-zA-ZÀ-ÿ\u0600-\u06ff0-9\s'’&/-]{2,48})",
    re.IGNORECASE,
)

_SCHOOL_PREF_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("iit", re.compile(r"(\biit\b|institut\s+international\s+de\s+technologie)", re.IGNORECASE)),
    ("isb", re.compile(r"(\bisb\b|international\s+school\s+of\s+business)", re.IGNORECASE)),
    ("isa", re.compile(r"(\bisa\b|institut\s+sup[ée]rieur\s+d['’]architecture)", re.IGNORECASE)),
)

# Interest phrases to detect when scanning free-form messages (sorted longest first)
_SORTED_INTEREST_ALIASES: tuple[str, ...] = tuple(
    sorted(_INTEREST_KEYWORDS.keys(), key=len, reverse=True)
)

# Canonical labels for friendly display in slot-filling acknowledgements
_BAC_SECTION_LABELS_FR: dict[str, str] = {
    "MATH": "Bac Mathématiques",
    "SCIENCES_EXP": "Bac Sciences Expérimentales",
    "INFORMATIQUE": "Bac Sciences de l'Informatique",
    "TECHNIQUE": "Bac Sciences Techniques",
    "ECONOMIE_GESTION": "Bac Économie et Gestion",
    "LETTRES": "Bac Lettres",
    "SPORT": "Bac Sport",
}


def is_explicit_program_comparison(message: str) -> bool:
    """Return True when the user asks to compare named programs rather than declaring a profile."""
    return bool(_EXPLICIT_COMPARISON_RE.search(message or ""))


def _parse_float_grade(raw: str) -> float | None:
    try:
        val = float(raw.replace(",", ".").strip())
    except ValueError:
        return None
    if 0.0 <= val <= 20.0:
        return round(val, 2)
    return None


def _clean_specialty_snippet(raw: str) -> str:
    """Trim trailing average/question clauses from a captured university specialty phrase."""
    stop_split = re.split(
        r"(?:\bavec\b|\bmoyenne\b|\bj['’]ai\b|\b3andi\b|\bje\s+veux\b|\bje\s+suis\b|"
        r"\bet\s+j['’]|\bqui\b|\bpour\b|[,;.?!]|بمعدل|معدل|عندي|نحب)",
        raw,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    return re.sub(r"\s+", " ", stop_split).strip(" -:/")


def _extract_interests_from_text(message: str) -> list[str]:
    """Extract canonical declared domain interests from FR/EN/Arabic/Derja/Arabizi text."""
    folded = _fold_text(message)
    if not folded:
        return []
    de_articled = _strip_arabic_definite_article(folded) if _contains_arabic(folded) else folded

    found: list[str] = []
    seen_targets: set[tuple[str, ...]] = set()
    for alias in _SORTED_INTEREST_ALIASES:
        # Avoid matching generic "prepa" or "info" out of "bac info" / "entre prepa et licence"
        if alias == "prepa" and _TARGET_PREPA_RE.search(message):
            continue
        if alias == "info" and re.search(r"\bbac\s+info\b", folded):
            continue
        alias_norm = _strip_arabic_definite_article(alias) if _contains_arabic(alias) else alias
        if (
            _keyword_matches(alias, folded)
            or _keyword_matches(alias, de_articled)
            or (alias_norm != alias and _keyword_matches(alias_norm, de_articled))
        ):
            target_terms = _INTEREST_KEYWORDS[alias]
            if target_terms not in seen_targets:
                seen_targets.add(target_terms)
                found.append(alias)
    return found


def _extract_subject_grades_from_text(message: str) -> list[SubjectGradeInput]:
    """Extract inline per-subject grades like '17 en maths' or 'رياضيات 16.5'."""
    extracted: list[SubjectGradeInput] = []
    seen_norm: set[str] = set()

    for match in _SUBJECT_AFTER_GRADE_RE.finditer(message):
        grade = _parse_float_grade(match.group(1))
        subj_name = match.group(2).strip()
        if grade is None or not subj_name:
            continue
        norm = normalize_subject_name(subj_name)
        if norm not in seen_norm:
            seen_norm.add(norm)
            extracted.append(SubjectGradeInput(subject_name=subj_name, grade=grade))

    for match in _SUBJECT_BEFORE_GRADE_RE.finditer(message):
        subj_name = match.group(1).strip()
        grade = _parse_float_grade(match.group(2))
        if grade is None or not subj_name:
            continue
        norm = normalize_subject_name(subj_name)
        if norm not in seen_norm:
            seen_norm.add(norm)
            extracted.append(SubjectGradeInput(subject_name=subj_name, grade=grade))

    return extracted


def extract_profile_facts_from_message(
    message: str,
    *,
    existing_facts: dict[str, Any] | None = None,
    campus_scope: CampusScope = "all",
) -> tuple[dict[str, Any], list[str]]:
    """Deterministically extract academic profile attributes from a student's chat message.

    Returns ``(merged_facts_dict, newly_extracted_field_names)``.
    Preserves previously collected facts across multi-turn conversations while safely updating
    fields when the student provides new or corrected information.
    """
    facts: dict[str, Any] = dict(existing_facts or {})
    journey_meta = dict(facts.get("orientation_journey") or {})
    awaiting_slot = journey_meta.get("awaiting_slot")
    newly_extracted: list[str] = []

    text = (message or "").strip()
    if not text:
        return facts, newly_extracted

    # 1. Diploma / education level (guard against L1/L2 -> Bac+3 and target-program questions)
    detected_diploma: str | None = None
    if _L1_L2_RE.search(text):
        folded = _fold_text(text)
        detected_diploma = "L2" if ("l2" in folded or "2" in folded or "ثانيه" in folded) else "L1"
    elif _MASTER_LEVEL_RE.search(text):
        detected_diploma = "M1"
    elif _POSSESSIVE_LICENCE_RE.search(text) and not _TARGET_LICENCE_RE.search(text):
        detected_diploma = "BAC+3"
    elif _POSSESSIVE_PREPA_RE.search(text) and not _TARGET_PREPA_RE.search(text):
        detected_diploma = "PREPA"
    elif _BAC_LEVEL_RE.search(text):
        detected_diploma = "BAC"

    # 2. Bac section (explicit "Bac <section>" or standalone answer when awaiting bac_section)
    detected_bac_section: str | None = None
    sec_match = _BAC_SECTION_EXPLICIT_RE.search(text)
    if sec_match:
        cand_sec = normalize_bac_section(sec_match.group(1))
        if cand_sec and cand_sec != "OTHER":
            detected_bac_section = cand_sec
            if detected_diploma is None and not facts.get("diploma_type"):
                detected_diploma = "BAC"
    elif awaiting_slot in {"bac_section", "diploma_type"} or (
        facts.get("diploma_type") in {"BAC", "L1", "L2"} and not facts.get("bac_section")
    ):
        cand_sec = normalize_bac_section(text)
        if cand_sec and cand_sec != "OTHER":
            detected_bac_section = cand_sec
            if detected_diploma is None and not facts.get("diploma_type"):
                detected_diploma = "BAC"

    if detected_diploma:
        facts["diploma_type"] = detected_diploma
        facts["diploma_level"] = detected_diploma
        facts["current_education_level"] = detected_diploma
        newly_extracted.append("diploma_type")

    if detected_bac_section:
        facts["bac_section"] = detected_bac_section
        if not facts.get("current_specialty"):
            facts["current_specialty"] = _BAC_SECTION_LABELS_FR.get(
                detected_bac_section, detected_bac_section
            )
        newly_extracted.append("bac_section")

    # 3. University / Prepa specialty (for Bac+3 / Licence / Prepa tracks)
    detected_specialty: str | None = None
    spec_match = _SPECIALTY_RE.search(text)
    if spec_match and not _TARGET_LICENCE_RE.search(text):
        cleaned = _clean_specialty_snippet(spec_match.group(1))
        if len(cleaned) >= 3:
            detected_specialty = cleaned
    elif awaiting_slot == "diploma_specialty" and len(text) <= 80:
        cleaned = _clean_specialty_snippet(text)
        if len(cleaned) >= 3 and _parse_float_grade(cleaned) is None:
            detected_specialty = cleaned
    elif detected_diploma == "PREPA":
        mp_match = re.search(r"\b(mp|pc|pt|math-physique|physique-chimie)\b", text, re.IGNORECASE)
        if mp_match:
            detected_specialty = mp_match.group(1).upper()

    if detected_specialty:
        facts["diploma_specialty"] = detected_specialty
        facts["current_specialty"] = detected_specialty
        newly_extracted.append("diploma_specialty")

    # 4. Per-subject grades (extract BEFORE general average so '17 en maths' isn't misread)
    extracted_subjects = _extract_subject_grades_from_text(text)
    if extracted_subjects:
        existing_subjs_raw = facts.get("subjects") or facts.get("subject_grades") or []
        merged_by_norm: dict[str, dict[str, Any]] = {}
        for item in existing_subjs_raw:
            if isinstance(item, dict) and item.get("subject_name"):
                norm_k = normalize_subject_name(str(item["subject_name"]))
                merged_by_norm[norm_k] = dict(item)
        for subj in extracted_subjects:
            norm_k = normalize_subject_name(subj.subject_name)
            merged_by_norm[norm_k] = subj.model_dump()
        merged_list = list(merged_by_norm.values())
        facts["subjects"] = merged_list
        facts["subject_grades"] = merged_list
        newly_extracted.append("subjects")

    # 5. General average (0.0 .. 20.0) — mask subject-grade spans so '17/20 en maths' is skipped
    avg_scan_text = _SUBJECT_AFTER_GRADE_RE.sub(" ", text)
    avg_scan_text = _SUBJECT_BEFORE_GRADE_RE.sub(" ", avg_scan_text)
    detected_avg: float | None = None
    for pat in _AVERAGE_PATTERNS:
        m = pat.search(avg_scan_text)
        if m:
            candidate_avg = _parse_float_grade(m.group(1))
            if candidate_avg is not None:
                detected_avg = candidate_avg
                break
    if detected_avg is None and awaiting_slot == "average":
        m_standalone = _STANDALONE_AVERAGE_RE.match(text)
        if m_standalone:
            detected_avg = _parse_float_grade(m_standalone.group(1))

    if detected_avg is not None:
        facts["average"] = detected_avg
        facts["general_average"] = detected_avg
        facts["declared_overall_avg"] = detected_avg
        newly_extracted.append("average")

    # 6. Domain interests (FR / EN / Arabic / Derja / Arabizi)
    extracted_interests = _extract_interests_from_text(text)
    if extracted_interests:
        existing_interests = _collect_existing_interests(facts)
        for item in extracted_interests:
            if item not in existing_interests:
                existing_interests.append(item)
        facts["interests"] = existing_interests
        newly_extracted.append("interests")

    # 7. Preferred school (only when explicitly narrowed to a single school)
    matched_schools = [code for code, pat in _SCHOOL_PREF_PATTERNS if pat.search(text)]
    if len(matched_schools) == 1:
        facts["preferred_school"] = matched_schools[0]
        facts["school_target"] = matched_schools[0]
        newly_extracted.append("preferred_school")
    elif campus_scope in {"IIT", "ISB", "ISA"} and not facts.get("preferred_school"):
        facts["preferred_school"] = campus_scope.lower()

    return facts, newly_extracted


def _collect_existing_interests(facts: dict[str, Any]) -> list[str]:
    """Gather interests from plural lists or singular strings (SA-79 / seed_db compat)."""
    collected: list[str] = []
    for key in ("interests", "interets", "interest", "interet"):
        raw = facts.get(key)
        if isinstance(raw, list):
            for item in raw:
                cleaned = str(item).strip()
                if cleaned and cleaned not in collected:
                    collected.append(cleaned)
        elif isinstance(raw, str):
            for part in re.split(r"[,;/]+", raw):
                cleaned = part.strip()
                if cleaned and cleaned not in collected:
                    collected.append(cleaned)
    return collected


def _deserialize_subjects(facts: dict[str, Any]) -> list[SubjectGradeInput]:
    raw_list = facts.get("subjects") or facts.get("subject_grades") or []
    result: list[SubjectGradeInput] = []
    if not isinstance(raw_list, list):
        return result
    for item in raw_list:
        if isinstance(item, SubjectGradeInput):
            result.append(item)
        elif isinstance(item, dict) and item.get("subject_name") and item.get("grade") is not None:
            try:
                result.append(SubjectGradeInput.model_validate(item))
            except Exception:
                continue
    return result


def build_profile_state(
    declared_facts: dict[str, Any] | None,
    *,
    current_status: CandidateStatus = "ANONYMOUS",
    campus_scope: CampusScope = "all",
) -> OrientationProfileState:
    """Compute structured profile completeness, missing slots, and readiness for SA-79 scoring."""
    facts = dict(declared_facts or {})
    journey_meta = dict(facts.get("orientation_journey") or {})

    raw_diploma = (
        facts.get("diploma_type")
        or facts.get("diploma_level")
        or facts.get("current_education_level")
    )
    diploma_type = str(raw_diploma).strip() if raw_diploma else None

    raw_bac = facts.get("bac_section")
    bac_section = normalize_bac_section(str(raw_bac)) if raw_bac else None
    if bac_section == "OTHER":
        bac_section = None

    raw_spec = facts.get("diploma_specialty") or facts.get("current_specialty")
    diploma_specialty = str(raw_spec).strip() if raw_spec else None

    # Infer bac_section from current_specialty when diploma is BAC/L1/L2
    if bac_section is None and diploma_specialty and (
        diploma_type is None
        or _is_incomplete_undergrad_level(diploma_type)
        or "bac" in _fold_text(diploma_type)
    ):
        inferred_sec = normalize_bac_section(diploma_specialty)
        if inferred_sec and inferred_sec != "OTHER":
            bac_section = inferred_sec

    if diploma_type is None and bac_section is not None:
        diploma_type = "BAC"

    raw_avg = (
        facts.get("average")
        if facts.get("average") is not None
        else (
            facts.get("general_average")
            if facts.get("general_average") is not None
            else facts.get("declared_overall_avg")
        )
    )
    average: float | None = None
    if raw_avg is not None:
        try:
            avg_val = float(raw_avg)
            if 0.0 <= avg_val <= 20.0:
                average = round(avg_val, 2)
        except (TypeError, ValueError):
            average = None

    subjects = _deserialize_subjects(facts)
    interests = _collect_existing_interests(facts)

    pref_school = facts.get("preferred_school") or facts.get("school_target")
    if not pref_school:
        target_schools = facts.get("target_schools")
        if isinstance(target_schools, list) and len(target_schools) == 1:
            pref_school = target_schools[0]
    if not pref_school and campus_scope in {"IIT", "ISB", "ISA"}:
        pref_school = campus_scope.lower()
    preferred_school = (
        str(pref_school).strip().lower()
        if pref_school and str(pref_school).strip().lower() in {"iit", "isb", "isa"}
        else None
    )

    entry_track: EntryTrack | None = None
    if diploma_type or bac_section or diploma_specialty:
        entry_track = infer_entry_track(
            explicit_entry_track=None,
            current_diploma_level=diploma_type,
            bac_section=bac_section,
            diploma_specialty=diploma_specialty,
        )

    missing_required: list[str] = []
    if not diploma_type:
        missing_required.append("diploma_type")
    if entry_track == "bac" and not bac_section:
        missing_required.append("bac_section")
    elif entry_track in {"licence", "passerelle"} and not diploma_specialty:
        missing_required.append("diploma_specialty")
    if average is None and not subjects:
        missing_required.append("average")

    missing_optional: list[str] = []
    if not interests:
        missing_optional.append("interests")

    # Completeness score across the 4 canonical orientation pillars (0.25 each)
    filled = 0
    if diploma_type:
        filled += 1
    if (
        (entry_track == "bac" and bac_section)
        or (entry_track == "prepa")
        or (entry_track in {"licence", "passerelle"} and diploma_specialty)
    ):
        filled += 1
    if average is not None or subjects:
        filled += 1
    if interests:
        filled += 1
    completeness = round(filled / 4.0, 2)

    raw_history = journey_meta.get("status_history")
    status_history: list[CandidateStatus] = (
        [s for s in raw_history if s in _VALID_JOURNEY_STATUSES]
        if isinstance(raw_history, list)
        else []
    )
    if not status_history:
        status_history = [current_status]

    shortlist = (
        list(journey_meta.get("shortlist") or [])
        if isinstance(journey_meta.get("shortlist"), list)
        else []
    )

    return OrientationProfileState(
        diploma_type=diploma_type,
        entry_track=entry_track,
        bac_section=bac_section,
        diploma_specialty=diploma_specialty,
        average=average,
        subjects=subjects,
        interests=interests,
        preferred_school=preferred_school,
        journey_stage=current_status,
        status_history=status_history,
        awaiting_slot=journey_meta.get("awaiting_slot"),
        missing_required_fields=missing_required,
        missing_optional_fields=missing_optional,
        completeness_score=completeness,
        is_ready_for_scoring=(len(missing_required) == 0),
        shortlist=shortlist,
    )


# ---------------------------------------------------------------------------
# Multilingual Progressive Slot-Filling Prompts (FR / Fusha / Derja / Arabizi)
# ---------------------------------------------------------------------------


def _describe_known_facts(profile: OrientationProfileState, lang_code: str) -> str:
    parts: list[str] = []
    if profile.bac_section:
        sec_fr = _BAC_SECTION_LABELS_FR.get(profile.bac_section, profile.bac_section)
        parts.append(sec_fr)
    elif profile.diploma_type:
        spec_suffix = f" ({profile.diploma_specialty})" if profile.diploma_specialty else ""
        parts.append(f"{profile.diploma_type}{spec_suffix}")
    if profile.average is not None:
        parts.append(f"{profile.average:.2f}/20")
    if profile.interests:
        parts.append(", ".join(profile.interests[:3]))
    if not parts:
        return ""
    if settings.LLM_FORCE_FRENCH_OUTPUT:
        return f"Profil déjà noté : {' — '.join(parts)}."
    if lang_code == "ar":
        return f"المعطيات المسجلة حالياً: {' — '.join(parts)}."
    if lang_code == "ar-TN":
        return f"اللي سجلناه لتوّا: {' — '.join(parts)}."
    if lang_code == "ar-TN-arabizi":
        return f"Elli sajjalneh l taw: {' — '.join(parts)}."
    return f"Profil déjà noté : {' — '.join(parts)}."


def build_slot_filling_prompt(
    profile: OrientationProfileState,
    *,
    lang_code: str,
    dialect: DetectedDialect,
) -> tuple[str, str | None, list[str]]:
    """Build a natural, concise slot-filling prompt in the student's exact register."""
    missing = profile.missing_required_fields
    next_slot = missing[0] if missing else None
    ack = _describe_known_facts(profile, lang_code)
    ack_prefix = f"{ack}\n\n" if ack else ""

    use_arabizi = not settings.LLM_FORCE_FRENCH_OUTPUT and (
        lang_code == "ar-TN-arabizi" or dialect == "Arabizi"
    )
    use_fusha = not settings.LLM_FORCE_FRENCH_OUTPUT and lang_code == "ar"
    use_derja = not settings.LLM_FORCE_FRENCH_OUTPUT and lang_code == "ar-TN"

    # Case 1: Nothing about diploma yet (ask diploma/Bac section + average gently)
    if "diploma_type" in missing:
        if use_arabizi:
            reply = (
                f"{ack_prefix}Marhba bik fi SmartCampus AI! Najjem n3awnek ta5tar a7sen filières "
                f"fel IIT, ISB walla ISA men ghir ma ta3mel compte.\n"
                f"Bech nebda n7seb l'éligibilité w score de compatibilité mte3ek, 9olli:\n"
                f"1. Chnowa diplôme mte3ek (Bac + section: Math, Sciences, Info, Technique, "
                f"Éco/Gestion… walla Prépa / Licence Bac+3) ?\n"
                f"2. Chnowa moyenne générale mte3ek (/20) w les domaines elli t7ebhom ?"
            )
            actions = ["Bac Mathématiques", "Bac Sciences Expérimentales", "Bac Économie & Gestion"]
        elif use_fusha:
            reply = (
                f"{ack_prefix}مرحباً بك في SmartCampus AI. يمكنني مساعدتك في اختيار أفضل "
                f"التخصصات المناسبة في IIT وISB وISA دون الحاجة لإنشاء حساب مسبقاً.\n"
                f"لحساب أهليتك وترتيب أفضل التخصصات لك، يرجى تزويدي بما يلي:\n"
                f"1. مستواك الدراسي وشعبتك (بكالوريا: رياضيات، علوم تجريبية، إعلامية، تقنية، "
                f"اقتصاد وتصرف… أو تحضيري / إجازة Bac+3)؟\n"
                f"2. معدلك العام (على 20) والمجالات التي تفضلها؟"
            )
            actions = ["باك رياضيات", "باك علوم تجريبية", "باك اقتصاد وتصرف"]
        elif use_derja:
            reply = (
                f"{ack_prefix}مرحبا بيك في SmartCampus AI! نجم نعاونك تختار أحسن التخصصات "
                f"في IIT ولا ISB ولا ISA من غير ما تعمل كونت.\n"
                f"باش نحسبلك الأهلية ونقترحلك أفضل 2–3 اختصاصات، قلّي:\n"
                f"1. شنوة مستواك الدراسي وشعبتك (باك رياضيات، علوم، إعلامية، تقنية، اقتصاد وتصرف… "
                f"ولا تحضيري / إجازة Bac+3)؟\n"
                f"2. قدّاش معدلك العام (/20) وشنوة المجالات اللي تحبهم؟"
            )
            actions = ["باك رياضيات", "باك علوم تجريبية", "باك اقتصاد وتصرف"]
        else:
            reply = (
                f"{ack_prefix}Je peux vous aider à identifier les 2 à 3 filières les plus "
                f"adaptées à l'IIT, l'ISB ou l'ISA — gratuitement et sans créer de compte.\n"
                f"Pour calculer votre éligibilité et votre score de compatibilité, dites-moi :\n"
                f"1. Votre diplôme actuel et votre section (ex. Bac Mathématiques, Sciences "
                f"Expérimentales, Informatique, Technique, Éco/Gestion, Prépa ou Licence Bac+3)\n"
                f"2. Votre moyenne générale (/20) et vos domaines ou matières préférés."
            )
            actions = ["Bac Mathématiques", "Bac Sciences Expérimentales", "Licence Bac+3"]
        return reply, "diploma_type", actions

    # Case 2: Diploma is BAC/L1/L2 but Bac section is missing
    if "bac_section" in missing:
        ask_avg_too = "average" in missing
        if use_arabizi:
            extra = " w 9adech moyenne générale mte3ek (/20)" if ask_avg_too else ""
            reply = (
                f"{ack_prefix}Chnowa section mte3 el Bac mte3ek (Math, Sciences Exp, Info, "
                f"Technique, Éco/Gestion, Lettres walla Sport){extra} ?"
            )
            actions = ["Bac Math", "Bac Sciences", "Bac Info", "Bac Éco/Gestion"]
        elif use_fusha:
            extra = " وما هو معدلك العام (/20)" if ask_avg_too else ""
            reply = (
                f"{ack_prefix}ما هي شعبة البكالوريا الخاصة بك (رياضيات، علوم تجريبية، إعلامية، "
                f"تقنية، اقتصاد وتصرف، آداب أو رياضة){extra}؟"
            )
            actions = ["باك رياضيات", "باك علوم تجريبية", "باك إعلامية", "باك اقتصاد وتصرف"]
        elif use_derja:
            extra = " وقدّاش معدلك العام (/20)" if ask_avg_too else ""
            reply = (
                f"{ack_prefix}شنوة شعبة الباك متاعك (رياضيات، علوم تجريبية، إعلامية، تقنية، "
                f"اقتصاد وتصرف، آداب ولا رياضة){extra}؟"
            )
            actions = ["باك رياضيات", "باك علوم تجريبية", "باك إعلامية", "باك اقتصاد وتصرف"]
        else:
            extra = " ainsi que votre moyenne générale (/20)" if ask_avg_too else ""
            reply = (
                f"{ack_prefix}Quelle est votre section du Baccalauréat (Mathématiques, Sciences "
                f"Expérimentales, Informatique, Technique, Économie & Gestion, Lettres ou "
                f"Sport){extra} ?"
            )
            actions = [
                "Bac Mathématiques",
                "Bac Sciences Exp",
                "Bac Informatique",
                "Bac Éco/Gestion",
            ]
        return reply, "bac_section", actions

    # Case 3: Bac+3 / Licence track missing specialty
    if "diploma_specialty" in missing:
        ask_avg_too = "average" in missing
        if use_arabizi:
            extra = " w 9adech moyenne mte3ek (/20)" if ask_avg_too else ""
            reply = (
                f"{ack_prefix}Chnowa spécialité mte3 el Licence / Bac+3 mte3ek (ex. Informatique, "
                f"Data, Gestion, Finance, Architecture){extra} ?"
            )
        elif use_fusha:
            extra = " وما هو معدلك العام (/20)" if ask_avg_too else ""
            reply = (
                f"{ack_prefix}ما هو تخصص الإجازة أو شهادة Bac+3 الخاصة بك (مثلاً: إعلامية، "
                f"علم البيانات، تصرف، مالية، هندسة معمارية){extra}؟"
            )
        elif use_derja:
            extra = " وقدّاش معدلك (/20)" if ask_avg_too else ""
            reply = (
                f"{ack_prefix}شنوة اختصاص الإجازة / Bac+3 متاعك (مثلاً: إعلامية، داتا، تصرف، "
                f"مالية، عمارة){extra}؟"
            )
        else:
            extra = " ainsi que votre moyenne générale (/20)" if ask_avg_too else ""
            reply = (
                f"{ack_prefix}Quelle est la spécialité de votre Licence / Bac+3 (ex. Informatique, "
                f"Data, Sciences de Gestion, Architecture){extra} ?"
            )
        return (
            reply,
            "diploma_specialty",
            ["Licence Informatique", "Licence Gestion", "Architecture"],
        )

    # Case 4: Average is the last required slot before running SA-79 scoring
    ask_interests = not profile.interests
    if use_arabizi:
        interest_q = (
            " w chnowa les domaines walla matières elli t7ebhom (IA, logiciel, finance…) ?"
            if ask_interests
            else " ?"
        )
        reply = (
            f"{ack_prefix}Parfait ! B9at haja barka bech na3tik top 2–3 filières compatibles : "
            f"9adech moyenne générale mte3ek (/20){interest_q}"
        )
        actions = ["Moyenne 14.5 — IA & Logiciel", "Moyenne 13.5 — Finance & Business"]
    elif use_fusha:
        interest_q = (
            " وما هي المجالات أو المواد التي تفضلها (ذكاء اصطناعي، برمجة، مالية…)؟"
            if ask_interests
            else "؟"
        )
        reply = (
            f"{ack_prefix}ممتاز! لم يتبقَّ سوى معطى واحد لحساب أهليتك وترتيب أفضل 2–3 "
            f"تخصصات لك: ما هو معدلك العام (/20){interest_q}"
        )
        actions = ["معدل 14.5 — ذكاء اصطناعي وبرمجة", "معدل 13.5 — مالية وإدارة أعمال"]
    elif use_derja:
        interest_q = (
            " وشنوة المجالات ولا المواد اللي تحبهم (ذكاء اصطناعي، برمجة، مالية…)؟"
            if ask_interests
            else "؟"
        )
        reply = (
            f"{ack_prefix}ممتاز! بقت حاجة برك باش نحسبلك الأهلية ونقترحلك أفضل 2–3 اختصاصات: "
            f"قدّاش معدلك العام (/20){interest_q}"
        )
        actions = ["معدلي 14.5 — ذكاء اصطناعي وبرمجة", "معدلي 13.5 — مالية وتصرف"]
    else:
        interest_q = (
            " et quels sont vos domaines ou matières préférés (IA, logiciel, finance, "
            "architecture…) ?"
            if ask_interests
            else " ?"
        )
        reply = (
            f"{ack_prefix}Parfait ! Il ne me manque plus que votre moyenne générale (/20) pour "
            f"évaluer votre éligibilité et calculer votre shortlist personnalisée de 2 à 3 "
            f"filières{interest_q}"
        )
        actions = ["Moyenne 14.5 — IA & Logiciel", "Moyenne 13.5 — Finance & Management"]
    return reply, next_slot or "average", actions


# ---------------------------------------------------------------------------
# Multilingual Shortlist & Cited Explanation Formatter (1.3_Gatekeeper + 1.5_Advisor)
# ---------------------------------------------------------------------------


def format_shortlist_recommendation(
    evaluation: EligibilityEvaluationResponse,
    profile: OrientationProfileState,
    *,
    lang_code: str,
    dialect: DetectedDialect,
    is_authenticated: bool,
) -> tuple[str, list[ChatCitation], ActionPrompt | None, list[str]]:
    """Format SA-79 Gatekeeper + Advisor results into a cited multilingual reply (Give-or-Keep)."""
    use_arabizi = not settings.LLM_FORCE_FRENCH_OUTPUT and (
        lang_code == "ar-TN-arabizi" or dialect == "Arabizi"
    )
    use_fusha = not settings.LLM_FORCE_FRENCH_OUTPUT and lang_code == "ar"
    use_derja = not settings.LLM_FORCE_FRENCH_OUTPUT and lang_code == "ar-TN"

    citations: list[ChatCitation] = []
    recs = evaluation.recommendations[:3]

    # Case A: Eligible / Conditional Review with ranked shortlist
    if evaluation.overall_status in {"ELIGIBLE", "CONDITIONAL_REVIEW"} and recs:
        lines: list[str] = []
        avg_str = (
            f"{evaluation.evaluated_average:.2f}/20"
            if evaluation.evaluated_average is not None
            else "n/a"
        )
        profile_tag = (
            _BAC_SECTION_LABELS_FR.get(profile.bac_section, profile.bac_section)
            if profile.bac_section
            else (profile.diploma_specialty or profile.diploma_type or "Profil déclaré")
        )

        if use_arabizi:
            lines.append(
                f"Hetha résumé mte3 pré-évaluation mte3ek ({profile_tag}, moyenne {avg_str}) "
                f"— statut : {evaluation.overall_status}. Hethoma top {len(recs)} filières "
                f"recommandées lik :"
            )
        elif use_fusha:
            lines.append(
                f"بناءً على معطياتك ({profile_tag}، المعدل {avg_str}) — الحالة: "
                f"{evaluation.overall_status}. إليك أفضل {len(recs)} تخصصات مقترحة لك:"
            )
        elif use_derja:
            lines.append(
                f"حسب معطياتك ({profile_tag}، المعدل {avg_str}) — الحالة: "
                f"{evaluation.overall_status}. هاذم أفضل {len(recs)} اختصاصات يناسبوك:"
            )
        else:
            lines.append(
                f"Voici votre pré-évaluation indicative ({profile_tag}, moyenne {avg_str}) — "
                f"statut : **{evaluation.overall_status}**. Voici votre shortlist personnalisée "
                f"(top {len(recs)} filières) :"
            )

        for idx, rec in enumerate(recs, start=1):
            citations.append(
                ChatCitation(
                    id=f"sa79-rec-{rec.program_code.lower()}",
                    documentTitle=f"{rec.program_title} ({rec.school_code.upper()})",
                    source_document=rec.source_document,
                    school=rec.school_code.upper(),
                    school_code=rec.school_code,
                    program=rec.program_code,
                    section="Prérequis & score de compatibilité (SA-79)",
                    snippet=rec.explanation[:300],
                    relevance_score=round(min(1.0, rec.compatibility_score / 100.0), 4),
                )
            )
            breakdown_parts = [
                f"{b.criterion}: {b.raw_score:.0f}/100 ({int(b.weight * 100)}%)"
                for b in rec.score_breakdown
            ]
            lines.append(
                f"{idx}. **{rec.program_title}** (`{rec.program_code}`, {rec.school_code.upper()}) "
                f"— Score de compatibilité : **{rec.compatibility_score:.1f}/100** "
                f"({rec.eligibility_verdict}) [Source {idx}]\n"
                f"   • Détail : {' · '.join(breakdown_parts)}\n"
                f"   • Explication : {rec.explanation}"
            )

        # Gentle refinement hint when interests were not declared yet
        if not profile.interests:
            if use_arabizi:
                lines.append(
                    "Tnajjem t9olli chnowa les domaines elli t7ebhom (IA, logiciel, finance, "
                    "architecture…) bech nrafinilik l'ordre mte3 shortlist."
                )
            elif use_fusha:
                lines.append(
                    "يمكنك ذكر مجالاتك أو موادك المفضلة لتخصيص هذا الترتيب بدقة أكبر."
                )
            elif use_derja:
                lines.append(
                    "تنجم تزيد تقلّي شنوة المجالات اللي تحبهم باش نزيد ندققلك الترتيب."
                )
            else:
                lines.append(
                    "Vous pouvez aussi me préciser vos domaines ou matières préférés pour affiner "
                    "ce classement."
                )

        # Give-or-Keep soft login invitation AFTER showing the shortlist + HITL disclaimer
        if not is_authenticated:
            if use_arabizi:
                lines.append(
                    "Bech tsajjel shortlist mte3ek, tab3ath relevé de notes (VLM) walla tebda "
                    "préinscription, tnajjem tconnecti walla ta3mel compte gratuit (Give or Keep). "
                    "Rappel : hedhi pré-évaluation indicative, w décision finale mte3 l'admission "
                    "terja3 lel NAU Responsable."
                )
                actions = [
                    "Sauvegarder ma shortlist (connexion)",
                    "Comparer deux filières",
                    "Affiner avec mes matières",
                ]
            elif use_fusha:
                lines.append(
                    "لحفظ قائمتك المختصرة أو رفع كشف الأعداد الرسمي أو بدء التسجيل الأولي، يمكنك "
                    "تسجيل الدخول الآن (حساب مجاني). تنبيه: هذا التقييم استرشادي فقط، والقرار "
                    "النهائي للقبول يعود حصرياً لمسؤول NAU البشري."
                )
                actions = [
                    "حفظ القائمة المختصرة (تسجيل الدخول)",
                    "مقارنة تخصصين",
                    "أسئلة حول الفروع",
                ]
            elif use_derja:
                lines.append(
                    "كان تحب تسجل القائمة هاذي، تبعث كشف الأعداد متاعك ولا تبدأ الترسيم الأولي، "
                    "تنجم تعمل كونت مجاني وتكونيكتي. ملاحظة: هذا تقييم استرشادي برك، والقرار "
                    "النهائي في القبول يرجع لمسؤول NAU البشري."
                )
                actions = ["تسجيل القائمة (فتح كونت)", "مقارنة بين تخصصين", "أسئلة على الاختصاصات"]
            else:
                lines.append(
                    "Pour **sauvegarder votre shortlist**, téléverser votre relevé officiel (VLM) "
                    "ou démarrer votre préinscription, vous pouvez maintenant créer un compte "
                    "gratuit ou vous connecter.\n"
                    "_Rappel HITL : cette pré-évaluation est indicative ; la décision finale "
                    "d'admission appartient exclusivement au NAU Responsable humain._"
                )
                actions = [
                    "Sauvegarder ma shortlist (se connecter)",
                    "Comparer deux filières",
                    "Téléverser mon relevé officiel",
                ]
        else:
            if use_arabizi:
                lines.append(
                    "Shortlist mte3ek tnajjem tetba3 directement lel préinscription w upload "
                    "relevé officiel. Décision finale terja3 lel NAU Responsable."
                )
            elif use_fusha:
                lines.append(
                    "يمكنك الآن تأكيد قائمتك المختصرة ورفع كشف الأعداد لبدء التسجيل الأولي. "
                    "القرار النهائي يعود حصرياً لمسؤول NAU البشري."
                )
            elif use_derja:
                lines.append(
                    "تنجم توا تأكد القائمة متاعك وتبعث كشف الأعداد باش تبدأ الترسيم الأولي. "
                    "القرار النهائي يرجع لمسؤول NAU البشري."
                )
            else:
                lines.append(
                    "Vous pouvez maintenant confirmer votre shortlist, téléverser votre relevé "
                    "officiel ou démarrer votre préinscription.\n"
                    "_Rappel HITL : la décision finale d'admission appartient exclusivement au "
                    "NAU Responsable humain._"
                )
            actions = [
                "Confirmer ma shortlist",
                "Téléverser mon relevé officiel",
                "Démarrer ma préinscription",
            ]

        return "\n\n".join(lines), citations, "CONFIRM_SHORTLIST", actions

    # Case B: INELIGIBLE — cite exact PostgreSQL blocking rules constructively (never reject!)
    sample_failed = [
        gk for gk in evaluation.gatekeeper_results if gk.verdict == "INELIGIBLE"
    ][:3]
    lines = []
    if use_arabizi:
        lines.append(
            "Selon les règles officielles du catalogue NAU, profil mte3ek l taw ma ykafich "
            "les prérequis directs mte3 les filières évaluées (statut : INELIGIBLE) :"
        )
    elif use_fusha:
        lines.append(
            "وفقاً للشروط الرسمية المسجلة في قاعدة بيانات NAU، المعطيات الحالية لا تستوفي "
            "شروط القبول المباشر للتخصصات التي تم تقييمها (الحالة: INELIGIBLE):"
        )
    elif use_derja:
        lines.append(
            "حسب الشروط الرسمية متاع NAU، المعطيات الحالية ما تستوفيش الشروط المباشرة "
            "للاختصاصات اللي قيّمناها (الحالة: INELIGIBLE):"
        )
    else:
        lines.append(
            "D'après les prérequis officiels enregistrés dans le catalogue NAU, votre profil "
            "déclaré ne remplit pas encore les conditions d'accès direct pour les filières "
            "évaluées (statut : **INELIGIBLE**) :"
        )

    for idx, gk in enumerate(sample_failed, start=1):
        citations.append(
            ChatCitation(
                id=f"sa79-rule-{gk.program_code.lower()}",
                documentTitle=f"Prérequis — {gk.program_title} ({gk.school_code.upper()})",
                source_document=gk.source_document,
                school=gk.school_code.upper(),
                school_code=gk.school_code,
                program=gk.program_code,
                section="Règles d'éligibilité (1.3_Gatekeeper)",
                snippet=gk.summary_reason[:300],
            )
        )
        lines.append(
            f"- **{gk.program_title}** (`{gk.program_code}`) : {gk.summary_reason} [Source {idx}]"
        )

    if use_arabizi:
        lines.append(
            "Hedhi pré-évaluation indicative barka : tnajjem tjarreb tbadel l'école (IIT / ISB / "
            "ISA), tverifi les notes mte3ek, walla ta7ki m3a NAU Responsable bech ychouf dossier "
            "mte3ek."
        )
    elif use_fusha:
        lines.append(
            "هذا التقييم استرشادي فقط وليس قرار رفض رسمي. يمكنك استكشاف مسارات بديلة عبر "
            "IIT / ISB / ISA أو استشارة مسؤول NAU لدراسة وضعيتك."
        )
    elif use_derja:
        lines.append(
            "هذا تقييم استرشادي برك وما هوش رفض رسمي. تنجم تشوف اختصاصات أخرى في IIT / ISB / "
            "ISA ولا تتواصل مع مسؤول NAU باش يدرس ملفك."
        )
    else:
        lines.append(
            "Ceci est une pré-évaluation indicative (pas une décision finale de refus). Vous "
            "pouvez vérifier vos informations, explorer d'autres écoles NAU (IIT / ISB / ISA) "
            "ou demander l'avis du **NAU Responsable** humain."
        )

    return (
        "\n\n".join(lines),
        citations,
        None,
        [
            "Explorer d'autres écoles (IIT / ISB / ISA)",
            "Vérifier mes informations",
            "Contacter NAU",
        ],
    )


# ---------------------------------------------------------------------------
# Status Progression & Core Orientation Journey Engine
# ---------------------------------------------------------------------------


def _append_status_hop(
    history: list[CandidateStatus],
    target: CandidateStatus,
    *,
    current: CandidateStatus,
) -> CandidateStatus:
    """Validate and record a single HITL-compliant candidate status transition."""
    assert_vision_status_transition_allowed(target, current_status=current)
    if not history or history[-1] != target:
        history.append(target)
    return target


async def advance_orientation_journey(
    db: AsyncSession | None,
    *,
    message: str,
    existing_facts: dict[str, Any] | None = None,
    current_status: CandidateStatus = "ANONYMOUS",
    lang_code: str = "fr",
    dialect: DetectedDialect = "French",
    is_authenticated: bool = False,
    campus_scope: CampusScope = "all",
    candidate_id: str | None = None,
) -> OrientationJourneyTurnResult:
    """Advance Steps 1–4 of the conversational orientation journey deterministically.

    1. Extracts new academic facts from ``message`` and merges them with ``existing_facts``.
    2. Computes profile completeness (`diploma_type`, `bac_section`/`diploma_specialty`,
       `average`, `interests`).
    3. If required facts are missing -> transitions to ``PROFILING`` and returns a localized
       progressive slot-filling prompt (FR / Fusha / Derja / Arabizi) without prompting login.
    4. Once required facts are known and ``db`` is available -> automatically invokes SA-79
       ``1.3_Gatekeeper`` & ``1.5_Advisor`` (``evaluate_eligibility_and_compatibility``),
       progresses ``PROFILING -> ELIGIBLE -> ORIENTED`` (or ``PROFILING -> INELIGIBLE``),
       and returns the ranked top 2–3 track shortlist with cited explanations.
    """
    merged_facts, newly_extracted = extract_profile_facts_from_message(
        message,
        existing_facts=existing_facts,
        campus_scope=campus_scope,
    )
    profile = build_profile_state(
        merged_facts,
        current_status=current_status,
        campus_scope=campus_scope,
    )
    history = list(profile.status_history)
    # Preserve initial actor entry stage when VisionSupervisor already moved ANONYMOUS -> PROFILING
    initial_stage: CandidateStatus = "AUTHENTICATED" if is_authenticated else "ANONYMOUS"
    if not (existing_facts or {}).get("orientation_journey") and history == ["PROFILING"]:
        history = [initial_stage, "PROFILING"]
    effective_status: CandidateStatus = current_status
    preserve_post_orientation = current_status in _POST_ORIENTATION_STATUSES

    # Step 2: Profile still incomplete -> PROFILING + progressive slot-filling prompt
    if not profile.is_ready_for_scoring:
        if not preserve_post_orientation and effective_status in {
            "ANONYMOUS",
            "AUTHENTICATED",
            "DORMANT",
            "INELIGIBLE",
        }:
            effective_status = _append_status_hop(
                history,
                "PROFILING",
                current=effective_status,
            )

        prompt_text, awaiting_slot, suggested = build_slot_filling_prompt(
            profile,
            lang_code=lang_code,
            dialect=dialect,
        )
        profile = profile.model_copy(
            update={
                "journey_stage": effective_status,
                "status_history": history,
                "awaiting_slot": awaiting_slot,
            }
        )
        merged_facts["orientation_journey"] = {
            "stage": effective_status,
            "status_history": history,
            "awaiting_slot": awaiting_slot,
            "missing_required_fields": profile.missing_required_fields,
            "missing_optional_fields": profile.missing_optional_fields,
            "completeness_score": profile.completeness_score,
            "last_language": lang_code,
            "last_dialect": dialect,
            "shortlist": profile.shortlist,
        }
        return OrientationJourneyTurnResult(
            handled=True,
            profile=profile,
            next_status=effective_status,
            active_sub_agent="1.3_Gatekeeper",
            reply_text=prompt_text,
            suggested_actions=suggested,
            action_prompt=None,
            updated_declared_facts=merged_facts,
            newly_extracted_fields=newly_extracted,
        )

    # Profile has all required facts, but no DB session is attached (e.g. offline DB-less unit test)
    if db is None:
        if not preserve_post_orientation and effective_status in {"ANONYMOUS", "AUTHENTICATED"}:
            effective_status = _append_status_hop(
                history,
                "PROFILING",
                current=effective_status,
            )
        profile = profile.model_copy(
            update={
                "journey_stage": effective_status,
                "status_history": history,
                "awaiting_slot": None,
            }
        )
        merged_facts["orientation_journey"] = {
            "stage": effective_status,
            "status_history": history,
            "awaiting_slot": None,
            "missing_required_fields": [],
            "missing_optional_fields": profile.missing_optional_fields,
            "completeness_score": profile.completeness_score,
            "shortlist": profile.shortlist,
        }
        return OrientationJourneyTurnResult(
            handled=False,
            profile=profile,
            next_status=effective_status,
            active_sub_agent="1.5_Advisor",
            updated_declared_facts=merged_facts,
            newly_extracted_fields=newly_extracted,
        )

    # Steps 3 & 4: Invoke SA-79 1.3_Gatekeeper & 1.5_Advisor against PostgreSQL catalog
    school_filter: SchoolScopeFilter = (
        profile.preferred_school  # type: ignore[assignment]
        if profile.preferred_school in {"iit", "isb", "isa"}
        else "all"
    )
    cand_uuid: UUID | None = None
    if is_authenticated and candidate_id:
        try:
            cand_uuid = UUID(str(candidate_id))
        except ValueError:
            cand_uuid = None

    eval_req = EligibilityEvaluationRequest(
        candidate_id=cand_uuid,
        entry_track=profile.entry_track,
        current_diploma_level=profile.diploma_type,
        bac_section=profile.bac_section,
        diploma_specialty=profile.diploma_specialty,
        general_average=profile.average,
        subjects=profile.subjects,
        interests=profile.interests,
        school_scope=school_filter,
        top_n=3,
    )

    t0 = time.perf_counter_ns()
    evaluation = await evaluate_eligibility_and_compatibility(db, eval_req)
    elapsed_ms = max(0, int((time.perf_counter_ns() - t0) / 1_000_000))

    # If the DB returned zero programs (e.g. AsyncMock DB in an isolated unit test), do not
    # fabricate an INELIGIBLE verdict — fall back gracefully.
    if evaluation.total_programs_evaluated == 0:
        return OrientationJourneyTurnResult(
            handled=False,
            profile=profile,
            next_status=effective_status,
            active_sub_agent="1.5_Advisor",
            updated_declared_facts=merged_facts,
            newly_extracted_fields=newly_extracted,
        )

    # Record explicit progression hops:
    # ANONYMOUS/AUTHENTICATED -> PROFILING -> ELIGIBLE | INELIGIBLE -> ORIENTED
    intermediate_elig: CandidateStatus | None = None
    if not preserve_post_orientation:
        if effective_status in {"ANONYMOUS", "AUTHENTICATED", "DORMANT"}:
            effective_status = _append_status_hop(history, "PROFILING", current=effective_status)

        if evaluation.overall_status in {"ELIGIBLE", "CONDITIONAL_REVIEW"} and (
            evaluation.recommendations
        ):
            if effective_status != "ORIENTED":
                if effective_status in {"PROFILING", "INELIGIBLE"}:
                    if effective_status == "INELIGIBLE":
                        effective_status = _append_status_hop(
                            history, "PROFILING", current=effective_status
                        )
                    effective_status = _append_status_hop(
                        history, "ELIGIBLE", current=effective_status
                    )
                    intermediate_elig = "ELIGIBLE"
                elif effective_status == "ELIGIBLE":
                    intermediate_elig = "ELIGIBLE"
                effective_status = _append_status_hop(
                    history, "ORIENTED", current=effective_status
                )
            else:
                intermediate_elig = "ELIGIBLE"
        else:
            if effective_status in {"PROFILING", "ANONYMOUS", "AUTHENTICATED"}:
                effective_status = _append_status_hop(
                    history, "INELIGIBLE", current=effective_status
                )
            elif effective_status == "INELIGIBLE":
                pass
            intermediate_elig = "INELIGIBLE"

    reply_text, citations, action_prompt, suggested_actions = format_shortlist_recommendation(
        evaluation,
        profile,
        lang_code=lang_code,
        dialect=dialect,
        is_authenticated=is_authenticated,
    )

    shortlist_dicts = [
        {
            "rank": rec.rank,
            "program_code": rec.program_code,
            "program_title": rec.program_title,
            "school_code": rec.school_code,
            "compatibility_score": rec.compatibility_score,
            "eligibility_verdict": rec.eligibility_verdict,
            "explanation": rec.explanation,
            "source_document": rec.source_document,
        }
        for rec in evaluation.recommendations[:3]
    ]

    tool_calls: list[ToolCallRecord] = [
        ToolCallRecord(
            tool_name="evaluate_eligibility_tool",
            sub_agent="1.3_Gatekeeper",
            permission_level="PUBLIC_READ",
            arguments={
                "diploma_type": profile.diploma_type,
                "bac_section": profile.bac_section,
                "average": profile.average,
                "school_scope": school_filter,
            },
            status="EXECUTED",
            result_summary=(
                f"overall={evaluation.overall_status}, eligible={evaluation.eligible_count}, "
                f"conditional={evaluation.conditional_review_count}, "
                f"ineligible={evaluation.ineligible_count}"
            ),
            source_attribution="PostgreSQL core.program & core.program_prerequisite (SA-79)",
            latency_ms=elapsed_ms,
        ),
    ]
    if shortlist_dicts:
        tool_calls.append(
            ToolCallRecord(
                tool_name="compute_compatibility_score_tool",
                sub_agent="1.5_Advisor",
                permission_level="PUBLIC_READ",
                arguments={
                    "interests": profile.interests,
                    "subjects_count": len(profile.subjects),
                    "top_n": 3,
                },
                status="EXECUTED",
                result_summary=(
                    "top="
                    + ", ".join(
                        f"{item['program_code']}({item['compatibility_score']})"
                        for item in shortlist_dicts
                    )
                ),
                source_attribution="1.5_Advisor score_compatibilite() (SA-79)",
                latency_ms=elapsed_ms,
            )
        )

    active_sub_agent: VisionSubAgent = "1.5_Advisor" if shortlist_dicts else "1.3_Gatekeeper"
    profile = profile.model_copy(
        update={
            "journey_stage": effective_status,
            "status_history": history,
            "awaiting_slot": None,
            "shortlist": shortlist_dicts,
        }
    )
    merged_facts["orientation_journey"] = {
        "stage": effective_status,
        "status_history": history,
        "awaiting_slot": None,
        "missing_required_fields": [],
        "missing_optional_fields": profile.missing_optional_fields,
        "completeness_score": profile.completeness_score,
        "last_language": lang_code,
        "last_dialect": dialect,
        "eligibility_verdict": evaluation.overall_status,
        "shortlist": shortlist_dicts,
    }
    if shortlist_dicts:
        merged_facts["preferred_tracks"] = [item["program_code"] for item in shortlist_dicts]

    return OrientationJourneyTurnResult(
        handled=True,
        profile=profile,
        next_status=effective_status,
        intermediate_eligibility_status=intermediate_elig,
        active_sub_agent=active_sub_agent,
        reply_text=reply_text,
        citations=citations,
        tool_calls=tool_calls,
        action_prompt=action_prompt,
        suggested_actions=suggested_actions,
        evaluation=evaluation,
        updated_declared_facts=merged_facts,
        newly_extracted_fields=newly_extracted,
    )


# ---------------------------------------------------------------------------
# Persistence Helpers (Redis Guest Session & PostgreSQL CandidateProfile)
# ---------------------------------------------------------------------------


def build_guest_session_patch(
    *,
    declared_facts: dict[str, Any],
    candidate_status: CandidateStatus,
    rolling_summary: str | None = None,
) -> dict[str, Any]:
    """Build Redis GuestSessionService hash patch compatible with SA-25/SA-78/SA-74."""
    patch: dict[str, Any] = {
        "step": candidate_status,
        "declared_facts": declared_facts,
    }
    if rolling_summary is not None:
        patch["rolling_summary"] = rolling_summary
    if declared_facts.get("current_education_level"):
        patch["current_education_level"] = declared_facts["current_education_level"]
    if declared_facts.get("bac_section"):
        patch["bac_section"] = declared_facts["bac_section"]
    if declared_facts.get("declared_overall_avg") is not None:
        patch["declared_overall_avg"] = declared_facts["declared_overall_avg"]
    if declared_facts.get("preferred_school"):
        patch["school_target"] = declared_facts["preferred_school"]
    return patch


async def persist_orientation_state(
    *,
    session_id: str,
    is_authenticated: bool,
    candidate_id: str | None,
    declared_facts: dict[str, Any],
    candidate_status: CandidateStatus,
    rolling_summary: str | None = None,
    redis_client: Redis | None = None,
    db: AsyncSession | None = None,
) -> None:
    """Persist orientation facts & lifecycle status to Redis (guest) or PostgreSQL (candidate)."""
    if not is_authenticated:
        guest_ttl = settings.GUEST_SESSION_TTL_SECONDS
        guest_svc = GuestSessionService(redis_client=redis_client, default_ttl=guest_ttl)
        patch = build_guest_session_patch(
            declared_facts=declared_facts,
            candidate_status=candidate_status,
            rolling_summary=rolling_summary,
        )
        await guest_svc.update_fields(session_id, patch, ttl_seconds=guest_ttl)
        return

    if not candidate_id or db is None:
        return

    cand_uuid = UUID(str(candidate_id))
    cand_row = await db.get(Candidate, cand_uuid)
    cand_profile = await db.get(CandidateProfile, cand_uuid)
    now = datetime.now(UTC)

    if cand_profile is None and isinstance(cand_row, Candidate):
        cand_profile = CandidateProfile(
            candidate_id=cand_uuid,
            facts={},
            summary="",
        )
        db.add(cand_profile)

    if cand_profile is not None:
        existing = dict(cand_profile.facts) if isinstance(cand_profile.facts, dict) else {}
        existing.update(declared_facts)
        cand_profile.facts = existing
        if declared_facts.get("current_education_level"):
            cand_profile.current_education_level = str(declared_facts["current_education_level"])
        if declared_facts.get("current_specialty"):
            cand_profile.current_specialty = str(declared_facts["current_specialty"])
        if declared_facts.get("declared_overall_avg") is not None:
            cand_profile.declared_overall_avg = Decimal(
                f"{float(declared_facts['declared_overall_avg']):.2f}"
            )
        if rolling_summary:
            cand_profile.summary = rolling_summary[:1200]
        cand_profile.updated_at = now

    if isinstance(cand_row, Candidate) and cand_row.status not in _POST_ORIENTATION_STATUSES:
        prev_status = cand_row.status
        try:
            assert_vision_status_transition_allowed(
                candidate_status,
                current_status=prev_status,
            )
            cand_row.status = candidate_status
            if declared_facts.get("preferred_school") and not cand_row.school_target:
                cand_row.school_target = str(declared_facts["preferred_school"]).lower()
            cand_row.updated_at = now
        except (PermissionError, ValueError):
            logger.debug(
                "Skipped Candidate.status transition %s -> %s",
                prev_status,
                candidate_status,
            )

    await db.commit()


class OrientationDialogueManager:
    """High-level facade coordinating progressive multi-turn orientation state & persistence."""

    def __init__(
        self,
        *,
        redis_client: Redis | None = None,
    ) -> None:
        self._redis = redis_client

    async def process_turn(
        self,
        db: AsyncSession | None,
        *,
        session_id: str,
        message: str,
        lang_code: str = "fr",
        dialect: DetectedDialect = "French",
        is_authenticated: bool = False,
        candidate_id: str | None = None,
        campus_scope: CampusScope = "all",
    ) -> OrientationJourneyTurnResult:
        """Load persisted profile/status, advance Steps 1–4, and save updated state."""
        existing_facts: dict[str, Any] = {}
        current_status: CandidateStatus = "AUTHENTICATED" if is_authenticated else "ANONYMOUS"

        if not is_authenticated:
            guest_svc = GuestSessionService(
                redis_client=self._redis,
                default_ttl=settings.GUEST_SESSION_TTL_SECONDS,
            )
            try:
                guest_data = await guest_svc.get_session(session_id)
                if guest_data:
                    if isinstance(guest_data.get("declared_facts"), dict):
                        existing_facts.update(guest_data["declared_facts"])
                    raw_step = guest_data.get("step")
                    if isinstance(raw_step, str) and raw_step in _VALID_JOURNEY_STATUSES:
                        current_status = raw_step  # type: ignore[assignment]
            except Exception as exc:
                logger.debug("Guest session load skipped for %s: %s", session_id, exc)
        elif candidate_id and db is not None:
            try:
                cand_uuid = UUID(str(candidate_id))
                prof = await db.get(CandidateProfile, cand_uuid)
                if prof is not None:
                    if isinstance(prof.facts, dict):
                        existing_facts.update(prof.facts)
                    if prof.current_education_level:
                        existing_facts.setdefault(
                            "current_education_level", prof.current_education_level
                        )
                    if prof.current_specialty:
                        existing_facts.setdefault("current_specialty", prof.current_specialty)
                    if prof.declared_overall_avg is not None:
                        existing_facts.setdefault(
                            "declared_overall_avg", float(prof.declared_overall_avg)
                        )
                cand = await db.get(Candidate, cand_uuid)
                if isinstance(cand, Candidate) and cand.status in _VALID_JOURNEY_STATUSES:
                    current_status = cand.status  # type: ignore[assignment]
            except Exception as exc:
                logger.debug("Candidate profile load skipped for %s: %s", candidate_id, exc)

        result = await advance_orientation_journey(
            db,
            message=message,
            existing_facts=existing_facts,
            current_status=current_status,
            lang_code=lang_code,
            dialect=dialect,
            is_authenticated=is_authenticated,
            campus_scope=campus_scope,
            candidate_id=candidate_id,
        )

        try:
            await persist_orientation_state(
                session_id=session_id,
                is_authenticated=is_authenticated,
                candidate_id=candidate_id,
                declared_facts=result.updated_declared_facts,
                candidate_status=result.next_status,
                redis_client=self._redis,
                db=db,
            )
        except Exception as exc:
            logger.debug("Orientation state persistence skipped: %s", exc)
            if db is not None:
                try:
                    await db.rollback()
                except Exception:
                    pass

        return result
