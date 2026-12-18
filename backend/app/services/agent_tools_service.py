"""Agentic Tool Registry, Typed Pydantic Schemas, Selection & Dispatcher (SA-70 / GitHub #66).

Implements `ToolDispatcherProtocol` for the **VISION** LangGraph supervisor:
- Registers all 12 canonical VISION sub-agent tools (`1.2_Librarian` RAG & catalog,
  `1.3_Gatekeeper` deterministic eligibility rules, `1.4_Reader` VLM transcript status,
  `1.5_Advisor` transparent compatibility scoring, `1.6_Registrar` pre-inscription / QCM /
  read-only `core.slot` availability lookup).
- Strictly validates every tool input and output using Pydantic v2 schemas.
- Exports OpenAI-compatible JSON Schema tool definitions (`to_openai_tools`) for local-first
  function calling (`qwen3:8b`, `SmartCampus-Qwen-V4`, vLLM, or any OpenAI-compatible server) with
  multilingual (FR, Fusha, Derja, Arabizi) deterministic fallback tool selection.

Non-negotiable SmartCampus AI (SC V3) invariants:
- Humans decide admissions (HITL): no tool may set `ADMITTED`, `WAITLIST`, or `REJECTED`.
- Zero hallucinated program facts: fees, prerequisites, and catalog tracks come strictly from
  PostgreSQL (`core.program*`) or `knowledge.chunks` RAG retrieval, never hardcoded figures.
- Strict VISION <-> JARVIS decoupling: `list_available_slots_tool` performs a read-only SQL
  query on `core.slot` without importing JARVIS scheduling workers or booking mutators.
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import VISITOR_ROLE_ALIASES, CurrentActor, is_candidate_role
from app.models.catalog import Program, ProgramPrerequisite
from app.models.users import (
    AuditLog,
    Candidate,
    CandidateDocument,
    CandidateProfile,
    DeclaredGrade,
)
from app.schemas.agent import (
    FORBIDDEN_AGENT_STATUSES,
    ActionGuardDecision,
    ActionGuardProtocol,
    AgentToolSpec,
    CampusScope,
    SchoolCodeLower,
    ToolCallRecord,
    ToolExecutionContext,
    ToolExecutionResult,
    ToolPermissionLevel,
)
from app.schemas.catalog import DegreeLevel, EntryTrack
from app.schemas.chat import ActionPrompt, ChatCitation, CragStatus, VisionSubAgent
from app.schemas.preinscription import PreinscriptionCreateRequest
from app.services import catalog_service, rag_retrieval_service

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Canonical Program Code Aliases (verified against core.program / seed_db.py)
# ---------------------------------------------------------------------------

_PROGRAM_ALIAS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:iit-ing-glid|glid|g[ée]nie\s+logiciel)\b|جيني\s+لوجيسيال|هندسة\s+البرمجيات",
            re.IGNORECASE,
        ),
        "IIT-ING-GLID",
    ),
    (
        re.compile(
            r"\b(?:iit-ing-arsi|arsi|cybers[ée]curit[ée]|r[ée]seaux)\b|"
            r"أمن\s+سيبراني|سيبراني|شبكات",
            re.IGNORECASE,
        ),
        "IIT-ING-ARSI",
    ),
    (
        re.compile(
            r"\b(?:iit-ing-dsia|dsia|sdia|data\s+science|science\s+des\s+donn[ée]es|"
            r"intelligence\s+artificielle)\b|ذكاء\s+اصطناعي|علوم\s+البيانات",
            re.IGNORECASE,
        ),
        "IIT-ING-DSIA",
    ),
    (
        re.compile(
            r"\b(?:iit-ing-meca|g[ée]nie\s+m[ée]canique|m[ée]canique|meca)\b|"
            r"هندسة\s+ميكانيكية|ميكانيك",
            re.IGNORECASE,
        ),
        "IIT-ING-MECA",
    ),
    (
        re.compile(
            r"\b(?:iit-ing-indus|g[ée]nie\s+industriel|industriel|indus)\b|"
            r"هندسة\s+صناعية|صناعية",
            re.IGNORECASE,
        ),
        "IIT-ING-INDUS",
    ),
    (
        re.compile(
            r"\b(?:iit-ing-ener|g[ée]nie\s+[ée]nerg[ée]tique|[ée]nerg[ée]tique)\b|"
            r"هندسة\s+طاقية|طاقية",
            re.IGNORECASE,
        ),
        "IIT-ING-ENER",
    ),
    (
        re.compile(
            r"\b(?:iit-ing-civil|g[ée]nie\s+civil|civil)\b|هندسة\s+مدنية|مدنية|سيفيل",
            re.IGNORECASE,
        ),
        "IIT-ING-CIVIL",
    ),
    (
        re.compile(
            r"\b(?:iit-prepa|cycle\s+pr[ée]paratoire|classes?\s+pr[ée]paratoires?|"
            r"pr[ée]pa|pr[ée]paratoire)\b|بريبا|تحضيري|المرحلة\s+التحضيرية",
            re.IGNORECASE,
        ),
        "IIT-PREPA",
    ),
    (
        re.compile(
            r"\b(?:iit-lic-info|licence\s+(?:en\s+)?(?:sciences\s+de\s+l['’])?info\w*)\b|"
            r"(?:ليسونس|إجازة|اجازة)\s+(?:في\s+)?(?:الإعلامية|اعلامية|إعلامية|انفو)",
            re.IGNORECASE,
        ),
        "IIT-LIC-INFO",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-business|lba|business\s+administration|"
            r"administration\s+des\s+affaires|"
            r"licence\s+(?:in\s+)?business(?!\s+(?:intelligence|economics))|"
            r"bachelor\s+(?:in\s+)?business(?!\s+(?:intelligence|economics)))\b|"
            r"إدارة\s+الأعمال",
            re.IGNORECASE,
        ),
        "ISB-LIC-BUSINESS",
    ),
    (
        re.compile(r"\b(?:isb-lic-bi|business\s+intelligence)\b", re.IGNORECASE),
        "ISB-LIC-BI",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-mgmt|licence\s+(?:nationale\s+)?(?:en\s+)?management)\b",
            re.IGNORECASE,
        ),
        "ISB-LIC-MGMT",
    ),
    (
        re.compile(
            r"\b(?:isb-master-mpc|mpc|"
            r"mast[èe]re\s+(?:professionnel\s+)?(?:en\s+)?comptabilit[ée])\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MPC",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-compta|licence\s+(?:nationale\s+)?(?:en\s+)?comptabilit[ée]|"
            r"(?<!en\s)comptabilit[ée])\b|محاسبة",
            re.IGNORECASE,
        ),
        "ISB-LIC-COMPTA",
    ),
    (
        re.compile(
            r"\b(?:isb-master-minf|minf|finance\s+d['’]entreprise|"
            r"ing[ée]nierie\s+financi[èe]re)\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MINF",
    ),
    (
        re.compile(
            r"\b(?:isb-master-msf|msf|msc\s+(?:in\s+)?finance|"
            r"master\s+(?:of\s+science\s+)?(?:in\s+)?finance)\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MSF",
    ),
    (
        re.compile(
            r"\b(?:isb-master-fin-isl|finance\s+islamique)\b|المالية\s+الإسلامية",
            re.IGNORECASE,
        ),
        "ISB-MASTER-FIN-ISL",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-finance|licence\s+(?:nationale\s+)?(?:en\s+)?finance|"
            r"(?<!in\s)(?<!en\s)finance(?!\s+(?:islamique|d['’]entreprise)))\b|"
            r"مالية(?!\s+إسلامية)",
            re.IGNORECASE,
        ),
        "ISB-LIC-FINANCE",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-transport|transport\s+et\s+logistique)\b",
            re.IGNORECASE,
        ),
        "ISB-LIC-TRANSPORT",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-logistique|logistique\s+et\s+production)\b",
            re.IGNORECASE,
        ),
        "ISB-LIC-LOGISTIQUE",
    ),
    (
        re.compile(
            r"\b(?:isb-master-mmd-en|mmd[-\s]?en|msc\s+(?:in\s+)?digital\s+marketing|"
            r"master\s+(?:of\s+science\s+)?(?:in\s+)?digital\s+marketing|"
            r"marketing\s+digital\s+en\s+anglais)\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MMD-EN",
    ),
    (
        re.compile(
            r"\b(?:isb-master-mmd-fr|mmd(?![-\s]en)|"
            r"(?:mast[èe]re\s+(?:en\s+)?)?marketing\s+digital(?!\s+en\s+anglais))\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MMD-FR",
    ),
    (
        re.compile(
            r"\b(?:isb-master-mkt-sante|"
            r"marketing\s+des\s+produits\s+(?:et\s+services\s+)?de\s+sant[ée])\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MKT-SANTE",
    ),
    (
        re.compile(
            r"\b(?:isb-master-mkt-dist|"
            r"marketing\s*:?\s*distribution\s+et\s+relation\s+client)\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MKT-DIST",
    ),
    (
        re.compile(
            r"\b(?:isb-master-agro|agroalimentaires?|marketing\s+agroalimentaire)\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-AGRO",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-marketing|licence\s+(?:nationale\s+)?(?:en\s+)?marketing|"
            r"(?<!in\s)marketing(?!\s+(?:digital|des\s+produits|agroalimentaire|"
            r":?\s*distribution)))\b|تسويق",
            re.IGNORECASE,
        ),
        "ISB-LIC-MARKETING",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-rh|ressources\s+humaines|grh)\b|الموارد\s+البشرية",
            re.IGNORECASE,
        ),
        "ISB-LIC-RH",
    ),
    (
        re.compile(r"\b(?:isb-lic-eco|business\s+economics)\b", re.IGNORECASE),
        "ISB-LIC-ECO",
    ),
    (
        re.compile(
            r"\b(?:isb-master-mbl|mbl|business\s+law|"
            r"mast[èe]re\s+(?:professionnel\s+)?(?:co-construit\s+)?(?:en\s+)?"
            r"droit\s+des\s+affaires)\b",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MBL",
    ),
    (
        re.compile(
            r"\b(?:isb-lic-droit-aff|licence\s+(?:nationale\s+)?(?:en\s+)?droit\s+des\s+affaires|"
            r"(?<!en\s)droit\s+des\s+affaires)\b",
            re.IGNORECASE,
        ),
        "ISB-LIC-DROIT-AFF",
    ),
    (
        re.compile(r"\b(?:isb-lic-droit-priv|droit\s+priv[ée])\b", re.IGNORECASE),
        "ISB-LIC-DROIT-PRIV",
    ),
    (
        re.compile(r"\b(?:isb-master-audit|audit\s+interne)\b", re.IGNORECASE),
        "ISB-MASTER-AUDIT",
    ),
    (
        re.compile(
            r"\b(?:isb-master-mgmt|mba|master\s+management|management\s+strat[ée]gique)\b|"
            r"(?:ماستر|ماجستير)\s+(?:الإدارة|التسيير|إدارة)",
            re.IGNORECASE,
        ),
        "ISB-MASTER-MGMT",
    ),
    (
        re.compile(
            r"\b(?:isa-lic-design|architecture\s+d['’]int[ée]rieur|design\s+d['’]espace)\b|"
            r"تصميم\s+داخلي",
            re.IGNORECASE,
        ),
        "ISA-LIC-DESIGN",
    ),
    (
        re.compile(r"\b(?:isa-archi-2|deuxi[èe]me\s+cycle\s+architecture)\b", re.IGNORECASE),
        "ISA-ARCHI-2",
    ),
    (
        re.compile(
            r"\b(?:isa-archi-1|architecture)\b|(?:ال)?هندسة\s+(?:ال)?معمارية|(?:ال)?عمارة|أركيتكتور|أرشيتكتور",
            re.IGNORECASE,
        ),
        "ISA-ARCHI-1",
    ),
)

_STANDALONE_LICENCE_RE = re.compile(
    r"\blicence\b|ليسونس|إجازة|اجازة",
    re.IGNORECASE,
)
_PLURAL_LICENCES_RE = re.compile(
    r"\blicences\b",
    re.IGNORECASE,
)
_STUDENT_LICENCE_DECLARATION_RE = re.compile(
    r"\b(?:j['’]ai\s+une\s+licence|avec\s+une\s+licence|titulaire\s+d['’]une\s+licence|"
    r"apr[èe]s\s+une\s+licence|dipl[ôo]m[ée]e?\s+d['’]une\s+licence|3andi\s+licence)\b|"
    r"عندي\s+(?:ليسونس|إجازة|اجازة)",
    re.IGNORECASE,
)

_AVERAGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:moyenne|note|score|avg|mo3adel|معدل)\s*(?:de|d['’]|:|est\s+de|=|est)?\s*"
        r"(\d{1,2}(?:[.,]\d{1,2})?)(?:\s*/\s*20)?",
        re.IGNORECASE,
    ),
    re.compile(r"\b(\d{1,2}(?:[.,]\d{1,2})?)\s*/\s*20\b"),
)

_COMPARISON_CUES_RE = re.compile(
    r"\b(?:compar\w*|diff[ée]rence|versus|vs\.?|plut[ôo]t\s+que|ou\s+bien|"
    r"walla|wala|far9|khir\s+men|5ir\s+men)\b|الفرق|فرق|مقارنة|ولا|خير\s+من",
    re.IGNORECASE,
)
_CATALOG_LIST_CUES_RE = re.compile(
    r"\b(?:liste\s+des?\s+(?:fili[èe]res?|formations?|programmes?|sp[ée]cialit[ée]s?|licences?|mast[èe]res?|masters?)|"
    r"catalogue|"
    r"toutes\s+les\s+(?:fili[èe]res?|formations?|sp[ée]cialit[ée]s?|programmes?|licences?|mast[èe]res?|masters?)|"
    r"quelles?\s+(?:sont\s+)?les\s+(?:fili[èe]res?|formations?|sp[ée]cialit[ée]s?|programmes?|licences?|mast[èe]res?|masters?)|"
    r"(?:fili[èe]res?|formations?|programmes?|sp[ée]cialit[ée]s?|licences|mast[èe]res|masters)\s+"
    r"(?:d['’]ing[ée]nieur\w*\s+)?"
    r"(?:disponibles?|propos[ée]e?s?|de\s+l['’]|d['’]|[àa]\s+l['’])|"
    r"(?:what\s+are\s+(?:the\s+)?|which\s+|list\s+(?:of\s+)?(?:all\s+)?)"
    r"(?:(?:engineering|computer|business|architecture)\s+)?"
    r"(?:programs?|tracks?|degrees?|majors?|fili[èe]res?|courses?)|"
    r"(?:programs?|tracks?|degrees?|majors?|courses?)\s+"
    r"(?:available|offered|that\s+offers?|(?:at|of)\s+(?:iit|isb|isa))|"
    r"(?:chnowa|chnouma|chnoua|chnouwa)\s+(?:les\s+)?"
    r"(?:fili[èe]res?|formations?|sp[ée]cialit[ée]s?|programmes?|licences?|mast[èe]res?|masters?))\b|"
    r"(?:تقدم|تقرّي|تقري|فيها|عندها)\s+(?:كـ\s*)?(?:des\s+)?"
    r"(?:formations?|fili[èe]res?|programmes?|تخصصات|شعب|اختصاصات)|"
    r"(?:قائمة|ما\s+هي|شنوة|شنية|شنيما|شنوما)\s+"
    r"(?:الشعب|التخصصات|التكوينات|البرامج|الاختصاصات|الفروع|"
    r"الفيليارات|فيليارات|الفورماسيونات|فورماسيونات|السباسياليتيات|سباسياليتيات)|"
    r"(?:تخصصات|شعب|برامج|اختصاصات|فيليارات|الفيليارات)\s+(?:متاع\s+)?(?:الـ\s*)?"
    r"(?:iit|isb|isa|المعهد|المدرسة)",
    re.IGNORECASE,
)
_OFF_CATALOG_CONCEPT_RE = re.compile(
    r"\b(?:parking|stationnement|souterrain\w*|mars|martien\w*|vaisseau\w*|spatial\w*|"
    r"caf[ée]t[ée]ria|restaurant|cantine|foyer|dortoir|logement|h[ée]bergement|"
    r"transport|navette|piscine|gymnase|h[ôo]tel|avion|billet|visa|passeport)\b|"
    r"باركينغ|موقف\s+سيارات|المريخ|فضاء|مبيت|سكن\s+جامعي|مطعم|حافلة",
    re.IGNORECASE,
)
_FEE_OR_PREREQ_CUES_RE = re.compile(
    r"\b(?:frais|tarif\w*|prix|co[ûu]t|scolarit[ée]|pr[ée]requis|"
    r"tuition|fees?|price|pricing|cost|prerequisites?|requirements?|"
    r"conditions?\s+d['’](?:acc[èe]s|admission)|seuil\w*|campagne\w*|"
    r"9adech|b9adech|be9adech|gaddech|2addech)\b|"
    r"قداش|بقداش|معاليم|مصاريف|تكلفة|رسوم|شروط",
    re.IGNORECASE,
)
_SLOT_CUES_RE = re.compile(
    r"\b(?:cr[ée]neau\w*|slot\w*|rendez-vous|rdv|entretien|disponibilit[ée]s?)\b|"
    r"موعد|مواعيد|رونديفو|مقابلة",
    re.IGNORECASE,
)
_QCM_CUES_RE = re.compile(r"\b(?:qcm|quiz|questionnaire|test\s+d['’]orientation)\b|اختبار", re.I)
_SUBMIT_CUES_RE = re.compile(
    r"\b(?:soumettre|valider\s+(?:ma\s+)?pr[ée]inscription|confirmer\s+(?:ma\s+)?pr[ée]inscription|"
    r"envoyer\s+(?:mon\s+)?dossier)\b|تأكيد\s+التسجيل|إرسال\s+الملف",
    re.IGNORECASE,
)
_REGULATORY_POLICY_CUES_RE = re.compile(
    r"\b(?:r[èe]glement|discipline|absence\w*|sanction\w*|[ée]quivalence\w*|bourse\w*|"
    r"r[èe]gle\w*\s+d['’](?:admission|examen|passage|validation)|proc[ée]dure\w*|"
    r"regulation\w*|internal\s+rules?|policy|policies|scholarship\w*|exam\s+rules?|"
    r"inpdp|loi\s+2004|vie\s+[ée]tudiante|club\w*|stage\w*|accr[ée]ditation|habilit\w*|"
    r"qanoun|9anoun|reglement|min7a|bourses?)\b|"
    r"نظام\s+داخلي|قانون|معادلة|منحة|منح|غيابات|تأديب|حياة\s+طلابية|شروط\s+عامة",
    re.IGNORECASE,
)


def is_regulatory_policy_query(message: str) -> bool:
    """Return True when the query concerns institutional rules, policy, equivalence, or FAQ."""
    return bool(_REGULATORY_POLICY_CUES_RE.search(message or ""))

# Interest domain keywords for pure-code academic compatibility scoring (no demographic features)
_INTEREST_KEYWORDS: dict[str, tuple[str, ...]] = {
    "software": (
        "logiciel",
        "software",
        "développement",
        "developpement",
        "web",
        "mobile",
        "glid",
        "code",
        "programmation",
        "برمجة",
        "إعلامية",
        "informatique",
    ),
    "data_ai": (
        "data",
        "ia",
        "ai",
        "intelligence artificielle",
        "machine learning",
        "sdia",
        "dsia",
        "données",
        "donnees",
        "ذكاء",
        "بيانات",
    ),
    "networks_security": (
        "réseau",
        "reseau",
        "réseaux",
        "reseaux",
        "cybersécurité",
        "cybersecurite",
        "sécurité",
        "securite",
        "cloud",
        "arsi",
        "شبكات",
        "سيبراني",
    ),
    "mechanical_industrial": (
        "mécanique",
        "mecanique",
        "industriel",
        "production",
        "mécatronique",
        "mecatronique",
        "robotique",
        "ميكانيك",
        "صناعية",
    ),
    "civil_energy": (
        "civil",
        "bâtiment",
        "batiment",
        "construction",
        "énergie",
        "energie",
        "énergétique",
        "energetique",
        "environnement",
        "مدنية",
        "طاقة",
    ),
    "business_finance": (
        "business",
        "gestion",
        "management",
        "finance",
        "comptabilité",
        "comptabilite",
        "marketing",
        "commerce",
        "économie",
        "economie",
        "مالية",
        "تسيير",
        "تسويق",
        "بيزنس",
    ),
    "architecture_design": (
        "architecture",
        "architecte",
        "design",
        "intérieur",
        "interieur",
        "urbanisme",
        "عمارة",
        "معمارية",
    ),
}


def _normalize_school_code(value: str | None) -> SchoolCodeLower | None:
    if not value:
        return None
    cleaned = value.strip().lower()
    if cleaned in {"iit", "isb", "isa"}:
        return cleaned  # type: ignore[return-value]
    return None


def _is_async_db_session(db: Any) -> bool:
    """Return True only when db looks like a real SQLAlchemy AsyncSession (or async double)."""
    return isinstance(db, AsyncSession) or callable(getattr(db, "execute", None))


def _extract_program_codes_from_text(
    text_val: str,
    *,
    school_code: SchoolCodeLower | None = None,
) -> list[str]:
    found: list[str] = []
    for pattern, code in _PROGRAM_ALIAS_PATTERNS:
        if pattern.search(text_val) and code not in found:
            found.append(code)

    # Support contextual standalone singular "Licence" / "ليسونس" / "إجازة" (e.g. Prépa vs Licence)
    # Never inject a single hardcoded -LIC- code for plural "licences", catalog-listing queries,
    # or student diploma declarations ("J'ai une licence, quelles sont les formations...").
    if (
        _STANDALONE_LICENCE_RE.search(text_val)
        and not _PLURAL_LICENCES_RE.search(text_val)
        and not _STUDENT_LICENCE_DECLARATION_RE.search(text_val)
        and not _CATALOG_LIST_CUES_RE.search(text_val)
        and not any("-LIC-" in c for c in found)
    ):
        if "IIT-PREPA" in found or school_code == "iit" or _COMPARISON_CUES_RE.search(text_val):
            default_lic = "ISB-LIC-BUSINESS" if (
                school_code == "isb" and "IIT-PREPA" not in found
            ) else "IIT-LIC-INFO"
            if default_lic not in found:
                found.append(default_lic)
        elif school_code == "isb":
            found.append("ISB-LIC-BUSINESS")

    return found


def _extract_requested_degree_level(message: str) -> DegreeLevel | None:
    """Infer an optional catalog degree_level filter when a single level is requested."""
    matched: list[DegreeLevel] = []
    if re.search(
        r"\b(?:formations?|fili[èe]res?|programmes?|cycles?)\s+d['’]ing[ée]nieur\w*\b|"
        r"\b(?:engineering\s+(?:programs?|courses?|tracks?|degrees?)|in\s+engineering)\b",
        message,
        re.IGNORECASE,
    ):
        matched.append("cycle_ingenieur")
    if (
        _PLURAL_LICENCES_RE.search(message)
        and not _STUDENT_LICENCE_DECLARATION_RE.search(message)
    ):
        matched.append("licence")
    if re.search(r"\b(?:mast[èe]res?|masters?)\b", message, re.IGNORECASE):
        matched.append("master")
    return matched[0] if len(matched) == 1 else None


def _build_catalog_source_attribution(
    schools: Iterable[str | None] | None = None,
) -> str:
    """Format canonical SA-73 official source attribution (`Catalogue PostgreSQL NAU — ...`)."""
    order = ("IIT", "ISB", "ISA")
    normalized: set[str] = set()
    if schools is not None:
        for raw in schools:
            if not raw:
                continue
            upper = str(raw).strip().upper()
            if upper in order:
                normalized.add(upper)
    if not normalized:
        return "Catalogue PostgreSQL NAU — IIT/ISB/ISA"
    ordered = [code for code in order if code in normalized]
    return f"Catalogue PostgreSQL NAU — {'/'.join(ordered)}"


def is_empty_tool_result_data(data: Any) -> bool:
    """Return True when a tool result payload explicitly indicates empty/not-found/offline data."""
    if not isinstance(data, dict):
        return False
    if data.get("found") is False:
        return True
    if data.get("database_available") is False:
        return True
    if "total" in data and data.get("total") == 0:
        return True
    if "count" in data and data.get("count") == 0:
        return True
    return False


_KNOWN_CATALOG_ACRONYMS: frozenset[str] = frozenset(
    {
        "IIT",
        "ISB",
        "ISA",
        "NAU",
        "BAC",
        "LMD",
        "GLID",
        "SDIA",
        "DSIA",
        "ARSI",
        "INFO",
        "BIG",
        "BI",
        "IA",
        "AI",
        "IT",
        "DT",
        "TND",
        "EUR",
        "USD",
        "FR",
        "EN",
        "AR",
        "TN",
    }
)
_GENERIC_CATALOG_QUERY_TOKENS: frozenset[str] = frozenset(
    {
        "quel",
        "quels",
        "quelle",
        "quelles",
        "sont",
        "pour",
        "avec",
        "sans",
        "dans",
        "chez",
        "nous",
        "vous",
        "leur",
        "leurs",
        "cette",
        "tous",
        "toutes",
        "tout",
        "plus",
        "moins",
        "etre",
        "avoir",
        "faire",
        "peut",
        "peux",
        "veut",
        "veux",
        "voudrais",
        "savoir",
        "connaitre",
        "propose",
        "proposee",
        "proposees",
        "proposes",
        "disponible",
        "disponibles",
        "existe",
        "formation",
        "formations",
        "filiere",
        "filieres",
        "programme",
        "programmes",
        "specialite",
        "specialites",
        "parcours",
        "cycle",
        "cycles",
        "ingenieur",
        "ingenierie",
        "licence",
        "licences",
        "prepa",
        "preparatoire",
        "master",
        "masters",
        "mastere",
        "masteres",
        "architecture",
        "ecole",
        "ecoles",
        "campus",
        "catalogue",
        "liste",
        "detail",
        "details",
        "info",
        "infos",
        "information",
        "informations",
        "tarif",
        "tarifs",
        "frais",
        "cout",
        "coute",
        "prix",
        "scolarite",
        "inscription",
        "admission",
        "condition",
        "conditions",
        "prerequis",
        "moyenne",
        "seuil",
        "note",
        "notes",
        "acces",
        "passerelle",
        "compare",
        "comparer",
        "comparaison",
        "difference",
        "versus",
        "chnowa",
        "chnouma",
        "chnoua",
        "chnouwa",
        "far9",
        "khir",
        "mte3",
        "kifech",
        "9adech",
        "qadech",
        "flous",
        "glid",
        "sdia",
        "dsia",
        "arsi",
        "civil",
        "genie",
        "industriel",
        "mecanique",
        "procedes",
        "telecom",
        "informatique",
        "business",
        "finance",
        "marketing",
        "management",
        "diplome",
        "diplomes",
        "etude",
        "etudes",
        "etudiant",
        "etudiants",
        "duree",
        "annee",
        "annees",
        "campagne",
        "campagnes",
        "session",
        "sessions",
        "modalite",
        "modalites",
        "combien",
        "comment",
        "quand",
        "estce",
        # Polite greetings & conversational request verbs (FR / Arabizi / EN)
        "bonjour",
        "bonsoir",
        "salut",
        "merci",
        "hello",
        "please",
        "about",
        "salam",
        "aslema",
        "marhba",
        "bellehi",
        "brabi",
        "parle",
        "parler",
        "donne",
        "donner",
        "donnez",
        "explique",
        "expliquer",
        "expliquez",
        "presente",
        "presenter",
        "presentez",
        "cherche",
        "chercher",
        "souhaite",
        "souhaiterais",
        "aimerais",
        "pouvez",
        "pourriez",
        "voudrait",
        "voulais",
        "detaille",
        "detailler",
        "renseignement",
        "renseignements",
        "question",
        "questions",
        "besoin",
        "interesse",
        "interesses",
        "propos",
        "concernant",
        "sujet",
        "offre",
        "offres",
        "disponibilite",
        "disponibilites",
        "possible",
        "possibles",
        "existantes",
        "existants",
        "trouver",
        "choisir",
        "hesite",
        "recommande",
        "recommandes",
        "recommandation",
        "conseille",
        "conseil",
        "orientation",
        "orienter",
    }
)


def _strip_latin_accents(value: str) -> str:
    return (
        value.replace("é", "e")
        .replace("è", "e")
        .replace("ê", "e")
        .replace("ë", "e")
        .replace("à", "a")
        .replace("â", "a")
        .replace("î", "i")
        .replace("ï", "i")
        .replace("ô", "o")
        .replace("ù", "u")
        .replace("û", "u")
        .replace("ç", "c")
    )


def catalog_chunks_ground_query(query: str, chunks: list[dict[str, Any]]) -> bool:
    """Verify PostgreSQL catalog chunks genuinely ground the query without off-catalog hijacks."""
    catalog_snippets = [
        str(c.get("snippet") or c.get("content") or "")
        for c in chunks
        if str(c.get("chunk_id") or c.get("id") or "").startswith("catalog-")
        and str(c.get("snippet") or c.get("content") or "").strip()
    ]
    if not catalog_snippets:
        return False

    combined_catalog_text = _strip_latin_accents(" ".join(catalog_snippets).lower())
    raw_query = query or ""

    # 1. Fast reject on known off-catalog concepts absent from snippets
    for match in _OFF_CATALOG_CONCEPT_RE.finditer(raw_query):
        concept = _strip_latin_accents(match.group(0).strip().lower())
        if concept and concept not in combined_catalog_text:
            return False

    # 2. Reject unknown uppercase external acronyms (e.g. MIT, MBA, USA) absent from snippets
    for acr in re.findall(r"\b[A-Z]{2,6}\b", raw_query):
        if acr not in _KNOWN_CATALOG_ACRONYMS and acr.lower() not in combined_catalog_text:
            return False

    # 3. For substantive non-generic Latin/French query tokens (e.g. "double", "erasmus",
    # "harvard", "bourse"), require overlap with the catalog snippets so unindexed claims
    # paired with a valid program code cannot promote a RAG NO_MATCH into GROUNDED.
    norm_query = _strip_latin_accents(raw_query.lower())
    ignored_tokens = _GENERIC_CATALOG_QUERY_TOKENS | rag_retrieval_service._CONVERSATIONAL_STOPWORDS
    extra_concepts = [
        tok
        for tok in re.findall(r"\b[a-z]{5,}\b", norm_query)
        if tok not in ignored_tokens
    ]
    if extra_concepts and not any(tok in combined_catalog_text for tok in extra_concepts):
        return False

    return True


def _extract_mentioned_schools(text_val: str) -> list[SchoolCodeLower]:
    """Return all distinct NAU schools explicitly mentioned in text_val."""
    lower = text_val.lower()
    mentioned: list[SchoolCodeLower] = []
    if re.search(r"\biit\b", lower) or "المعهد الدولي للتكنولوجيا" in text_val:
        mentioned.append("iit")
    if re.search(r"\bisb\b", lower) or "مدرسة الأعمال" in text_val:
        mentioned.append("isb")
    if re.search(r"\bisa\b", lower) or "الهندسة المعمارية" in text_val:
        mentioned.append("isa")
    return mentioned


def _extract_school_from_text(
    text_val: str,
    fallback_scope: str | None = None,
) -> SchoolCodeLower | None:
    mentioned = _extract_mentioned_schools(text_val)
    if len(mentioned) == 1:
        return mentioned[0]
    if len(mentioned) >= 2:
        return None
    return _normalize_school_code(fallback_scope)


def _extract_average_from_text(text_val: str) -> float | None:
    for pattern in _AVERAGE_PATTERNS:
        match = pattern.search(text_val)
        if match:
            raw = match.group(1).replace(",", ".")
            try:
                val = float(raw)
                if 0.0 <= val <= 20.0:
                    return round(val, 2)
            except ValueError:
                continue
    return None


def _extract_entry_track_from_text(
    text_val: str,
    declared_facts: dict[str, Any] | None = None,
    target_program_codes: list[str] | None = None,
) -> EntryTrack | None:
    facts = declared_facts or {}
    edu_fact = str(facts.get("current_education_level") or "").lower()
    lower = text_val.lower()
    combined = f"{lower} {edu_fact}"

    # Check explicit higher-diploma tracks first (passerelle / licence L3)
    if any(k in combined for k in ("passerelle", "bac+3", "باك+3", "باسرال")):
        return "passerelle"
    if any(k in combined for k in ("licence", "l3", "ليسونس", "إجازة", "اجازة")) and not (
        re.search(r"\b(?:pour|intégrer|entrer\s+en)\s+(?:la\s+)?licence\b", lower)
    ):
        return "licence"

    has_bac = any(k in combined for k in ("bac", "bachelier", "بكالوريا", "باك"))
    has_prepa = any(k in combined for k in ("prépa", "prepa", "prepa_2", "بريبا", "تحضيرية"))

    # If the user explicitly declares a Bac OR targets IIT-PREPA, entry track is "bac"
    # (students enter Prépa from Bac, not from Prépa).
    targets_only_prepa = bool(target_program_codes) and target_program_codes == ["IIT-PREPA"]
    if has_bac and (
        not has_prepa
        or (target_program_codes and "IIT-PREPA" in target_program_codes)
        or bool(
            re.search(
                r"(?:à\s+la|en|pour\s+la?|intégrer\s+la?)\s+pr[ée]pa|في\s+ال?بريبا",
                lower,
            )
        )
    ):
        return "bac"
    if has_prepa and not targets_only_prepa:
        return "prepa"
    if has_bac:
        return "bac"
    return None


def _keyword_matches_text(keyword: str, text_lower: str) -> bool:
    """Match Latin keywords on whole-word boundaries (prevents 'ia'/'ai' substring collisions)."""
    if any("\u0600" <= ch <= "\u06ff" for ch in keyword):
        return keyword in text_lower
    return bool(re.search(rf"(?<![a-z0-9à-ÿ]){re.escape(keyword)}(?![a-z0-9à-ÿ])", text_lower))


def _extract_interests_from_text(
    text_val: str,
    declared_facts: dict[str, Any] | None = None,
) -> list[str]:
    facts = declared_facts or {}
    parts = [text_val]
    for key in ("current_specialty", "bac_section", "interests", "preferred_domains"):
        val = facts.get(key)
        if isinstance(val, str):
            parts.append(val)
        elif isinstance(val, list):
            parts.extend(str(item) for item in val)
    blob = " ".join(parts).lower()
    matched: list[str] = []
    for domain, keywords in _INTEREST_KEYWORDS.items():
        if any(_keyword_matches_text(kw, blob) for kw in keywords):
            matched.append(domain)
    return matched


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return round(float(val), 2)
    except (TypeError, ValueError):
        return None


_STAFF_ROLES: frozenset[str] = frozenset({"responsable", "rh", "direction", "admin"})


def _assert_candidate_self_or_staff(
    requested_candidate_id: str | None,
    context: ToolExecutionContext,
) -> None:
    """Defense-in-depth anti-IDOR guard inside candidate-scoped tool handlers."""
    if not requested_candidate_id or context.actor_role in _STAFF_ROLES:
        return
    if context.candidate_id is None or str(requested_candidate_id) != str(context.candidate_id):
        raise PermissionError(
            "Anti-IDOR violation: candidates may only access their own candidate dossier."
        )


# ---------------------------------------------------------------------------
# Typed Pydantic v2 Tool Input / Output Schemas (All 12 Canonical VISION Tools)
# ---------------------------------------------------------------------------


class _StrictToolBase(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


# 1. rag_hybrid_search_tool (1.2_Librarian)
class RagHybridSearchInput(_StrictToolBase):
    query: str = Field(..., min_length=1, max_length=2000)
    campus_scope: CampusScope = "all"
    category: str | None = Field(default=None, max_length=64)
    categories: list[str] | None = Field(default=None)
    regulatory_only: bool = Field(default=False)
    top_k: int = Field(default=5, ge=1, le=20)
    min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    include_nau_common: bool = True


class RagSearchHitSummary(_StrictToolBase):
    chunk_id: str
    document_id: str
    source_document: str
    document_code: str
    school_code: str
    section_ref: str | None = None
    page_number: int | None = None
    snippet: str
    score: float = Field(ge=0.0, le=1.0)


class RagHybridSearchOutput(_StrictToolBase):
    query: str
    normalized_query: str
    campus_scope: str
    crag_status: CragStatus
    has_grounding: bool
    total_candidates: int = Field(default=0, ge=0)
    hits: list[RagSearchHitSummary] = Field(default_factory=list)


# 2. list_school_programs_tool (1.2_Librarian, 1.5_Advisor)
class ListSchoolProgramsInput(_StrictToolBase):
    school_code: SchoolCodeLower | None = None
    degree_level: DegreeLevel | None = None
    search: str | None = Field(default=None, max_length=120)
    limit: int = Field(default=10, ge=1, le=50)


class ProgramSummaryToolItem(_StrictToolBase):
    code: str
    school_code: SchoolCodeLower
    title: str
    degree_level: DegreeLevel
    degree_title: str
    duration_years: int
    study_modes: list[str] = Field(default_factory=list)
    source_document: str


class CampaignToolItem(_StrictToolBase):
    phase_name: str
    academic_year: str
    school_code: SchoolCodeLower
    opens_at: str | None = None
    closes_at: str | None = None
    is_open: bool = True
    source_document: str = ""


class ListSchoolProgramsOutput(_StrictToolBase):
    total: int = Field(default=0, ge=0)
    school_filter: SchoolCodeLower | None = None
    programs: list[ProgramSummaryToolItem] = Field(default_factory=list)
    database_available: bool = True
    source_attribution: str = "Catalogue PostgreSQL NAU — IIT/ISB/ISA"


# 3. get_program_details_tool (1.2_Librarian, 1.5_Advisor)
class GetProgramDetailsInput(_StrictToolBase):
    program_identifier: str = Field(..., min_length=2, max_length=100)


class PrerequisiteToolItem(_StrictToolBase):
    entry_track: EntryTrack
    required_diploma: str
    min_average: float | None = Field(default=None, ge=0.0, le=20.0)
    notes: str = ""
    source_document: str


class FeeToolItem(_StrictToolBase):
    academic_year: str
    tuition_amount: float = Field(ge=0.0)
    currency: str
    payment_schedule: str = ""
    is_current_valid: bool = True
    source_document: str


class GetProgramDetailsOutput(_StrictToolBase):
    found: bool
    program: ProgramSummaryToolItem | None = None
    description: str = ""
    study_modes: list[str] = Field(default_factory=list)
    prerequisites: list[PrerequisiteToolItem] = Field(default_factory=list)
    fees: list[FeeToolItem] = Field(default_factory=list)
    active_campaigns: list[CampaignToolItem] = Field(default_factory=list)
    active_campaign_count: int = Field(default=0, ge=0)
    message: str | None = None
    source_attribution: str = "Catalogue PostgreSQL NAU — IIT/ISB/ISA"


# 4. compare_programs_tool (1.2_Librarian, 1.5_Advisor)
class CompareProgramsInput(_StrictToolBase):
    program_codes: list[str] = Field(..., min_length=2, max_length=4)


class ComparedProgramItem(_StrictToolBase):
    program: ProgramSummaryToolItem
    prerequisites: list[PrerequisiteToolItem] = Field(default_factory=list)
    fees: list[FeeToolItem] = Field(default_factory=list)


class CompareProgramsOutput(_StrictToolBase):
    count: int = Field(default=0, ge=0)
    programs: list[ComparedProgramItem] = Field(default_factory=list)
    missing_codes: list[str] = Field(default_factory=list)
    source_attribution: str = "Catalogue PostgreSQL NAU — IIT/ISB/ISA"


# 5. get_program_prerequisites_and_fees_tool (1.2_Librarian, 1.3_Gatekeeper, 1.5_Advisor)
class GetProgramPrereqsFeesInput(_StrictToolBase):
    program_identifier: str = Field(..., min_length=2, max_length=100)
    entry_track: EntryTrack | None = None
    academic_year: str | None = Field(default=None, max_length=16)


class GetProgramPrereqsFeesOutput(_StrictToolBase):
    found: bool
    program_code: str | None = None
    program_title: str | None = None
    school_code: SchoolCodeLower | None = None
    prerequisites: list[PrerequisiteToolItem] = Field(default_factory=list)
    fees: list[FeeToolItem] = Field(default_factory=list)
    active_campaigns: list[CampaignToolItem] = Field(default_factory=list)
    note: str | None = None
    source_attribution: str = "Catalogue PostgreSQL NAU — IIT/ISB/ISA"


# 6. evaluate_eligibility_tool (1.3_Gatekeeper)
class EvaluateEligibilityInput(_StrictToolBase):
    entry_track: EntryTrack | None = None
    declared_average: float | None = Field(default=None, ge=0.0, le=20.0)
    bac_section: str | None = Field(default=None, max_length=80)
    current_specialty: str | None = Field(default=None, max_length=120)
    school_code: SchoolCodeLower | None = None
    target_program_code: str | None = Field(default=None, max_length=64)


class ProgramEligibilityAssessment(_StrictToolBase):
    program_code: str
    program_title: str
    school_code: SchoolCodeLower
    entry_track: EntryTrack
    verdict: Literal[
        "ELIGIBLE",
        "BORDERLINE_CONFIRM_RESPONSABLE",
        "INELIGIBLE",
        "MISSING_PROFILE_INFO",
    ]
    min_average_required: float | None = None
    candidate_average: float | None = None
    reason: str
    source_document: str


class EvaluateEligibilityOutput(_StrictToolBase):
    overall_verdict: Literal[
        "ELIGIBLE",
        "BORDERLINE_CONFIRM_RESPONSABLE",
        "INELIGIBLE",
        "MISSING_PROFILE_INFO",
    ]
    assessments: list[ProgramEligibilityAssessment] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    hitl_note: str = (
        "Pré-vérification réglementaire indicative uniquement : seule la commission humaine "
        "et le NAU Responsable statuent sur l'admission."
    )


# 7. get_transcript_extraction_status_tool (1.4_Reader — AUTH_READ)
class GetTranscriptStatusInput(_StrictToolBase):
    candidate_id: str | None = Field(default=None, max_length=64)


class TranscriptDocumentStatusItem(_StrictToolBase):
    document_id: str
    document_type: str
    verification_status: str
    min_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    needs_manual_review: bool = False
    uploaded_at: str | None = None


class GetTranscriptStatusOutput(_StrictToolBase):
    candidate_id: str | None = None
    has_uploaded_transcript: bool = False
    documents: list[TranscriptDocumentStatusItem] = Field(default_factory=list)
    declared_grades_count: int = Field(default=0, ge=0)
    needs_confirmation: bool = False
    action_prompt: ActionPrompt | None = None


# 8. compute_compatibility_score_tool (1.5_Advisor — code+LLM)
class ComputeCompatibilityInput(_StrictToolBase):
    school_code: SchoolCodeLower | None = None
    entry_track: EntryTrack | None = None
    declared_average: float | None = Field(default=None, ge=0.0, le=20.0)
    interests: list[str] = Field(default_factory=list, max_length=10)
    top_n: int = Field(default=3, ge=1, le=5)


class CompatibilityRecommendationItem(_StrictToolBase):
    program_code: str
    program_title: str
    school_code: SchoolCodeLower
    degree_level: DegreeLevel
    compatibility_score: float = Field(ge=0.0, le=100.0)
    academic_fit_score: float = Field(ge=0.0, le=100.0)
    interest_fit_score: float = Field(ge=0.0, le=100.0)
    rationale: str
    source_document: str


class ComputeCompatibilityOutput(_StrictToolBase):
    recommendations: list[CompatibilityRecommendationItem] = Field(default_factory=list)
    criteria_used: list[str] = Field(
        default_factory=lambda: [
            "adéquation_parcours_académique",
            "moyenne_déclarée",
            "centres_d_intérêt_déclarés",
        ]
    )
    bias_guard_note: str = (
        "Score déterministe calculé uniquement sur des critères académiques et les intérêts "
        "déclarés (aucune variable démographique)."
    )


# 9. prefill_preinscription_tool (1.6_Registrar — AUTH_READ)
class PrefillPreinscriptionInput(_StrictToolBase):
    candidate_id: str | None = Field(default=None, max_length=64)
    target_program_code: str | None = Field(default=None, max_length=64)
    school_code: SchoolCodeLower | None = None


class PrefillPreinscriptionOutput(_StrictToolBase):
    candidate_id: str | None = None
    candidate_status: str
    school_code: SchoolCodeLower | None = None
    target_program_code: str | None = None
    target_program_title: str | None = None
    current_education_level: str | None = None
    current_specialty: str | None = None
    declared_overall_avg: float | None = None
    has_uploaded_transcript: bool = False
    missing_requirements: list[str] = Field(default_factory=list)
    ready_for_confirmation: bool = False


# 10. submit_preinscription_tool (1.6_Registrar — AUTH_STATE_CHANGE)
class SubmitPreinscriptionInput(_StrictToolBase):
    candidate_id: str | None = Field(default=None, max_length=64)
    school_code: SchoolCodeLower
    program_code: str = Field(..., min_length=2, max_length=64)
    consent_granted: bool = False
    confirmed: bool = False


class SubmitPreinscriptionOutput(_StrictToolBase):
    submitted: bool
    requires_hitl_confirmation: bool = False
    candidate_status: str
    school_code: SchoolCodeLower
    program_code: str
    preinscription_id: str | None = None
    outbox_event_type: str | None = None
    message: str


# 11. start_qcm_session_tool (1.6_Registrar — AUTH_STATE_CHANGE)
class StartQcmSessionInput(_StrictToolBase):
    candidate_id: str | None = Field(default=None, max_length=64)
    school_code: SchoolCodeLower | None = None
    program_code: str | None = Field(default=None, max_length=64)
    question_count: int = Field(default=8, ge=5, le=10)


class StartQcmSessionOutput(_StrictToolBase):
    qcm_session_id: str
    status: Literal["READY", "PENDING_PROGRAM_SELECTION"]
    school_code: SchoolCodeLower | None = None
    program_code: str | None = None
    question_count: int = Field(ge=5, le=10)
    hitl_note: str = (
        "Ce QCM court (5–10 questions) alimente la fiche de synthèse d'entretien ; "
        "il ne prononce aucune décision d'admission."
    )


# 12. list_available_slots_tool (1.6_Registrar — AUTH_READ, read-only core.slot lookup)
class ListAvailableSlotsInput(_StrictToolBase):
    school_code: SchoolCodeLower | None = None
    limit: int = Field(default=5, ge=1, le=20)


class AvailableSlotToolItem(_StrictToolBase):
    slot_id: str
    school_code: SchoolCodeLower
    start_time: str
    end_time: str
    room_or_link: str | None = None
    status: str = "FREE"


class ListAvailableSlotsOutput(_StrictToolBase):
    school_filter: SchoolCodeLower | None = None
    total_available: int = Field(default=0, ge=0)
    slots: list[AvailableSlotToolItem] = Field(default_factory=list)
    note: str = (
        "Créneaux libres consultés en lecture seule ; la réservation définitive et les rappels "
        "sont pris en charge de manière asynchrone après soumission du dossier."
    )


# ---------------------------------------------------------------------------
# Selected Tool Call & Registered Tool Definitions
# ---------------------------------------------------------------------------


class SelectedToolCall(BaseModel):
    """Single selected tool call produced by OpenAI tool calling or deterministic routing."""

    tool_name: str = Field(..., min_length=2, max_length=100)
    arguments: dict[str, Any] = Field(default_factory=dict)
    selection_source: Literal["llm_tool_call", "deterministic_router", "explicit_request"] = (
        "deterministic_router"
    )
    call_id: str | None = None


@dataclass
class _ToolHandlerOutcome:
    output: BaseModel
    citations: list[ChatCitation]
    source_attribution: str | None = None
    action_prompt: ActionPrompt | None = None


ToolHandlerFn = Callable[[Any, ToolExecutionContext], Awaitable[_ToolHandlerOutcome]]


@dataclass
class RegisteredTool:
    """Bundled tool specification, Pydantic I/O contracts, and async execution handler."""

    spec: AgentToolSpec
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    handler: ToolHandlerFn

    def to_openai_tool_definition(self) -> dict[str, Any]:
        """Serialize into OpenAI / Ollama `/chat/completions` `tools` JSON Schema format."""
        return {
            "type": "function",
            "function": {
                "name": self.spec.name,
                "description": self.spec.description,
                "parameters": self.input_model.model_json_schema(),
            },
        }


# ---------------------------------------------------------------------------
# Concrete Tool Handlers (Backed by SA-21 Catalog, SA-61 RAG & PostgreSQL 16)
# ---------------------------------------------------------------------------


def _program_to_tool_summary(prog: Program) -> ProgramSummaryToolItem:
    raw_modes = getattr(prog, "study_modes", None)
    study_modes = [str(m) for m in raw_modes] if isinstance(raw_modes, (list, tuple)) else []
    return ProgramSummaryToolItem(
        code=prog.code,
        school_code=prog.school_code,  # type: ignore[arg-type]
        title=prog.title,
        degree_level=prog.degree_level,  # type: ignore[arg-type]
        degree_title=prog.degree_title,
        duration_years=int(prog.duration_years),
        study_modes=study_modes,
        source_document=prog.source_document,
    )


def _program_citation(prog: ProgramSummaryToolItem, snippet: str) -> ChatCitation:
    catalog_attr = _build_catalog_source_attribution([prog.school_code])
    raw_src = (prog.source_document or "").strip()
    if not raw_src or raw_src.startswith("TODO("):
        source_doc = catalog_attr
    elif "Catalogue PostgreSQL NAU" in raw_src:
        source_doc = raw_src
    else:
        source_doc = f"{catalog_attr} ({raw_src})"
    return ChatCitation(
        id=f"catalog-{prog.code.lower()}",
        documentTitle=f"{prog.title} ({prog.code}) — {catalog_attr}",
        source_document=source_doc,
        school=prog.school_code.upper(),
        school_code=prog.school_code,
        program=prog.code,
        section=prog.degree_title,
        section_ref=prog.degree_title,
        snippet=snippet[:700],
        chunk_id=f"catalog-{prog.code.lower()}",
    )


def _is_fee_currently_valid(fee_obj: Any, *, today: date | None = None) -> bool:
    if hasattr(fee_obj, "is_current_valid") and isinstance(fee_obj.is_current_valid, bool):
        return fee_obj.is_current_valid
    eff_from = getattr(fee_obj, "effective_from", None)
    eff_to = getattr(fee_obj, "effective_to", None)
    if eff_from is None:
        return True
    ref_day = today or date.today()
    return bool(eff_from <= ref_day and (eff_to is None or eff_to >= ref_day))


def _campaign_to_tool_item(camp: Any) -> CampaignToolItem:
    opens_val = getattr(camp, "opens_at", None)
    closes_val = getattr(camp, "closes_at", None)
    return CampaignToolItem(
        phase_name=str(getattr(camp, "phase_name", None) or getattr(camp, "title", "")),
        academic_year=str(getattr(camp, "academic_year", "")),
        school_code=str(getattr(camp, "school_code", "iit")).lower(),  # type: ignore[arg-type]
        opens_at=opens_val.isoformat() if isinstance(opens_val, (date, datetime)) else (
            str(opens_val) if opens_val else None
        ),
        closes_at=closes_val.isoformat() if isinstance(closes_val, (date, datetime)) else (
            str(closes_val) if closes_val else None
        ),
        is_open=bool(getattr(camp, "is_open", True)),
        source_document=str(getattr(camp, "source_document", "") or ""),
    )


def _format_exact_amount(amount: float) -> str:
    """Format a monetary amount without rounding decimals (trims only trailing .00)."""
    formatted = f"{float(amount):f}".rstrip("0").rstrip(".")
    return formatted or "0"


def _format_catalog_structured_snippet(
    prog: ProgramSummaryToolItem,
    *,
    description: str = "",
    prerequisites: list[PrerequisiteToolItem] | None = None,
    fees: list[FeeToolItem] | None = None,
    campaigns: list[CampaignToolItem] | None = None,
    prefix: str = "",
) -> str:
    """Format structured PostgreSQL catalog fields for VISION prompt injection."""
    catalog_attr = _build_catalog_source_attribution([prog.school_code])
    modes_str = f", modalités: {'/'.join(prog.study_modes)}" if prog.study_modes else ""
    parts: list[str] = [
        f"{prefix}{prog.title} [{prog.code}] ({prog.school_code.upper()}, "
        f"{prog.degree_title}, {prog.duration_years} ans{modes_str})."
    ]
    if description:
        parts.append(description.strip()[:220])
    if prerequisites:
        pr_items = [
            f"{p.entry_track}: {p.required_diploma}"
            + (f" (moy. min. {p.min_average}/20)" if p.min_average is not None else "")
            for p in prerequisites[:3]
        ]
        parts.append("Prérequis: " + " ; ".join(pr_items) + ".")
    if fees:
        fee_items = [
            f"{f.academic_year}: {_format_exact_amount(f.tuition_amount)} {f.currency}"
            + (f" ({f.payment_schedule})" if f.payment_schedule else "")
            for f in fees[:2]
        ]
        parts.append("Tarifs DB: " + " ; ".join(fee_items) + ".")
    elif fees is not None:
        parts.append(
            "Tarifs DB: Aucun tarif publié en base PostgreSQL officielle pour ce programme "
            "(ne jamais inventer ni estimer de montant en DT/TND/EUR ; inviter le candidat "
            "à confirmer la grille tarifaire auprès du secrétariat ou du NAU Responsable)."
        )
    if campaigns:
        camp_items = [
            f"{c.phase_name} ({c.academic_year}"
            + (f", clôture {c.closes_at[:10]}" if c.closes_at else "")
            + ")"
            for c in campaigns[:2]
        ]
        parts.append("Campagnes ouvertes: " + " ; ".join(camp_items) + ".")
    parts.append(f"Source officielle: {catalog_attr}.")
    return " ".join(parts)


async def _resolve_program_identifier(
    db: Any,
    raw_identifier: str,
    *,
    school_code: SchoolCodeLower | None = None,
) -> str:
    """Normalize a program code, alias (GLID/SDIA/Prépa/Licence), UUID, or fuzzy title."""
    cleaned = raw_identifier.strip()
    if not cleaned:
        return cleaned

    # 1. Valid UUID -> pass through unchanged
    try:
        uuid.UUID(cleaned)
        return cleaned
    except ValueError:
        pass

    # 2. Canonical NAU program code shape (e.g. "iit-ing-glid" -> "IIT-ING-GLID")
    upper = cleaned.upper()
    if re.fullmatch(r"(?:IIT|ISB|ISA)-[A-Z0-9-]+", upper):
        return upper

    # 3. Multilingual alias matching (GLID, SDIA, ARSI, Prépa, Licence, Génie Civil, etc.)
    alias_codes = _extract_program_codes_from_text(cleaned, school_code=school_code)
    if alias_codes:
        return alias_codes[0]

    # 4. Fuzzy PostgreSQL fallback via catalog_service.list_programs(search=...)
    if db is not None and _is_async_db_session(db):
        try:
            _, matches = await catalog_service.list_programs(
                db,
                school_code=school_code,
                search=cleaned,
                is_active=True,
                limit=1,
            )
            if matches:
                return str(matches[0].code)
        except Exception:
            if isinstance(db, AsyncSession):
                try:
                    await db.rollback()
                except Exception:
                    pass

    return upper


async def _handle_rag_hybrid_search(
    params: RagHybridSearchInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    if context.db is None:
        out = RagHybridSearchOutput(
            query=params.query,
            normalized_query=params.query,
            campus_scope=params.campus_scope,
            crag_status="NO_MATCH",
            has_grounding=False,
            total_candidates=0,
            hits=[],
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="knowledge.chunks (PostgreSQL pgvector + FTS)",
        )

    effective_categories: tuple[str, ...] | list[str] | None = params.categories
    if (
        effective_categories is None
        and params.category is None
        and (params.regulatory_only or settings.RAG_REGULATORY_ONLY)
    ):
        effective_categories = rag_retrieval_service.REGULATORY_RAG_CATEGORIES

    rag_kwargs: dict[str, Any] = {
        "query": params.query,
        "campus_scope": params.campus_scope,
        "category": params.category,
        "top_k": params.top_k,
        "min_score": params.min_score,
        "include_nau_common": params.include_nau_common,
    }
    if effective_categories:
        rag_kwargs["categories"] = effective_categories

    res = await rag_retrieval_service.search_knowledge_base(context.db, **rag_kwargs)
    from app.services import rag_qa_service

    insufficient_grounding = (
        not res.hits
        or res.crag_status == "NO_MATCH"
        or not rag_qa_service.has_sufficient_concept_grounding(params.query, res)
    )
    if insufficient_grounding:
        out = RagHybridSearchOutput(
            query=res.query,
            normalized_query=res.normalized_query,
            campus_scope=res.campus_scope,
            crag_status="NO_MATCH",
            has_grounding=False,
            total_candidates=res.total_candidates,
            hits=[],
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="knowledge.chunks (SA-61 Hybrid RAG)",
        )
    hit_items: list[RagSearchHitSummary] = []
    citations: list[ChatCitation] = []
    for hit in res.hits:
        hit_items.append(
            RagSearchHitSummary(
                chunk_id=str(hit.chunk_id),
                document_id=str(hit.document_id),
                source_document=hit.source_document,
                document_code=hit.document_code,
                school_code=hit.school_code,
                section_ref=hit.section_ref,
                page_number=hit.page_number,
                snippet=hit.snippet,
                score=hit.score,
            )
        )
        citations.append(
            ChatCitation(
                id=str(hit.chunk_id),
                documentTitle=hit.source_document,
                source_document=hit.source_document,
                document_id=str(hit.document_id),
                school=hit.school_code.upper(),
                school_code=hit.school_code,
                section=hit.section_ref,
                section_ref=hit.section_ref,
                page=hit.page_number,
                page_number=hit.page_number,
                snippet=hit.snippet,
                chunk_id=str(hit.chunk_id),
                relevance_score=round(max(0.0, min(1.0, float(hit.score))), 4),
            )
        )

    out = RagHybridSearchOutput(
        query=res.query,
        normalized_query=res.normalized_query,
        campus_scope=res.campus_scope,
        crag_status=res.crag_status,
        has_grounding=res.has_grounding,
        total_candidates=res.total_candidates,
        hits=hit_items,
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=citations,
        source_attribution="knowledge.chunks (SA-61 Hybrid RAG)",
    )


async def _handle_list_school_programs(
    params: ListSchoolProgramsInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    school_filter = params.school_code or _normalize_school_code(context.campus_scope)
    default_attr = _build_catalog_source_attribution([school_filter] if school_filter else None)
    if context.db is None or not _is_async_db_session(context.db):
        out = ListSchoolProgramsOutput(
            total=0,
            school_filter=school_filter,
            programs=[],
            database_available=False,
            source_attribution=default_attr,
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution=default_attr,
        )

    total, rows = await catalog_service.list_programs(
        context.db,
        school_code=school_filter,
        degree_level=params.degree_level,
        search=params.search,
        is_active=True,
        limit=params.limit,
    )
    items = [_program_to_tool_summary(p) for p in rows]
    attribution = _build_catalog_source_attribution(
        [item.school_code for item in items] or ([school_filter] if school_filter else None)
    )
    if len(items) <= 6:
        citations = [
            _program_citation(
                item,
                _format_catalog_structured_snippet(item),
            )
            for item in items
        ]
    else:
        grouped: dict[tuple[str, str], list[ProgramSummaryToolItem]] = {}
        for item in items:
            grouped.setdefault((item.school_code, item.degree_level), []).append(item)
        citations = []
        for (sc, lvl), grp in grouped.items():
            group_attr = _build_catalog_source_attribution([sc])
            entries = " ; ".join(
                f"{g.title} [{g.code}] ({g.duration_years} ans)" for g in grp
            )
            group_snippet = (
                f"Catalogue {sc.upper()} — {lvl} ({len(grp)} programmes) : {entries}. "
                f"Source officielle: {group_attr}."
            )
            citations.append(
                ChatCitation(
                    id=f"catalog-group-{sc}-{lvl}",
                    documentTitle=f"Catalogue {sc.upper()} ({lvl}) — {group_attr}",
                    source_document=group_attr,
                    school=sc.upper(),
                    school_code=sc,
                    program=grp[0].code,
                    section=lvl,
                    section_ref=lvl,
                    snippet=group_snippet[:1500],
                    chunk_id=f"catalog-group-{sc}-{lvl}",
                )
            )
    out = ListSchoolProgramsOutput(
        total=int(total),
        school_filter=school_filter,
        programs=items,
        database_available=True,
        source_attribution=attribution,
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=citations,
        source_attribution=attribution,
    )


async def _handle_get_program_details(
    params: GetProgramDetailsInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    school_hint = _normalize_school_code(context.campus_scope)
    fallback_attr = _build_catalog_source_attribution([school_hint] if school_hint else None)
    if context.db is None or not _is_async_db_session(context.db):
        out = GetProgramDetailsOutput(
            found=False,
            message="Base de données catalogue indisponible pour cette requête.",
            source_attribution=fallback_attr,
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution=fallback_attr,
        )

    resolved_identifier = await _resolve_program_identifier(
        context.db,
        params.program_identifier,
        school_code=school_hint,
    )
    try:
        detail = await catalog_service.get_program_detail(
            context.db,
            resolved_identifier,
            only_active=True,
        )
    except HTTPException as exc:
        out = GetProgramDetailsOutput(
            found=False,
            message=str(exc.detail),
            source_attribution=fallback_attr,
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution=fallback_attr,
        )

    attribution = _build_catalog_source_attribution([detail.school_code])
    prog_summary = ProgramSummaryToolItem(
        code=detail.code,
        school_code=detail.school_code,
        title=detail.title,
        degree_level=detail.degree_level,
        degree_title=detail.degree_title,
        duration_years=detail.duration_years,
        study_modes=list(detail.study_modes),
        source_document=detail.source_document,
    )
    prereqs = [
        PrerequisiteToolItem(
            entry_track=p.entry_track,
            required_diploma=p.required_diploma,
            min_average=_safe_float(p.min_average),
            notes=p.notes,
            source_document=p.source_document,
        )
        for p in detail.prerequisites
    ]
    fees = [
        FeeToolItem(
            academic_year=f.academic_year,
            tuition_amount=float(f.tuition_amount),
            currency=f.currency,
            payment_schedule=f.payment_schedule,
            is_current_valid=_is_fee_currently_valid(f),
            source_document=f.source_document,
        )
        for f in detail.fees
    ]
    campaigns = [_campaign_to_tool_item(c) for c in detail.active_campaigns]
    snippet = _format_catalog_structured_snippet(
        prog_summary,
        description=detail.description,
        prerequisites=prereqs,
        fees=fees,
        campaigns=campaigns,
    )
    out = GetProgramDetailsOutput(
        found=True,
        program=prog_summary,
        description=detail.description,
        study_modes=list(detail.study_modes),
        prerequisites=prereqs,
        fees=fees,
        active_campaigns=campaigns,
        active_campaign_count=len(campaigns),
        source_attribution=attribution,
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=[_program_citation(prog_summary, snippet)],
        source_attribution=attribution,
    )


async def _handle_compare_programs(
    params: CompareProgramsInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    school_hint = _normalize_school_code(context.campus_scope)
    fallback_attr = _build_catalog_source_attribution([school_hint] if school_hint else None)
    if context.db is None or not _is_async_db_session(context.db):
        out = CompareProgramsOutput(
            count=0,
            programs=[],
            missing_codes=list(params.program_codes),
            source_attribution=fallback_attr,
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution=fallback_attr,
        )

    # Resolve aliases / names / case-insensitive codes while tracking original inputs
    resolved_pairs: list[tuple[str, str]] = []
    seen_resolved: set[str] = set()
    for raw_code in params.program_codes[:4]:
        resolved = await _resolve_program_identifier(
            context.db,
            raw_code,
            school_code=school_hint,
        )
        key = resolved.upper()
        if key not in seen_resolved:
            seen_resolved.add(key)
            resolved_pairs.append((raw_code, resolved))

    resolved_identifiers = [resolved for _, resolved in resolved_pairs]
    compared = await catalog_service.compare_programs(context.db, resolved_identifiers)
    found_codes: set[str] = set()
    items: list[ComparedProgramItem] = []
    citations: list[ChatCitation] = []
    schools_seen: list[str] = []
    for item in compared:
        found_codes.add(item.program.code.upper())
        schools_seen.append(item.program.school_code)
        summary = ProgramSummaryToolItem(
            code=item.program.code,
            school_code=item.program.school_code,
            title=item.program.title,
            degree_level=item.program.degree_level,
            degree_title=item.program.degree_title,
            duration_years=item.program.duration_years,
            study_modes=list(item.program.study_modes),
            source_document=item.program.source_document,
        )
        prereqs = [
            PrerequisiteToolItem(
                entry_track=p.entry_track,
                required_diploma=p.required_diploma,
                min_average=_safe_float(p.min_average),
                notes=p.notes,
                source_document=p.source_document,
            )
            for p in item.prerequisites
        ]
        fees = [
            FeeToolItem(
                academic_year=f.academic_year,
                tuition_amount=float(f.tuition_amount),
                currency=f.currency,
                payment_schedule=f.payment_schedule,
                is_current_valid=_is_fee_currently_valid(f),
                source_document=f.source_document,
            )
            for f in item.fees
        ]
        items.append(ComparedProgramItem(program=summary, prerequisites=prereqs, fees=fees))
        citations.append(
            _program_citation(
                summary,
                _format_catalog_structured_snippet(
                    summary,
                    prerequisites=prereqs,
                    fees=fees,
                    prefix="Comparaison — ",
                ),
            )
        )

    attribution = _build_catalog_source_attribution(schools_seen or None)
    missing = [
        raw_code
        for raw_code, resolved in resolved_pairs
        if resolved.upper() not in found_codes and raw_code.upper() not in found_codes
    ]
    out = CompareProgramsOutput(
        count=len(items),
        programs=items,
        missing_codes=missing,
        source_attribution=attribution,
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=citations,
        source_attribution=attribution,
    )


async def _handle_get_program_prereqs_and_fees(
    params: GetProgramPrereqsFeesInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    school_hint = _normalize_school_code(context.campus_scope)
    fallback_attr = _build_catalog_source_attribution([school_hint] if school_hint else None)
    if context.db is None or not _is_async_db_session(context.db):
        out = GetProgramPrereqsFeesOutput(
            found=False,
            note="Catalogue PostgreSQL indisponible pour consulter les prérequis et frais.",
            source_attribution=fallback_attr,
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution=fallback_attr,
        )

    resolved_identifier = await _resolve_program_identifier(
        context.db,
        params.program_identifier,
        school_code=school_hint,
    )
    try:
        prog = await catalog_service.get_program_by_id_or_code(
            context.db,
            resolved_identifier,
            only_active=True,
        )
    except HTTPException as exc:
        out = GetProgramPrereqsFeesOutput(
            found=False,
            note=str(exc.detail),
            source_attribution=fallback_attr,
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution=fallback_attr,
        )

    # Capture scalar attributes upfront (async SQLAlchemy safety)
    prog_id = prog.id
    prog_code = prog.code
    prog_title = prog.title
    prog_school: SchoolCodeLower = prog.school_code  # type: ignore[assignment]
    prog_summary = _program_to_tool_summary(prog)
    attribution = _build_catalog_source_attribution([prog_school])

    raw_prereqs = await catalog_service.get_program_prerequisites(
        context.db,
        prog_id,
        entry_track=params.entry_track,
    )
    raw_fees = await catalog_service.get_program_fees(
        context.db,
        prog_id,
        academic_year=params.academic_year,
    )
    raw_campaigns: list[Any] = []
    try:
        all_campaigns = await catalog_service.list_campaigns(
            context.db,
            school_code=prog_school,
            academic_year=params.academic_year,
            is_open=True,
        )
        if isinstance(all_campaigns, list):
            raw_campaigns = [
                c
                for c in all_campaigns
                if getattr(c, "program_id", None) in (None, prog_id)
            ]
    except Exception:
        if isinstance(context.db, AsyncSession):
            try:
                await context.db.rollback()
            except Exception:
                pass
        raw_campaigns = []

    today = date.today()
    prereqs = [
        PrerequisiteToolItem(
            entry_track=p.entry_track,  # type: ignore[arg-type]
            required_diploma=p.required_diploma,
            min_average=_safe_float(p.min_average),
            notes=p.notes,
            source_document=p.source_document,
        )
        for p in raw_prereqs
    ]
    fees = [
        FeeToolItem(
            academic_year=f.academic_year,
            tuition_amount=float(f.tuition_amount),
            currency=f.currency,
            payment_schedule=f.payment_schedule,
            is_current_valid=_is_fee_currently_valid(f, today=today),
            source_document=f.source_document,
        )
        for f in raw_fees
    ]
    campaigns = [_campaign_to_tool_item(c) for c in raw_campaigns]

    note_parts = [
        "Tout frais ou seuil officiel doit être confirmé auprès du NAU Responsable "
        "ou de la brochure officielle en vigueur."
    ]
    if not fees:
        note_parts.append(
            "Aucun tarif publié en base PostgreSQL pour ce programme : ne pas inventer de montant."
        )

    out = GetProgramPrereqsFeesOutput(
        found=True,
        program_code=prog_code,
        program_title=prog_title,
        school_code=prog_school,
        prerequisites=prereqs,
        fees=fees,
        active_campaigns=campaigns,
        note=" ".join(note_parts),
        source_attribution=attribution,
    )
    snippet = _format_catalog_structured_snippet(
        prog_summary,
        prerequisites=prereqs,
        fees=fees,
        campaigns=campaigns,
        prefix="Prérequis & Tarifs — ",
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=[_program_citation(prog_summary, snippet)],
        source_attribution=attribution,
    )


async def _handle_evaluate_eligibility(
    params: EvaluateEligibilityInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    missing: list[str] = []
    if params.entry_track is None:
        missing.append("entry_track")
    if params.declared_average is None:
        missing.append("declared_average")

    if context.db is None or not _is_async_db_session(context.db):
        out = EvaluateEligibilityOutput(
            overall_verdict="MISSING_PROFILE_INFO" if missing else "BORDERLINE_CONFIRM_RESPONSABLE",
            assessments=[],
            missing_fields=missing,
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="Règles d'éligibilité NAU — core.program_prerequisite",
        )

    school_filter = params.school_code or _normalize_school_code(context.campus_scope)
    stmt = (
        select(Program, ProgramPrerequisite)
        .join(ProgramPrerequisite, ProgramPrerequisite.program_id == Program.id)
        .where(Program.is_active.is_(True))
    )
    if params.target_program_code:
        stmt = stmt.where(Program.code == params.target_program_code)
    elif school_filter:
        stmt = stmt.where(Program.school_code == school_filter)
    if params.entry_track:
        stmt = stmt.where(ProgramPrerequisite.entry_track == params.entry_track)
    stmt = stmt.order_by(Program.school_code.asc(), Program.code.asc()).limit(10)

    rows = (await context.db.execute(stmt)).all()
    if not rows:
        out = EvaluateEligibilityOutput(
            overall_verdict="MISSING_PROFILE_INFO" if missing else "BORDERLINE_CONFIRM_RESPONSABLE",
            assessments=[],
            missing_fields=missing,
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="Règles d'éligibilité NAU — core.program_prerequisite",
        )

    assessments: list[ProgramEligibilityAssessment] = []
    citations: list[ChatCitation] = []
    seen_citation_codes: set[str] = set()

    for prog, prereq in rows:
        min_avg = _safe_float(prereq.min_average)
        cand_avg = params.declared_average

        if cand_avg is None:
            verdict: Literal[
                "ELIGIBLE",
                "BORDERLINE_CONFIRM_RESPONSABLE",
                "INELIGIBLE",
                "MISSING_PROFILE_INFO",
            ] = "MISSING_PROFILE_INFO"
            reason = (
                f"Voie '{prereq.entry_track}' ({prereq.required_diploma}) identifiée ; "
                "veuillez indiquer votre moyenne déclarée pour vérifier le seuil indicatif."
            )
        elif min_avg is None:
            verdict = "BORDERLINE_CONFIRM_RESPONSABLE"
            reason = (
                f"Voie '{prereq.entry_track}' ({prereq.required_diploma}) soumise à étude "
                "de dossier et confirmation du NAU Responsable."
            )
        elif cand_avg >= min_avg:
            verdict = "ELIGIBLE"
            reason = (
                f"Moyenne déclarée ({cand_avg}/20) >= seuil indicatif ({min_avg}/20) "
                f"pour la voie '{prereq.entry_track}' ({prereq.required_diploma})."
            )
        elif cand_avg >= max(0.0, min_avg - 1.0):
            verdict = "BORDERLINE_CONFIRM_RESPONSABLE"
            reason = (
                f"Cas limite : moyenne déclarée ({cand_avg}/20) proche du seuil indicatif "
                f"({min_avg}/20) — à confirmer par le NAU Responsable."
            )
        else:
            verdict = "INELIGIBLE"
            reason = (
                f"Moyenne déclarée ({cand_avg}/20) inférieure au seuil indicatif ({min_avg}/20) "
                f"pour la voie '{prereq.entry_track}' ; d'autres parcours restent envisageables."
            )

        assessments.append(
            ProgramEligibilityAssessment(
                program_code=prog.code,
                program_title=prog.title,
                school_code=prog.school_code,  # type: ignore[arg-type]
                entry_track=prereq.entry_track,  # type: ignore[arg-type]
                verdict=verdict,
                min_average_required=min_avg,
                candidate_average=cand_avg,
                reason=reason,
                source_document=prereq.source_document or prog.source_document,
            )
        )
        if prog.code not in seen_citation_codes and len(citations) < 4:
            seen_citation_codes.add(prog.code)
            citations.append(
                _program_citation(
                    _program_to_tool_summary(prog),
                    f"Prérequis ({prereq.entry_track}) : {prereq.required_diploma}"
                    + (f" — seuil indicatif {min_avg}/20." if min_avg is not None else "."),
                )
            )

    verdicts = {a.verdict for a in assessments}
    if "ELIGIBLE" in verdicts:
        overall: Literal[
            "ELIGIBLE",
            "BORDERLINE_CONFIRM_RESPONSABLE",
            "INELIGIBLE",
            "MISSING_PROFILE_INFO",
        ] = "ELIGIBLE"
    elif "BORDERLINE_CONFIRM_RESPONSABLE" in verdicts:
        overall = "BORDERLINE_CONFIRM_RESPONSABLE"
    elif "MISSING_PROFILE_INFO" in verdicts:
        overall = "MISSING_PROFILE_INFO"
    else:
        overall = "INELIGIBLE"

    out = EvaluateEligibilityOutput(
        overall_verdict=overall,
        assessments=assessments,
        missing_fields=missing,
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=citations,
        source_attribution="Règles d'éligibilité NAU — core.program_prerequisite",
    )


async def _handle_get_transcript_status(
    params: GetTranscriptStatusInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    _assert_candidate_self_or_staff(params.candidate_id, context)
    target_cand_id = context.candidate_id or params.candidate_id
    if not target_cand_id or context.db is None or not _is_async_db_session(context.db):
        out = GetTranscriptStatusOutput(
            candidate_id=target_cand_id,
            has_uploaded_transcript=False,
            documents=[],
            declared_grades_count=0,
            needs_confirmation=False,
            action_prompt="UPLOAD_RELEVE" if context.is_authenticated else "AUTH_REQUIRED",
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="core.document & core.declared_grades",
            action_prompt=out.action_prompt,
        )

    try:
        cand_uuid = uuid.UUID(str(target_cand_id))
    except ValueError:
        out = GetTranscriptStatusOutput(
            candidate_id=target_cand_id,
            has_uploaded_transcript=False,
            action_prompt="UPLOAD_RELEVE",
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="core.document",
            action_prompt="UPLOAD_RELEVE",
        )

    doc_stmt = (
        select(CandidateDocument)
        .where(CandidateDocument.candidate_id == cand_uuid)
        .order_by(CandidateDocument.uploaded_at.desc())
        .limit(5)
    )
    docs = list((await context.db.execute(doc_stmt)).scalars().all())
    grade_count = int(
        (
            await context.db.scalar(
                select(func.count())
                .select_from(DeclaredGrade)
                .where(DeclaredGrade.candidate_id == cand_uuid)
            )
        )
        or 0
    )

    doc_items: list[TranscriptDocumentStatusItem] = []
    needs_conf = False
    for doc in docs:
        conf = _safe_float(doc.min_confidence)
        review_needed = (
            doc.verification_status in {"PENDING", "MISMATCH_RH"}
            or (conf is not None and conf < settings.VLM_CONFIDENCE_THRESHOLD)
        )
        if review_needed:
            needs_conf = True
        doc_items.append(
            TranscriptDocumentStatusItem(
                document_id=str(doc.id),
                document_type=doc.type,
                verification_status=doc.verification_status,
                min_confidence=conf,
                needs_manual_review=review_needed,
                uploaded_at=doc.uploaded_at.isoformat() if doc.uploaded_at else None,
            )
        )

    has_transcript = len(doc_items) > 0
    action_prompt: ActionPrompt | None = (
        "UPLOAD_RELEVE" if (not has_transcript or needs_conf) else None
    )
    out = GetTranscriptStatusOutput(
        candidate_id=str(cand_uuid),
        has_uploaded_transcript=has_transcript,
        documents=doc_items,
        declared_grades_count=grade_count,
        needs_confirmation=needs_conf,
        action_prompt=action_prompt,
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=[],
        source_attribution="core.document & core.declared_grades",
        action_prompt=action_prompt,
    )


async def _handle_compute_compatibility_score(
    params: ComputeCompatibilityInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    if context.db is None or not _is_async_db_session(context.db):
        out = ComputeCompatibilityOutput(recommendations=[])
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="score_compatibilite() — Catalogue PostgreSQL NAU",
            action_prompt="CONFIRM_SHORTLIST",
        )

    school_filter = params.school_code or _normalize_school_code(context.campus_scope)
    _, programs = await catalog_service.list_programs(
        context.db,
        school_code=school_filter,
        is_active=True,
        limit=30,
    )
    if not programs:
        out = ComputeCompatibilityOutput(recommendations=[])
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="score_compatibilite() — Catalogue PostgreSQL NAU",
        )

    program_ids = [p.id for p in programs]
    prereq_rows = list(
        (
            await context.db.execute(
                select(ProgramPrerequisite).where(ProgramPrerequisite.program_id.in_(program_ids))
            )
        )
        .scalars()
        .all()
    )
    prereqs_by_pid: dict[uuid.UUID, list[ProgramPrerequisite]] = {}
    for pr in prereq_rows:
        prereqs_by_pid.setdefault(pr.program_id, []).append(pr)

    normalized_interests = [i.lower() for i in params.interests]
    scored: list[tuple[float, CompatibilityRecommendationItem, Program]] = []

    for prog in programs:
        prog_prereqs = prereqs_by_pid.get(prog.id, [])
        prog_blob = f"{prog.code} {prog.title} {prog.description} {prog.degree_title}".lower()

        # 1. Academic fit (pure code, zero demographic bias)
        academic_score = 60.0
        track_matched = False
        if params.entry_track:
            matching_pr = [p for p in prog_prereqs if p.entry_track == params.entry_track]
            if matching_pr:
                track_matched = True
                academic_score = 78.0
                min_avgs = [
                    float(p.min_average) for p in matching_pr if p.min_average is not None
                ]
                if params.declared_average is not None and min_avgs:
                    req_min = min(min_avgs)
                    if params.declared_average >= req_min:
                        bonus = min(22.0, (params.declared_average - req_min) * 5.0 + 10.0)
                        academic_score = min(100.0, 78.0 + bonus)
                    elif params.declared_average >= req_min - 1.0:
                        academic_score = 62.0
                    else:
                        academic_score = 35.0
            else:
                academic_score = 45.0
        elif params.declared_average is not None:
            academic_score = min(95.0, max(45.0, params.declared_average * 5.0))

        # 2. Stated interest alignment (word-boundary keyword overlap on official program catalog)
        title_blob = f"{prog.code} {prog.title}".lower()
        if normalized_interests:
            domain_scores: list[float] = []
            for domain in normalized_interests:
                kws = _INTEREST_KEYWORDS.get(domain, (domain,))
                title_hits = sum(1 for kw in kws if _keyword_matches_text(kw, title_blob))
                body_hits = sum(1 for kw in kws if _keyword_matches_text(kw, prog_blob))
                if title_hits > 0:
                    domain_scores.append(min(100.0, 88.0 + min(12.0, title_hits * 4.0)))
                elif body_hits > 0:
                    domain_scores.append(min(85.0, 68.0 + min(17.0, body_hits * 5.0)))
                else:
                    domain_scores.append(40.0)
            interest_score = round(sum(domain_scores) / len(domain_scores), 1)
        else:
            interest_score = 65.0

        total_score = round(0.55 * academic_score + 0.45 * interest_score, 1)
        rationale_parts = [f"Adéquation académique : {round(academic_score, 1)}/100"]
        if track_matched and params.entry_track:
            rationale_parts.append(f"voie '{params.entry_track}' compatible")
        if normalized_interests:
            rationale_parts.append(f"alignement intérêts : {interest_score}/100")

        rec = CompatibilityRecommendationItem(
            program_code=prog.code,
            program_title=prog.title,
            school_code=prog.school_code,  # type: ignore[arg-type]
            degree_level=prog.degree_level,  # type: ignore[arg-type]
            compatibility_score=total_score,
            academic_fit_score=round(academic_score, 1),
            interest_fit_score=interest_score,
            rationale=" ; ".join(rationale_parts) + ".",
            source_document=prog.source_document,
        )
        scored.append((total_score, rec, prog))

    scored.sort(key=lambda item: (item[0], item[1].program_code), reverse=True)
    top_items = scored[: params.top_n]
    recommendations = [item[1] for item in top_items]
    citations = [
        _program_citation(
            _program_to_tool_summary(prog),
            (
                f"{rec.program_title} — score indicatif "
                f"{rec.compatibility_score}/100 ({rec.rationale})"
            ),
        )
        for _, rec, prog in top_items
    ]
    out = ComputeCompatibilityOutput(recommendations=recommendations)
    return _ToolHandlerOutcome(
        output=out,
        citations=citations,
        source_attribution="score_compatibilite() — Catalogue PostgreSQL NAU",
        action_prompt="CONFIRM_SHORTLIST",
    )


async def _handle_prefill_preinscription(
    params: PrefillPreinscriptionInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    _assert_candidate_self_or_staff(params.candidate_id, context)
    target_cand_id = context.candidate_id or params.candidate_id
    school_code = params.school_code or _normalize_school_code(context.campus_scope)
    missing: list[str] = []
    cand_status = context.candidate_status
    edu_level: str | None = None
    specialty: str | None = None
    declared_avg: float | None = None
    has_transcript = False
    prog_code = params.target_program_code
    prog_title: str | None = None

    if target_cand_id and context.db is not None and _is_async_db_session(context.db):
        try:
            cand_uuid = uuid.UUID(str(target_cand_id))
            cand_row = await context.db.get(Candidate, cand_uuid)
            if cand_row is not None:
                cand_status = cand_row.status
                if not school_code and cand_row.school_target in {"iit", "isb", "isa"}:
                    school_code = cand_row.school_target  # type: ignore[assignment]
            prof_row = await context.db.get(CandidateProfile, cand_uuid)
            if prof_row is not None:
                edu_level = prof_row.current_education_level
                specialty = prof_row.current_specialty
                declared_avg = _safe_float(prof_row.declared_overall_avg)
            doc_count = int(
                (
                    await context.db.scalar(
                        select(func.count())
                        .select_from(CandidateDocument)
                        .where(CandidateDocument.candidate_id == cand_uuid)
                    )
                )
                or 0
            )
            has_transcript = doc_count > 0
        except (ValueError, Exception) as exc:
            logger.debug("Prefill DB hydration skipped: %s", exc)
            if isinstance(context.db, AsyncSession):
                try:
                    await context.db.rollback()
                except Exception:
                    pass

        if prog_code:
            try:
                prog_row = await catalog_service.get_program_by_id_or_code(
                    context.db,
                    prog_code,
                    only_active=True,
                )
                prog_code = prog_row.code
                prog_title = prog_row.title
                school_code = prog_row.school_code  # type: ignore[assignment]
            except HTTPException:
                prog_title = None

    if not school_code:
        missing.append("school_code")
    if not prog_code:
        missing.append("target_program_code")
    if not has_transcript:
        missing.append("official_transcript_upload")
    missing.append("explicit_inpdp_consent")

    out = PrefillPreinscriptionOutput(
        candidate_id=target_cand_id,
        candidate_status=cand_status,
        school_code=school_code,
        target_program_code=prog_code,
        target_program_title=prog_title,
        current_education_level=edu_level,
        current_specialty=specialty,
        declared_overall_avg=declared_avg,
        has_uploaded_transcript=has_transcript,
        missing_requirements=missing,
        ready_for_confirmation=(
            school_code is not None and prog_code is not None and has_transcript
        ),
    )
    action_prompt: ActionPrompt | None = "UPLOAD_RELEVE" if not has_transcript else None
    return _ToolHandlerOutcome(
        output=out,
        citations=[],
        source_attribution="core.candidate & core.candidate_profile",
        action_prompt=action_prompt,
    )


async def _handle_submit_preinscription(
    params: SubmitPreinscriptionInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    _assert_candidate_self_or_staff(params.candidate_id, context)
    if not context.is_authenticated or not is_candidate_role(context.actor_role):
        raise PermissionError("Only an authenticated candidate can submit a pre-inscription.")
    # Enforce strict VISION transition rules & HITL lock (never ADMITTED/WAITLIST/REJECTED)
    from app.services.preinscription_service import (
        assert_authenticated_preinscription_status_allowed,
    )

    assert_authenticated_preinscription_status_allowed(context.candidate_status)

    if not params.consent_granted or not params.confirmed:
        out = SubmitPreinscriptionOutput(
            submitted=False,
            requires_hitl_confirmation=True,
            candidate_status=context.candidate_status,
            school_code=params.school_code,
            program_code=params.program_code,
            outbox_event_type=None,
            message=(
                "Confirmation explicite et consentement INPDP (Loi 2004-63) requis avant "
                "soumission définitive du dossier de préinscription."
            ),
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="Gouvernance INPDP & HITL NAU",
        )

    cand_str = context.candidate_id or params.candidate_id
    if not cand_str or not context.account_id:
        raise HTTPException(
            status_code=403,
            detail="The authenticated candidate identity is incomplete.",
        )
    if not isinstance(context.db, AsyncSession):
        raise HTTPException(
            status_code=503,
            detail="A database session is required to persist the pre-inscription.",
        )

    program = await catalog_service.get_program_by_id_or_code(
        context.db,
        params.program_code,
        only_active=True,
    )
    if program.school_code != params.school_code:
        raise HTTPException(
            status_code=422,
            detail="The selected program does not belong to the requested school.",
        )

    from app.services import preinscription_service

    preinscription = await preinscription_service.submit_preinscription(
        context.db,
        actor=CurrentActor(
            account_id=context.account_id,
            role=context.actor_role,
            candidate_id=cand_str,
        ),
        payload=PreinscriptionCreateRequest(
            program_id=program.id,
            school_code=params.school_code,
        ),
    )

    out = SubmitPreinscriptionOutput(
        submitted=True,
        requires_hitl_confirmation=False,
        candidate_status=preinscription.status,
        school_code=params.school_code,
        program_code=params.program_code,
        preinscription_id=str(preinscription.id),
        outbox_event_type="pre-inscription submitted",
        message=(
            f"Préinscription enregistrée pour {params.program_code} "
            f"({params.school_code.upper()}) avec événement core.outbox "
            "'pre-inscription submitted'. La décision finale "
            "appartient exclusivement au NAU Responsable humain."
        ),
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=[],
        source_attribution="core.preinscription, school dossier & core.outbox",
        action_prompt="BOOK_SLOT",
    )


async def _handle_start_qcm_session(
    params: StartQcmSessionInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    _assert_candidate_self_or_staff(params.candidate_id, context)
    school_code = params.school_code or _normalize_school_code(context.campus_scope)
    status_val: Literal["READY", "PENDING_PROGRAM_SELECTION"] = (
        "READY" if (params.program_code or school_code) else "PENDING_PROGRAM_SELECTION"
    )
    out = StartQcmSessionOutput(
        qcm_session_id=f"qcm-{uuid.uuid4().hex[:12]}",
        status=status_val,
        school_code=school_code,
        program_code=params.program_code,
        question_count=params.question_count,
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=[],
        source_attribution="VISION 1.6_Registrar — QCM d'entretien",
    )


async def _handle_list_available_slots(
    params: ListAvailableSlotsInput,
    context: ToolExecutionContext,
) -> _ToolHandlerOutcome:
    """Read-only `core.slot` availability lookup (strictly decoupled from JARVIS workers)."""
    school_filter = params.school_code or _normalize_school_code(context.campus_scope)
    if context.db is None or not _is_async_db_session(context.db):
        out = ListAvailableSlotsOutput(
            school_filter=school_filter,
            total_available=0,
            slots=[],
        )
        return _ToolHandlerOutcome(
            output=out,
            citations=[],
            source_attribution="core.slot (lecture seule)",
            action_prompt="BOOK_SLOT",
        )

    sql_parts = [
        "SELECT id, school_code, start_time, end_time, room_or_link, status "
        "FROM core.slot "
        "WHERE status = 'FREE' AND start_time > NOW()"
    ]
    bind_params: dict[str, Any] = {"lim": params.limit}
    if school_filter is not None:
        sql_parts.append("AND school_code = :school_code")
        bind_params["school_code"] = school_filter
    sql_parts.append("ORDER BY start_time ASC LIMIT :lim")

    rows = (await context.db.execute(text(" ".join(sql_parts)), bind_params)).mappings().all()
    slot_items: list[AvailableSlotToolItem] = []
    for row in rows:
        start_val = row["start_time"]
        end_val = row["end_time"]
        slot_items.append(
            AvailableSlotToolItem(
                slot_id=str(row["id"]),
                school_code=str(row["school_code"]).lower(),  # type: ignore[arg-type]
                start_time=(
                    start_val.isoformat() if isinstance(start_val, datetime) else str(start_val)
                ),
                end_time=(end_val.isoformat() if isinstance(end_val, datetime) else str(end_val)),
                room_or_link=row.get("room_or_link"),
                status=str(row.get("status") or "FREE"),
            )
        )

    out = ListAvailableSlotsOutput(
        school_filter=school_filter,
        total_available=len(slot_items),
        slots=slot_items,
    )
    return _ToolHandlerOutcome(
        output=out,
        citations=[],
        source_attribution="core.slot (lecture seule)",
        action_prompt="BOOK_SLOT",
    )


# ---------------------------------------------------------------------------
# Agent Tool Registry & Dispatcher (`ToolDispatcherProtocol` — SA-70)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentControlLoopResult:
    """Structured trace of a bounded LLM + Control Loop + Tools cycle (BDR SQL vs BDV RAG)."""

    iterations_executed: int
    data_sources_used: tuple[str, ...] = ()
    records: list[ToolCallRecord] = field(default_factory=list)
    results: list[ToolExecutionResult] = field(default_factory=list)
    citations: list[ChatCitation] = field(default_factory=list)
    crag_status: CragStatus | None = None


class AgentToolDispatcher:
    """Typed tool registry, validator, selector, and executor for VISION sub-agents (SA-70)."""

    def __init__(self, *, register_defaults: bool = True) -> None:
        self._tools: dict[str, RegisteredTool] = {}
        if register_defaults:
            self._register_default_tools()

    def register_tool(
        self,
        *,
        name: str,
        description: str,
        allowed_sub_agents: tuple[VisionSubAgent, ...],
        permission_level: ToolPermissionLevel,
        input_model: type[BaseModel],
        output_model: type[BaseModel],
        handler: ToolHandlerFn,
        source_attribution: str | None = None,
    ) -> AgentToolSpec:
        """Register or override a typed tool with its Pydantic input/output contracts."""
        spec = AgentToolSpec(
            name=name,
            description=description,
            allowed_sub_agents=allowed_sub_agents,
            permission_level=permission_level,
            input_schema=input_model.model_json_schema(),
            source_attribution=source_attribution,
        )
        self._tools[name] = RegisteredTool(
            spec=spec,
            input_model=input_model,
            output_model=output_model,
            handler=handler,
        )
        return spec

    def get_tool(self, tool_name: str) -> RegisteredTool | None:
        return self._tools.get(tool_name)

    def list_all_tools(self) -> list[AgentToolSpec]:
        return [entry.spec for entry in self._tools.values()]

    def list_tools_for_subagent(self, sub_agent: VisionSubAgent) -> list[AgentToolSpec]:
        return [
            entry.spec
            for entry in self._tools.values()
            if sub_agent in entry.spec.allowed_sub_agents
        ]

    def to_openai_tools(
        self,
        sub_agent: VisionSubAgent,
        *,
        allowed_names: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Export OpenAI-compatible function-calling schemas for a VISION sub-agent."""
        allowed_set = set(allowed_names) if allowed_names is not None else None
        exported: list[dict[str, Any]] = []
        for entry in self._tools.values():
            if sub_agent not in entry.spec.allowed_sub_agents:
                continue
            if allowed_set is not None and entry.spec.name not in allowed_set:
                continue
            exported.append(entry.to_openai_tool_definition())
        return exported

    async def dispatch(
        self,
        sub_agent: VisionSubAgent,
        tool_name: str,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ToolExecutionResult:
        """Validate Pydantic input, execute tool handler, and validate Pydantic output."""
        entry = self._tools.get(tool_name)
        if entry is None:
            return ToolExecutionResult(
                tool_name=tool_name,
                ok=False,
                error=f"Tool '{tool_name}' is not registered in AgentToolDispatcher.",
            )

        if sub_agent not in entry.spec.allowed_sub_agents:
            return ToolExecutionResult(
                tool_name=tool_name,
                ok=False,
                blocked_reason=(
                    f"Tool '{tool_name}' is not permitted for sub-agent '{sub_agent}'."
                ),
                error=f"Tool '{tool_name}' is not permitted for sub-agent '{sub_agent}'.",
                source_attribution=entry.spec.source_attribution,
            )

        try:
            validated_in = entry.input_model.model_validate(arguments or {})
        except ValidationError as exc:
            first_err = exc.errors()[0] if exc.errors() else {"msg": str(exc)}
            loc = ".".join(str(part) for part in first_err.get("loc", ()))
            detail = f"Invalid input for '{tool_name}'" + (
                f" ({loc}: {first_err.get('msg')})" if loc else f": {first_err.get('msg')}"
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                ok=False,
                error=detail,
                source_attribution=entry.spec.source_attribution,
            )

        try:
            outcome = await entry.handler(validated_in, context)
            validated_out = entry.output_model.model_validate(
                outcome.output.model_dump()
                if isinstance(outcome.output, BaseModel)
                else outcome.output
            )
        except PermissionError as exc:
            return ToolExecutionResult(
                tool_name=tool_name,
                ok=False,
                blocked_reason=str(exc),
                error=str(exc),
                source_attribution=entry.spec.source_attribution,
            )
        except Exception as exc:
            logger.warning("Tool '%s' execution failed: %s", tool_name, exc)
            return ToolExecutionResult(
                tool_name=tool_name,
                ok=False,
                error=f"Tool '{tool_name}' execution error: {exc}",
                source_attribution=entry.spec.source_attribution,
            )

        return ToolExecutionResult(
            tool_name=tool_name,
            ok=True,
            data=validated_out.model_dump(mode="json"),
            citations=list(outcome.citations),
            source_attribution=outcome.source_attribution or entry.spec.source_attribution,
            action_prompt=outcome.action_prompt,
        )

    async def execute_secured(
        self,
        sub_agent: VisionSubAgent,
        tool_name: str,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
        *,
        action_guard: ActionGuardProtocol | None = None,
    ) -> tuple[ToolExecutionResult, ToolCallRecord]:
        """Enforce SA-71 ActionGuard authorization + PII-masked audit around `dispatch()`."""
        guard: ActionGuardProtocol = action_guard or get_default_action_guard()
        entry = self._tools.get(tool_name)
        safe_args = dict(arguments or {})

        if entry is None:
            # Still check HITL / auth blocks on unregistered tool attempts (e.g. admit_candidate)
            synthetic_spec = AgentToolSpec(
                name=tool_name[:100] if len(tool_name) >= 2 else "unknown_tool",
                description="Unregistered tool invocation attempt checked by SA-71 security guard.",
                allowed_sub_agents=(sub_agent,),
                permission_level=(
                    "AUTH_STATE_CHANGE"
                    if _is_state_changing_tool_name(tool_name)
                    else "PUBLIC_READ"
                ),
            )
            decision = await guard.authorize(synthetic_spec, safe_args, context)
            if not decision.allowed:
                block_status = _decision_to_block_status(decision)
                rec = ToolCallRecord(
                    tool_name=synthetic_spec.name,
                    sub_agent=sub_agent,
                    permission_level=synthetic_spec.permission_level,
                    arguments=mask_pii_for_audit(safe_args),
                    status=block_status,  # type: ignore[arg-type]
                    error=decision.reason,
                )
                if decision.audit_required:
                    await guard.record_audit(synthetic_spec, rec, context)
                return (
                    ToolExecutionResult(
                        tool_name=synthetic_spec.name,
                        ok=False,
                        blocked_reason=decision.reason,
                        error=decision.reason,
                        action_prompt=decision.action_prompt,
                    ),
                    rec,
                )

            err_msg = f"Tool '{tool_name}' is not registered in AgentToolDispatcher."
            rec = ToolCallRecord(
                tool_name=synthetic_spec.name,
                sub_agent=sub_agent,
                permission_level="PUBLIC_READ",
                arguments=mask_pii_for_audit(safe_args),
                status="BLOCKED_RBAC",
                error=err_msg,
            )
            await guard.record_audit(synthetic_spec, rec, context)
            return ToolExecutionResult(tool_name=tool_name, ok=False, error=err_msg), rec

        spec = entry.spec
        if sub_agent not in spec.allowed_sub_agents:
            err_msg = f"Tool '{tool_name}' is not permitted for sub-agent '{sub_agent}'."
            rec = ToolCallRecord(
                tool_name=spec.name,
                sub_agent=sub_agent,
                permission_level=spec.permission_level,
                arguments=mask_pii_for_audit(safe_args),
                status="BLOCKED_RBAC",
                error=err_msg,
                source_attribution=spec.source_attribution,
            )
            await guard.record_audit(spec, rec, context)
            return (
                ToolExecutionResult(
                    tool_name=spec.name,
                    ok=False,
                    blocked_reason=err_msg,
                    error=err_msg,
                    source_attribution=spec.source_attribution,
                ),
                rec,
            )

        t0 = time.perf_counter_ns()
        decision = await guard.authorize(spec, safe_args, context)
        if not decision.allowed:
            block_status = _decision_to_block_status(decision)
            rec = ToolCallRecord(
                tool_name=spec.name,
                sub_agent=sub_agent,
                permission_level=spec.permission_level,
                arguments=mask_pii_for_audit(safe_args),
                status=block_status,  # type: ignore[arg-type]
                error=decision.reason,
                source_attribution=spec.source_attribution,
            )
            if decision.audit_required:
                await guard.record_audit(spec, rec, context)
            return (
                ToolExecutionResult(
                    tool_name=spec.name,
                    ok=False,
                    blocked_reason=decision.reason,
                    error=decision.reason,
                    action_prompt=decision.action_prompt,
                    source_attribution=spec.source_attribution,
                ),
                rec,
            )

        exec_result = await self.dispatch(sub_agent, spec.name, safe_args, context)
        elapsed = max(0, int((time.perf_counter_ns() - t0) / 1_000_000))
        rec = ToolCallRecord(
            tool_name=spec.name,
            sub_agent=sub_agent,
            permission_level=spec.permission_level,
            arguments=mask_pii_for_audit(safe_args),
            status="EXECUTED" if exec_result.ok else "ERROR",
            result_summary=(
                mask_pii_in_text(str(exec_result.data))[:240]
                if exec_result.data is not None
                else None
            ),
            source_attribution=exec_result.source_attribution or spec.source_attribution,
            latency_ms=elapsed,
            error=mask_pii_in_text(exec_result.error) if exec_result.error else None,
        )
        if decision.audit_required or not exec_result.ok:
            await guard.record_audit(spec, rec, context)
        return exec_result, rec

    # ── Dynamic Tool Selection (OpenAI-Compatible LLM + Deterministic Fallback) ──

    def select_tools_deterministic(
        self,
        *,
        sub_agent: VisionSubAgent,
        message: str,
        intent: str,
        campus_scope: CampusScope = "all",
        declared_facts: dict[str, Any] | None = None,
        context: ToolExecutionContext | None = None,
        allowed_tools: tuple[str, ...] | None = None,
    ) -> list[SelectedToolCall]:
        """Select concrete tool call(s) deterministically across FR, Fusha, Derja & Arabizi."""
        allowed_set = (
            set(allowed_tools)
            if allowed_tools is not None
            else {t.name for t in self.list_tools_for_subagent(sub_agent)}
        )
        max_calls = max(1, int(settings.AGENT_MAX_TOOL_CALLS_PER_TURN))
        facts = declared_facts or {}
        has_live_db = bool(context is not None and isinstance(context.db, AsyncSession))
        has_any_db = bool(context is not None and context.db is not None)

        mentioned_schools = _extract_mentioned_schools(message)
        school_code = _extract_school_from_text(message, fallback_scope=campus_scope)
        program_codes = _extract_program_codes_from_text(message, school_code=school_code)
        declared_avg = _extract_average_from_text(message)
        if declared_avg is None:
            declared_avg = _safe_float(facts.get("declared_overall_avg"))
        entry_track = _extract_entry_track_from_text(
            message,
            facts,
            target_program_codes=program_codes,
        )
        interests = _extract_interests_from_text(message, facts)

        selected: list[SelectedToolCall] = []

        if sub_agent == "1.2_Librarian":
            if (
                len(program_codes) >= 2
                and _COMPARISON_CUES_RE.search(message)
                and has_live_db
                and "compare_programs_tool" in allowed_set
            ):
                selected.append(
                    SelectedToolCall(
                        tool_name="compare_programs_tool",
                        arguments={"program_codes": program_codes[:4]},
                        selection_source="deterministic_router",
                    )
                )
            elif (
                len(program_codes) == 1
                and _FEE_OR_PREREQ_CUES_RE.search(message)
                and has_live_db
                and "get_program_prerequisites_and_fees_tool" in allowed_set
            ):
                selected.append(
                    SelectedToolCall(
                        tool_name="get_program_prerequisites_and_fees_tool",
                        arguments={
                            "program_identifier": program_codes[0],
                            "entry_track": entry_track,
                        },
                        selection_source="deterministic_router",
                    )
                )
            elif (
                (
                    _CATALOG_LIST_CUES_RE.search(message)
                    or (
                        not program_codes
                        and _FEE_OR_PREREQ_CUES_RE.search(message)
                        and (
                            _extract_requested_degree_level(message) is not None
                            or school_code is not None
                        )
                    )
                    or (
                        not program_codes
                        and _COMPARISON_CUES_RE.search(message)
                        and len(mentioned_schools) >= 2
                    )
                )
                and has_live_db
                and "list_school_programs_tool" in allowed_set
            ):
                list_args: dict[str, Any] = {
                    "school_code": school_code,
                    "limit": 40 if school_code is None else 30,
                }
                req_degree = _extract_requested_degree_level(message)
                if req_degree is not None:
                    list_args["degree_level"] = req_degree
                selected.append(
                    SelectedToolCall(
                        tool_name="list_school_programs_tool",
                        arguments=list_args,
                        selection_source="deterministic_router",
                    )
                )
            elif (
                len(program_codes) == 1
                and has_live_db
                and "get_program_details_tool" in allowed_set
            ):
                selected.append(
                    SelectedToolCall(
                        tool_name="get_program_details_tool",
                        arguments={"program_identifier": program_codes[0]},
                        selection_source="deterministic_router",
                    )
                )

            if has_any_db and "rag_hybrid_search_tool" in allowed_set:
                bdr_first_enabled = bool(getattr(settings, "AGENT_BDR_FIRST_ROUTING", False))
                reg_only_enabled = bool(getattr(settings, "RAG_REGULATORY_ONLY", False))
                should_append_rag = (
                    not bdr_first_enabled
                    or not selected
                    or is_regulatory_policy_query(message)
                )
                if should_append_rag:
                    rag_args: dict[str, Any] = {
                        "query": message,
                        "campus_scope": campus_scope,
                        "top_k": 5,
                    }
                    if reg_only_enabled:
                        rag_args["regulatory_only"] = True
                    selected.append(
                        SelectedToolCall(
                            tool_name="rag_hybrid_search_tool",
                            arguments=rag_args,
                            selection_source="deterministic_router",
                        )
                    )

        elif sub_agent == "1.3_Gatekeeper":
            if has_live_db and "evaluate_eligibility_tool" in allowed_set:
                selected.append(
                    SelectedToolCall(
                        tool_name="evaluate_eligibility_tool",
                        arguments={
                            "entry_track": entry_track,
                            "declared_average": declared_avg,
                            "bac_section": facts.get("bac_section"),
                            "current_specialty": facts.get("current_specialty"),
                            "school_code": school_code,
                            "target_program_code": program_codes[0] if program_codes else None,
                        },
                        selection_source="deterministic_router",
                    )
                )
            if (
                has_live_db
                and program_codes
                and _FEE_OR_PREREQ_CUES_RE.search(message)
                and "get_program_prerequisites_and_fees_tool" in allowed_set
            ):
                selected.append(
                    SelectedToolCall(
                        tool_name="get_program_prerequisites_and_fees_tool",
                        arguments={
                            "program_identifier": program_codes[0],
                            "entry_track": entry_track,
                        },
                        selection_source="deterministic_router",
                    )
                )

        elif sub_agent == "1.4_Reader":
            if "get_transcript_extraction_status_tool" in allowed_set:
                selected.append(
                    SelectedToolCall(
                        tool_name="get_transcript_extraction_status_tool",
                        arguments={
                            "candidate_id": context.candidate_id if context is not None else None
                        },
                        selection_source="deterministic_router",
                    )
                )

        elif sub_agent == "1.5_Advisor":
            if (
                len(program_codes) >= 2
                and _COMPARISON_CUES_RE.search(message)
                and has_live_db
                and "compare_programs_tool" in allowed_set
            ):
                selected.append(
                    SelectedToolCall(
                        tool_name="compare_programs_tool",
                        arguments={"program_codes": program_codes[:4]},
                        selection_source="deterministic_router",
                    )
                )
            elif (
                len(program_codes) == 1
                and _FEE_OR_PREREQ_CUES_RE.search(message)
                and has_live_db
                and "get_program_prerequisites_and_fees_tool" in allowed_set
            ):
                selected.append(
                    SelectedToolCall(
                        tool_name="get_program_prerequisites_and_fees_tool",
                        arguments={
                            "program_identifier": program_codes[0],
                            "entry_track": entry_track,
                        },
                        selection_source="deterministic_router",
                    )
                )
            elif (
                (
                    _CATALOG_LIST_CUES_RE.search(message)
                    or (
                        not program_codes
                        and _FEE_OR_PREREQ_CUES_RE.search(message)
                        and (
                            _extract_requested_degree_level(message) is not None
                            or school_code is not None
                        )
                    )
                    or (
                        not program_codes
                        and _COMPARISON_CUES_RE.search(message)
                        and len(mentioned_schools) >= 2
                    )
                )
                and has_live_db
                and "list_school_programs_tool" in allowed_set
            ):
                list_args: dict[str, Any] = {
                    "school_code": school_code,
                    "limit": 40 if school_code is None else 30,
                }
                req_degree = _extract_requested_degree_level(message)
                if req_degree is not None:
                    list_args["degree_level"] = req_degree
                selected.append(
                    SelectedToolCall(
                        tool_name="list_school_programs_tool",
                        arguments=list_args,
                        selection_source="deterministic_router",
                    )
                )
            elif (
                len(program_codes) == 1
                and has_live_db
                and "get_program_details_tool" in allowed_set
            ):
                selected.append(
                    SelectedToolCall(
                        tool_name="get_program_details_tool",
                        arguments={"program_identifier": program_codes[0]},
                        selection_source="deterministic_router",
                    )
                )
            if has_live_db and "compute_compatibility_score_tool" in allowed_set:
                selected.append(
                    SelectedToolCall(
                        tool_name="compute_compatibility_score_tool",
                        arguments={
                            "school_code": school_code,
                            "entry_track": entry_track,
                            "declared_average": declared_avg,
                            "interests": interests,
                            "top_n": 3,
                        },
                        selection_source="deterministic_router",
                    )
                )

        elif sub_agent == "1.6_Registrar":
            if (
                intent == "INTERVIEW_SCHEDULING" or _SLOT_CUES_RE.search(message)
            ) and "list_available_slots_tool" in allowed_set:
                selected.append(
                    SelectedToolCall(
                        tool_name="list_available_slots_tool",
                        arguments={"school_code": school_code, "limit": 5},
                        selection_source="deterministic_router",
                    )
                )
            elif _QCM_CUES_RE.search(message) and "start_qcm_session_tool" in allowed_set:
                selected.append(
                    SelectedToolCall(
                        tool_name="start_qcm_session_tool",
                        arguments={
                            "candidate_id": context.candidate_id if context is not None else None,
                            "school_code": school_code,
                            "program_code": program_codes[0] if program_codes else None,
                            "question_count": 8,
                        },
                        selection_source="deterministic_router",
                    )
                )
            elif (
                _SUBMIT_CUES_RE.search(message)
                and school_code is not None
                and program_codes
                and "submit_preinscription_tool" in allowed_set
            ):
                selected.append(
                    SelectedToolCall(
                        tool_name="submit_preinscription_tool",
                        arguments={
                            "candidate_id": context.candidate_id if context is not None else None,
                            "school_code": school_code,
                            "program_code": program_codes[0],
                            "consent_granted": False,
                            "confirmed": False,
                        },
                        selection_source="deterministic_router",
                    )
                )
            elif "prefill_preinscription_tool" in allowed_set:
                selected.append(
                    SelectedToolCall(
                        tool_name="prefill_preinscription_tool",
                        arguments={
                            "candidate_id": context.candidate_id if context is not None else None,
                            "target_program_code": program_codes[0] if program_codes else None,
                            "school_code": school_code,
                        },
                        selection_source="deterministic_router",
                    )
                )

        return selected[:max_calls]

    async def select_tools_with_llm(
        self,
        *,
        sub_agent: VisionSubAgent,
        message: str,
        intent: str,
        campus_scope: CampusScope = "all",
        declared_facts: dict[str, Any] | None = None,
        context: ToolExecutionContext | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        force_llm_call: bool = False,
    ) -> list[SelectedToolCall]:
        """Select tools via OpenAI-compatible function calling, with deterministic fallback."""
        import app.services.llm_service as llm_mod

        openai_tools = self.to_openai_tools(sub_agent, allowed_names=allowed_tools)
        if not openai_tools:
            return []

        active_settings = llm_mod.settings
        provider = str(active_settings.LLM_PROVIDER).lower().strip()
        api_key_set = bool(str(active_settings.LLM_API_KEY).strip())
        can_call_remote = provider == "ollama" or (
            provider == "openai_compatible" and api_key_set
        )
        raw_tool_flag = getattr(active_settings, "AGENT_LLM_TOOL_CALLING_ENABLED", False)
        llm_tool_calling_on = force_llm_call or (
            isinstance(raw_tool_flag, bool) and raw_tool_flag
        )

        if can_call_remote and llm_tool_calling_on:
            allowed_names = {t["function"]["name"] for t in openai_tools}
            selector_messages = [
                {
                    "role": "system",
                    "content": (
                        f"You are the SmartCampus AI VISION tool selector for {sub_agent}. "
                        "Select only the necessary registered tools with valid JSON arguments. "
                        "Use PostgreSQL SQL (BDR) tools for structured programs, fees, "
                        "prerequisites, eligibility, and slots; use rag_hybrid_search_tool (BDV) "
                        "for regulatory, policy, equivalence, and unstructured knowledge queries. "
                        f"Current campus_scope={campus_scope}, intent={intent}. "
                        "Never invent admission decisions."
                    ),
                },
                {"role": "user", "content": message},
            ]
            try:
                _, raw_calls, _ = await llm_mod._call_openai_compatible_with_tools(
                    selector_messages,
                    tools=openai_tools,
                    temperature=0.0,
                    max_tokens=256,
                    tool_choice="auto",
                )
                max_calls = max(1, int(settings.AGENT_MAX_TOOL_CALLS_PER_TURN))
                parsed: list[SelectedToolCall] = []
                for call in raw_calls[:max_calls]:
                    fn = call.get("function") or {}
                    t_name = str(fn.get("name") or call.get("name") or "").strip()
                    if not t_name or t_name not in allowed_names:
                        continue
                    raw_args = fn.get("arguments", call.get("arguments", {}))
                    if isinstance(raw_args, str):
                        try:
                            args_dict = json.loads(raw_args) if raw_args.strip() else {}
                        except json.JSONDecodeError:
                            continue
                    elif isinstance(raw_args, dict):
                        args_dict = dict(raw_args)
                    else:
                        args_dict = {}
                    if not isinstance(args_dict, dict):
                        continue
                    parsed.append(
                        SelectedToolCall(
                            tool_name=t_name,
                            arguments=args_dict,
                            selection_source="llm_tool_call",
                            call_id=str(call.get("id")) if call.get("id") else None,
                        )
                    )
                if parsed:
                    return parsed
            except Exception as exc:
                logger.debug(
                    "LLM tool selection unavailable for %s (%s); using deterministic router.",
                    sub_agent,
                    exc,
                )

        return self.select_tools_deterministic(
            sub_agent=sub_agent,
            message=message,
            intent=intent,
            campus_scope=campus_scope,
            declared_facts=declared_facts,
            context=context,
            allowed_tools=allowed_tools,
        )

    async def run_bounded_control_loop(
        self,
        *,
        sub_agent: VisionSubAgent,
        message: str,
        intent: str,
        campus_scope: CampusScope = "all",
        context: ToolExecutionContext,
        declared_facts: dict[str, Any] | None = None,
        allowed_tools: tuple[str, ...] | None = None,
        action_guard: ActionGuardProtocol | None = None,
        max_iterations: int | None = None,
        regulatory_only: bool | None = None,
    ) -> AgentControlLoopResult:
        """Execute a bounded LLM + Control Loop + Tools cycle separating BDR SQL from BDV RAG."""
        resolved_max = max(
            1,
            int(
                max_iterations
                if max_iterations is not None
                else getattr(settings, "AGENT_CONTROL_LOOP_MAX_ITERATIONS", 2)
            ),
        )
        reg_only_flag = (
            bool(regulatory_only)
            if regulatory_only is not None
            else bool(getattr(settings, "RAG_REGULATORY_ONLY", False))
        )

        # Iteration 1: Select primary tools (BDR SQL first for structured queries, BDV for rules)
        initial_calls = await self.select_tools_with_llm(
            sub_agent=sub_agent,
            message=message,
            intent=intent,
            campus_scope=campus_scope,
            declared_facts=declared_facts,
            context=context,
            allowed_tools=allowed_tools,
        )

        # Enforce BDR-first separation on iteration 1 if a structured SQL tool is already planned
        has_bdr_call = any(c.tool_name != "rag_hybrid_search_tool" for c in initial_calls)
        if has_bdr_call and not is_regulatory_policy_query(message):
            iter1_calls = [c for c in initial_calls if c.tool_name != "rag_hybrid_search_tool"]
        else:
            iter1_calls = list(initial_calls)

        records: list[ToolCallRecord] = []
        results: list[ToolExecutionResult] = []
        citations: list[ChatCitation] = []
        sources_used: list[str] = []
        crag_status: CragStatus | None = None
        rag_executed = False
        bdr_grounded = False

        async def _run_batch(calls: list[SelectedToolCall]) -> None:
            nonlocal rag_executed, bdr_grounded, crag_status
            for call in calls:
                args = dict(call.arguments or {})
                if call.tool_name == "rag_hybrid_search_tool":
                    rag_executed = True
                    if reg_only_flag and "regulatory_only" not in args and "category" not in args:
                        args["regulatory_only"] = True
                res, rec = await self.execute_secured(
                    sub_agent,
                    call.tool_name,
                    args,
                    context,
                    action_guard=action_guard,
                )
                results.append(res)
                records.append(rec)
                citations.extend(res.citations)
                if res.ok and res.data is not None:
                    if call.tool_name == "rag_hybrid_search_tool":
                        raw_crag = res.data.get("crag_status")
                        if raw_crag in {"GROUNDED", "LOW_CONFIDENCE", "NO_MATCH"}:
                            crag_status = raw_crag
                        if "BDV_RAG" not in sources_used and res.data.get("has_grounding"):
                            sources_used.append("BDV_RAG")
                    elif not is_empty_tool_result_data(res.data):
                        if not _OFF_CATALOG_CONCEPT_RE.search(message):
                            bdr_grounded = True
                        if "BDR_SQL" not in sources_used:
                            sources_used.append("BDR_SQL")

        await _run_batch(iter1_calls)
        iterations_executed = 1

        # Control check: stop after 1 iteration if BDR already answered a non-regulatory query,
        # or if max_iterations == 1. Otherwise fall back to regulatory BDV RAG on iteration 2.
        rag_tool_entry = self.get_tool("rag_hybrid_search_tool")
        rag_allowed = (
            rag_tool_entry is not None
            and (allowed_tools is None or "rag_hybrid_search_tool" in allowed_tools)
            and sub_agent in rag_tool_entry.spec.allowed_sub_agents
        )
        needs_bdv_fallback = (
            context.db is not None
            and iterations_executed < resolved_max
            and not rag_executed
            and rag_allowed
            and (not bdr_grounded or is_regulatory_policy_query(message))
        )
        if needs_bdv_fallback:
            rag_fallback_call = SelectedToolCall(
                tool_name="rag_hybrid_search_tool",
                arguments={
                    "query": message,
                    "campus_scope": campus_scope,
                    "top_k": 5,
                    **({"regulatory_only": True} if reg_only_flag else {}),
                },
                selection_source="deterministic_router",
            )
            await _run_batch([rag_fallback_call])
            iterations_executed += 1

        return AgentControlLoopResult(
            iterations_executed=iterations_executed,
            data_sources_used=tuple(sources_used),
            records=records,
            results=results,
            citations=citations,
            crag_status=crag_status,
        )

    # ── Default 12-Tool Registration ─────────────────────────────────────────

    def _register_default_tools(self) -> None:
        self.register_tool(
            name="rag_hybrid_search_tool",
            description=(
                "Search official IIT/ISB/ISA corpus chunks using SA-61 hybrid pgvector + "
                "PostgreSQL FTS RRF retrieval and Corrective RAG grounding."
            ),
            allowed_sub_agents=("1.2_Librarian",),
            permission_level="PUBLIC_READ",
            input_model=RagHybridSearchInput,
            output_model=RagHybridSearchOutput,
            handler=_handle_rag_hybrid_search,
            source_attribution="knowledge.chunks (SA-61 Hybrid RAG)",
        )
        self.register_tool(
            name="list_school_programs_tool",
            description="List active official NAU academic programs filtered by school or degree.",
            allowed_sub_agents=("1.2_Librarian", "1.5_Advisor"),
            permission_level="PUBLIC_READ",
            input_model=ListSchoolProgramsInput,
            output_model=ListSchoolProgramsOutput,
            handler=_handle_list_school_programs,
            source_attribution="Catalogue PostgreSQL NAU — IIT/ISB/ISA",
        )
        self.register_tool(
            name="get_program_details_tool",
            description=(
                "Fetch complete details, prerequisites, official DB fees, and active campaigns "
                "for a specific IIT/ISB/ISA program by code, alias, name, or UUID."
            ),
            allowed_sub_agents=("1.2_Librarian", "1.5_Advisor"),
            permission_level="PUBLIC_READ",
            input_model=GetProgramDetailsInput,
            output_model=GetProgramDetailsOutput,
            handler=_handle_get_program_details,
            source_attribution="Catalogue PostgreSQL NAU — IIT/ISB/ISA",
        )
        self.register_tool(
            name="compare_programs_tool",
            description=(
                "Compare 2 to 4 official IIT/ISB/ISA programs side by side by code or alias "
                "(e.g. Prépa vs Licence, GLID vs SDIA)."
            ),
            allowed_sub_agents=("1.2_Librarian", "1.5_Advisor"),
            permission_level="PUBLIC_READ",
            input_model=CompareProgramsInput,
            output_model=CompareProgramsOutput,
            handler=_handle_compare_programs,
            source_attribution="Catalogue PostgreSQL NAU — IIT/ISB/ISA",
        )
        self.register_tool(
            name="get_program_prerequisites_and_fees_tool",
            description=(
                "Retrieve official database entry prerequisites, active admission campaigns, "
                "and tuition fee schedules for a given program without inventing figures."
            ),
            allowed_sub_agents=("1.2_Librarian", "1.3_Gatekeeper", "1.5_Advisor"),
            permission_level="PUBLIC_READ",
            input_model=GetProgramPrereqsFeesInput,
            output_model=GetProgramPrereqsFeesOutput,
            handler=_handle_get_program_prereqs_and_fees,
            source_attribution="Catalogue PostgreSQL NAU — IIT/ISB/ISA",
        )
        self.register_tool(
            name="evaluate_eligibility_tool",
            description=(
                "Deterministically evaluate a student's declared diploma and average against "
                "official core.program_prerequisite rules (indicative only, HITL safe)."
            ),
            allowed_sub_agents=("1.3_Gatekeeper",),
            permission_level="PUBLIC_READ",
            input_model=EvaluateEligibilityInput,
            output_model=EvaluateEligibilityOutput,
            handler=_handle_evaluate_eligibility,
            source_attribution="Règles d'éligibilité NAU — core.program_prerequisite",
        )
        self.register_tool(
            name="get_transcript_extraction_status_tool",
            description=(
                "Inspect the authenticated candidate's uploaded transcript OCR status, "
                "confidence scores, and declared grades count (strictly anti-IDOR)."
            ),
            allowed_sub_agents=("1.4_Reader",),
            permission_level="AUTH_READ",
            input_model=GetTranscriptStatusInput,
            output_model=GetTranscriptStatusOutput,
            handler=_handle_get_transcript_status,
            source_attribution="core.document & core.declared_grades",
        )
        self.register_tool(
            name="compute_compatibility_score_tool",
            description=(
                "Compute transparent deterministic compatibility scores (academic + stated "
                "interest features only) to recommend top 2-3 IIT/ISB/ISA tracks."
            ),
            allowed_sub_agents=("1.5_Advisor",),
            permission_level="PUBLIC_READ",
            input_model=ComputeCompatibilityInput,
            output_model=ComputeCompatibilityOutput,
            handler=_handle_compute_compatibility_score,
            source_attribution="score_compatibilite() — Catalogue PostgreSQL NAU",
        )
        self.register_tool(
            name="prefill_preinscription_tool",
            description=(
                "Prepare a pre-filled pre-inscription draft from the authenticated candidate's "
                "profile, uploaded transcript, and target program."
            ),
            allowed_sub_agents=("1.6_Registrar",),
            permission_level="AUTH_READ",
            input_model=PrefillPreinscriptionInput,
            output_model=PrefillPreinscriptionOutput,
            handler=_handle_prefill_preinscription,
            source_attribution="core.candidate & core.candidate_profile",
        )
        self.register_tool(
            name="submit_preinscription_tool",
            description=(
                "Submit an authenticated candidate's pre-inscription once INPDP consent and "
                "explicit confirmation are granted, emitting a core.outbox handoff for JARVIS."
            ),
            allowed_sub_agents=("1.6_Registrar",),
            permission_level="AUTH_STATE_CHANGE",
            input_model=SubmitPreinscriptionInput,
            output_model=SubmitPreinscriptionOutput,
            handler=_handle_submit_preinscription,
            source_attribution="core.outbox (Transactional Handoff)",
        )
        self.register_tool(
            name="start_qcm_session_tool",
            description=(
                "Initialize a short vetted orientation QCM (5-10 questions) for an authenticated "
                "candidate to enrich the 1-page Responsable interview brief."
            ),
            allowed_sub_agents=("1.6_Registrar",),
            permission_level="AUTH_STATE_CHANGE",
            input_model=StartQcmSessionInput,
            output_model=StartQcmSessionOutput,
            handler=_handle_start_qcm_session,
            source_attribution="VISION 1.6_Registrar — QCM d'entretien",
        )
        self.register_tool(
            name="list_available_slots_tool",
            description=(
                "Read-only lookup of FREE future interview slots in core.slot filtered by school."
            ),
            allowed_sub_agents=("1.6_Registrar",),
            permission_level="AUTH_READ",
            input_model=ListAvailableSlotsInput,
            output_model=ListAvailableSlotsOutput,
            handler=_handle_list_available_slots,
            source_attribution="core.slot (lecture seule)",
        )


# ---------------------------------------------------------------------------
# SA-71: Action Security Wrapper, RBAC / Anti-IDOR, HITL Lock & PII-Masked Audit
# ---------------------------------------------------------------------------

ANONYMOUS_ALLOWED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "rag_hybrid_search_tool",
        "list_school_programs_tool",
        "get_program_details_tool",
        "compare_programs_tool",
        "get_program_prerequisites_and_fees_tool",
        "evaluate_eligibility_tool",
        "compute_compatibility_score_tool",
    }
)

STUDENT_ONLY_STATE_CHANGE_TOOLS: frozenset[str] = frozenset(
    {
        "submit_preinscription_tool",
        "start_qcm_session_tool",
    }
)

_FORBIDDEN_ADMISSION_TOOL_KEYWORDS: tuple[str, ...] = (
    "admit",
    "waitlist",
    "reject",
    "decision",
    "approve_admission",
    "sign_decision",
    "emit_decision",
)

_STATE_CHANGING_TOOL_HINTS: tuple[str, ...] = (
    "save_",
    "upload_",
    "submit_",
    "book_",
    "reserve_",
    "cancel_",
    "reschedule_",
    "create_",
    "update_",
    "delete_",
    "start_qcm",
    "prefill_",
    "document_save",
    "slot_book",
)

_CANDIDATE_OWNERSHIP_ARG_KEYS: frozenset[str] = frozenset(
    {
        "candidate_id",
        "target_candidate_id",
        "owner_candidate_id",
        "student_candidate_id",
    }
)

_SCHOOL_SCOPE_ARG_KEYS: frozenset[str] = frozenset(
    {
        "school_code",
        "school_target",
        "target_school",
    }
)

# Exact intersection allowed by BOTH PostgreSQL CHECK constraints on core.audit_log
# (`audit_actor_type_valid` and `ck_audit_log_audit_actor_type_valid`).
_AUDIT_VALID_ACTOR_TYPES: frozenset[str] = frozenset(
    {
        "STUDENT",
        "RH",
        "RESPONSABLE",
        "DIRECTION",
        "ADMIN",
        "VISION",
        "JARVIS",
        "SYSTEM",
    }
)

_SENSITIVE_PII_KEYS: frozenset[str] = frozenset(
    {
        "email",
        "e_mail",
        "mail",
        "phone",
        "telephone",
        "tel",
        "mobile",
        "gsm",
        "cin",
        "national_id",
        "passport",
        "passport_number",
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "authorization",
        "cookie",
        "full_name",
        "fullname",
        "first_name",
        "last_name",
        "nom",
        "prenom",
        "prénom",
        "address",
        "adresse",
        "birth_date",
        "date_naissance",
        "dob",
        "guardian_phone",
        "parent_phone",
        "parent_email",
    }
)

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_BEARER_OR_JWT_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/=-]+|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})",
    re.IGNORECASE,
)
_INTL_PHONE_RE = re.compile(
    r"(?<!\w)(?:\+216|00216)[\s.-]*\d{2}[\s.-]*\d{3}[\s.-]*\d{3}(?!\d)|"
    r"(?<!\w)\+\d{1,3}[\s.-]?\d{2,4}[\s.-]?\d{3,4}[\s.-]?\d{2,4}(?!\d)"
)
_TN_LOCAL_PHONE_RE = re.compile(
    r"(?<![0-9a-fA-F-])(?:[234579]\d[\s.-]\d{3}[\s.-]\d{3}|[234579]\d{7})(?![0-9a-fA-F-])"
)
_LABELED_CIN_RE = re.compile(
    r"\b(?:cin|c\.i\.n\.?|carte\s+d['’]identit[ée])\s*[:=#-]?\s*\d{8}\b",
    re.IGNORECASE,
)
_STANDALONE_8_DIGIT_RE = re.compile(r"(?<![0-9a-fA-F-])\d{8}(?![0-9a-fA-F-])")


def _is_state_changing_tool_name(tool_name: str) -> bool:
    lower = (tool_name or "").lower()
    return any(hint in lower for hint in _STATE_CHANGING_TOOL_HINTS)


def _decision_to_block_status(decision: ActionGuardDecision) -> str:
    if decision.action_prompt == "AUTH_REQUIRED" or decision.code == "login_required":
        return "BLOCKED_AUTH"
    if (
        decision.code == "hitl_admission_forbidden"
        or (decision.reason and "HITL" in decision.reason)
    ):
        return "BLOCKED_HITL"
    return "BLOCKED_RBAC"


def mask_pii_in_text(text_val: str) -> str:
    """Redact emails, Bearer/JWT tokens, phone numbers, and Tunisian CINs from free text."""
    if not text_val:
        return text_val
    masked = _BEARER_OR_JWT_RE.sub("[REDACTED_TOKEN]", text_val)
    masked = _EMAIL_RE.sub("[REDACTED_EMAIL]", masked)
    masked = _LABELED_CIN_RE.sub("[REDACTED_CIN]", masked)
    masked = _INTL_PHONE_RE.sub("[REDACTED_PHONE]", masked)
    masked = _TN_LOCAL_PHONE_RE.sub("[REDACTED_PHONE]", masked)
    masked = _STANDALONE_8_DIGIT_RE.sub("[REDACTED_ID]", masked)
    return masked


def mask_pii_for_audit(value: Any, *, _depth: int = 0) -> Any:
    """Recursively scrub sensitive PII keys and inline PII patterns for `core.audit_log`."""
    if _depth >= 6:
        return "[TRUNCATED]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return mask_pii_in_text(value)[:500]
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower().strip() in _SENSITIVE_PII_KEYS:
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = mask_pii_for_audit(v, _depth=_depth + 1)
        return sanitized
    if isinstance(value, (list, tuple, set)):
        return [mask_pii_for_audit(item, _depth=_depth + 1) for item in list(value)[:25]]
    return mask_pii_in_text(str(value))[:500]


def _find_forbidden_hitl_status(
    value: Any,
    *,
    path: str = "",
    _depth: int = 0,
) -> tuple[str, str] | None:
    """Recursively scan tool arguments for forbidden admission statuses."""
    if _depth >= 6 or value is None:
        return None
    if isinstance(value, str):
        upper = value.strip().upper()
        if upper in FORBIDDEN_AGENT_STATUSES:
            return (path or "value", upper)
        return None
    if isinstance(value, dict):
        for k, v in value.items():
            sub_path = f"{path}.{k}" if path else str(k)
            hit = _find_forbidden_hitl_status(v, path=sub_path, _depth=_depth + 1)
            if hit is not None:
                return hit
        return None
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            sub_path = f"{path}[{idx}]"
            hit = _find_forbidden_hitl_status(item, path=sub_path, _depth=_depth + 1)
            if hit is not None:
                return hit
    return None


def _extract_candidate_id_args(value: Any, *, _depth: int = 0) -> list[str]:
    """Collect all candidate ID values referenced anywhere in tool arguments (anti-IDOR)."""
    if _depth >= 6 or value is None:
        return []
    found: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            if str(k).lower().strip() in _CANDIDATE_OWNERSHIP_ARG_KEYS and v is not None:
                found.append(str(v).strip())
            else:
                found.extend(_extract_candidate_id_args(v, _depth=_depth + 1))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_extract_candidate_id_args(item, _depth=_depth + 1))
    return found


def _extract_school_scope_args(value: Any, *, _depth: int = 0) -> list[str]:
    """Collect school_code values referenced in tool arguments for responsable scope checks."""
    if _depth >= 6 or value is None:
        return []
    found: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            if (
                str(k).lower().strip() in _SCHOOL_SCOPE_ARG_KEYS
                and isinstance(v, str)
                and v.strip()
            ):
                found.append(v.strip().lower())
            else:
                found.extend(_extract_school_scope_args(v, _depth=_depth + 1))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_extract_school_scope_args(item, _depth=_depth + 1))
    return found


def _is_visitor_role(role: str | None) -> bool:
    cleaned = (role or "").strip().lower()
    return not cleaned or cleaned in VISITOR_ROLE_ALIASES


def _map_actor_role_to_audit_type(actor_role: str, *, is_authenticated: bool) -> str:
    """Map actor role into the exact PostgreSQL `core.audit_log.actor_type` allowed set."""
    if not is_authenticated or _is_visitor_role(actor_role):
        return "VISION"
    cleaned = (actor_role or "").strip().lower()
    if is_candidate_role(cleaned):
        return "STUDENT"
    upper = cleaned.upper()
    if upper in _AUDIT_VALID_ACTOR_TYPES:
        return upper
    return "VISION"


class AgentActionSecurityGuard:
    """Production SA-71 `ActionGuardProtocol` enforcing Give-or-Keep, RBAC, HITL & `core.audit_log`.

    Enforces four hard invariants around every VISION agent tool execution:
    1. **Give-or-Keep auth gate:** Anonymous visitors may only invoke `PUBLIC_READ` tools;
       protected reads and all state-changing tools (document save, pre-inscription, QCM,
       slot booking) are rejected with `action_prompt="AUTH_REQUIRED"` and `code="login_required"`.
    2. **Strict RBAC & anti-IDOR ownership:** Authenticated candidates must have a bound
       `candidate_id` matching every candidate reference in tool arguments; `responsable`
       actors are isolated to `context.school_scope` and cannot invoke student-only submit tools.
    3. **Hard HITL admission decision lock:** No tool name or nested argument may emit or set
       `ADMITTED`, `WAITLIST`, or `REJECTED` (exclusive to the human NAU Responsable).
    4. **PII-masked `core.audit_log` persistence:** Every state-changing tool call and every
       blocked security violation records an immutable `AuditLog` entry without raw PII.
    """

    def __init__(self, *, auto_commit: bool = True) -> None:
        self.auto_commit = auto_commit

    async def authorize(
        self,
        tool: AgentToolSpec,
        arguments: dict[str, Any],
        context: ToolExecutionContext,
    ) -> ActionGuardDecision:
        args = arguments or {}

        # 1. Hard HITL lock (tool name + recursive argument scan)
        lower_name = tool.name.lower()
        if any(kw in lower_name for kw in _FORBIDDEN_ADMISSION_TOOL_KEYWORDS):
            return ActionGuardDecision(
                allowed=False,
                code="hitl_admission_forbidden",
                reason=(
                    "HITL governance block: no agent tool may admit, waitlist, reject, "
                    "or sign an admission decision."
                ),
                audit_required=True,
            )

        forbidden_hit = _find_forbidden_hitl_status(args)
        if forbidden_hit is not None:
            field_path, status_val = forbidden_hit
            return ActionGuardDecision(
                allowed=False,
                code="hitl_admission_forbidden",
                reason=(
                    f"HITL governance block: forbidden admission status '{status_val}' "
                    f"(field '{field_path}') cannot be set by an agent."
                ),
                audit_required=True,
            )

        # 2. Give-or-Keep authentication gate (anonymous allowlist vs protected/state-changing)
        is_protected_or_mutating = (
            tool.permission_level in {"AUTH_READ", "AUTH_STATE_CHANGE"}
            or _is_state_changing_tool_name(tool.name)
        )
        if is_protected_or_mutating and (
            not context.is_authenticated or _is_visitor_role(context.actor_role)
        ):
            return ActionGuardDecision(
                allowed=False,
                code="login_required",
                reason=(
                    "Give-or-Keep auth gate (login_required): authentication is required "
                    f"before invoking protected tool '{tool.name}'."
                ),
                action_prompt="AUTH_REQUIRED",
                audit_required=(
                    tool.permission_level == "AUTH_STATE_CHANGE"
                    or _is_state_changing_tool_name(tool.name)
                ),
            )

        # 3. Strict RBAC & ownership checks (anti-IDOR for candidates, school_scope for staff)
        if is_candidate_role(context.actor_role):
            if tool.permission_level != "PUBLIC_READ" and not context.candidate_id:
                return ActionGuardDecision(
                    allowed=False,
                    code="anti_idor_violation",
                    reason=(
                        "Anti-IDOR violation: authenticated candidate context is missing a "
                        "bound candidate_id for a non-public tool."
                    ),
                    audit_required=True,
                )
            for req_cand_id in _extract_candidate_id_args(args):
                if not context.candidate_id or req_cand_id != str(context.candidate_id):
                    return ActionGuardDecision(
                        allowed=False,
                        code="anti_idor_violation",
                        reason=(
                            "Anti-IDOR violation: candidates may only access or mutate "
                            "their own candidate dossier."
                        ),
                        audit_required=True,
                    )
        elif context.actor_role == "responsable":
            if tool.name in STUDENT_ONLY_STATE_CHANGE_TOOLS:
                return ActionGuardDecision(
                    allowed=False,
                    code="rbac_role_forbidden",
                    reason=(
                        f"RBAC violation: role 'responsable' cannot execute student-only "
                        f"state-changing tool '{tool.name}'."
                    ),
                    audit_required=True,
                )
            if context.school_scope:
                allowed_school = context.school_scope.strip().lower()
                for req_school in _extract_school_scope_args(args):
                    if req_school != allowed_school:
                        return ActionGuardDecision(
                            allowed=False,
                            code="rbac_school_scope_violation",
                            reason=(
                                f"RBAC school-scope violation: responsable scoped to "
                                f"'{allowed_school}' cannot target '{req_school}'."
                            ),
                            audit_required=True,
                        )
        elif context.actor_role in {"rh", "direction"}:
            if tool.name in STUDENT_ONLY_STATE_CHANGE_TOOLS:
                return ActionGuardDecision(
                    allowed=False,
                    code="rbac_role_forbidden",
                    reason=(
                        f"RBAC violation: role '{context.actor_role}' cannot execute "
                        f"student-only state-changing tool '{tool.name}'."
                    ),
                    audit_required=True,
                )

        # 4. Authorized: require core.audit_log persistence for all state-changing tools
        return ActionGuardDecision(
            allowed=True,
            code="allowed",
            audit_required=(
                tool.permission_level == "AUTH_STATE_CHANGE"
                or _is_state_changing_tool_name(tool.name)
            ),
        )

    async def record_audit(
        self,
        tool: AgentToolSpec,
        record: ToolCallRecord,
        context: ToolExecutionContext,
    ) -> None:
        """Persist a PII-masked immutable audit entry to `core.audit_log` (who / what / why)."""
        actor_type = _map_actor_role_to_audit_type(
            context.actor_role,
            is_authenticated=context.is_authenticated,
        )
        raw_actor_id = (
            context.account_id
            or context.candidate_id
            or f"session:{context.session_id or 'anonymous'}"
        )
        safe_actor_id = mask_pii_in_text(str(raw_actor_id))[:64]

        entity_type = "agent_tool"
        entity_uuid: uuid.UUID | None = None
        if context.candidate_id:
            try:
                entity_uuid = uuid.UUID(str(context.candidate_id))
                entity_type = "candidate"
            except ValueError:
                entity_uuid = None

        action_name = f"agent_tool:{record.status.lower()}:{tool.name}"[:96]
        raw_reason = (
            record.error
            if record.error
            else (
                f"VISION {record.sub_agent} {record.status.lower()} "
                f"'{tool.name}' ({tool.permission_level})"
            )
        )
        safe_reason = mask_pii_in_text(str(raw_reason))[:500]

        safe_metadata: dict[str, Any] = {
            "tool_name": tool.name,
            "sub_agent": record.sub_agent,
            "permission_level": tool.permission_level,
            "status": record.status,
            "actor_role": context.actor_role,
            "is_authenticated": context.is_authenticated,
            "campus_scope": context.campus_scope,
            "school_scope": context.school_scope,
            "candidate_status": context.candidate_status,
            "latency_ms": record.latency_ms,
            "source_attribution": record.source_attribution or tool.source_attribution,
            "arguments": mask_pii_for_audit(record.arguments),
            "result_summary": (
                mask_pii_in_text(record.result_summary)[:240]
                if record.result_summary
                else None
            ),
            "pii_masked": True,
        }

        logger.info(
            "VISION SA-71 audit: action=%s actor_type=%s actor_id=%s status=%s sub_agent=%s",
            action_name,
            actor_type,
            safe_actor_id,
            record.status,
            record.sub_agent,
        )

        if context.db is None or not isinstance(context.db, AsyncSession):
            return

        entry = AuditLog(
            id=uuid.uuid4(),
            actor_type=actor_type,
            actor_id=safe_actor_id,
            action=action_name,
            entity_type=entity_type,
            entity_id=entity_uuid,
            reason=safe_reason,
            event_metadata=safe_metadata,
            created_at=datetime.now(UTC),
        )
        try:
            context.db.add(entry)
            await context.db.flush()
            if self.auto_commit:
                await context.db.commit()
        except Exception as exc:
            logger.warning("SA-71 core.audit_log persistence failed for %s: %s", tool.name, exc)
            try:
                await context.db.rollback()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Process-Wide Singleton Accessors
# ---------------------------------------------------------------------------

_default_tool_dispatcher: AgentToolDispatcher | None = None
_default_action_guard: AgentActionSecurityGuard | None = None


def get_default_tool_dispatcher() -> AgentToolDispatcher:
    """Return the singleton `AgentToolDispatcher` with all 12 VISION tools registered."""
    global _default_tool_dispatcher
    if _default_tool_dispatcher is None:
        _default_tool_dispatcher = AgentToolDispatcher()
    return _default_tool_dispatcher


def reset_default_tool_dispatcher() -> None:
    """Reset the singleton `AgentToolDispatcher` (test helper)."""
    global _default_tool_dispatcher
    _default_tool_dispatcher = None


def get_default_action_guard() -> AgentActionSecurityGuard:
    """Return the singleton SA-71 `AgentActionSecurityGuard`."""
    global _default_action_guard
    if _default_action_guard is None:
        _default_action_guard = AgentActionSecurityGuard()
    return _default_action_guard


def reset_default_action_guard() -> None:
    """Reset the singleton `AgentActionSecurityGuard` (test helper)."""
    global _default_action_guard
    _default_action_guard = None


async def accompany_registrar_turn(
    db: AsyncSession | None,
    *,
    message: str,
    actor: CurrentActor | None,
    declared_facts: dict[str, Any] | None = None,
    current_status: str = "AUTHENTICATED",
    dialect: Literal["French", "Tunisian_Derja", "Arabizi"] = "French",
    campus_scope: str | None = None,
):
    """SA-84 conversational accompaniment entrypoint for 1.6_Registrar (SA-82 / SA-83 / SA-87)."""
    from app.services.registrar_journey_service import advance_registrar_journey

    return await advance_registrar_journey(
        db,
        message=message,
        actor=actor,
        declared_facts=declared_facts,
        current_status=current_status,
        dialect=dialect,
        campus_scope=campus_scope,
    )
